"""GraphRunner — orchestrator between SQLite and LangGraph."""

from __future__ import annotations

import asyncio
import json

from langchain_core.messages import AIMessage, HumanMessage, SystemMessage, ToolMessage
from loguru import logger

from gbot.agent.graph import create_graph
from gbot.agent.permissions import get_allowed_tools, get_context_layers, get_max_sessions
from gbot.agent.tools import ToolRegistry, make_tools
from gbot.core.config.schema import Config
from gbot.core.providers.llm import setup_provider
from gbot.memory.models import TaskContext
from gbot.memory.store import MemoryStore


class GraphRunner:
    """
    Request-scoped orchestrator.

    Flow:
        1. Find/create session (SQLite)
        2. Load history (SQLite → LangChain messages)
        3. graph.ainvoke(state) — stateless, no checkpoint
        4. Save new messages (LangGraph → SQLite)
        5. Check token limit → summarize & rotate if needed
    """

    def __init__(
        self,
        config: Config,
        db: MemoryStore,
        tools: list | ToolRegistry | None = None,
    ):
        self.config = config
        self._workers: dict[str, asyncio.Task] = {}
        self.db = db
        if isinstance(tools, ToolRegistry):
            self.registry = tools
        elif isinstance(tools, list):
            # Backward compat: wrap plain list in a registry
            self.registry = ToolRegistry()
            if tools:
                self.registry.register_group("custom", tools)
        else:
            self.registry = make_tools(config, db)
        self.tools = self.registry.get_all_tools()
        setup_provider(config)

        # Memory embedder (for semantic retrieval in context + extraction)
        self._embedder = None
        if config.memory.enabled:
            try:
                from gbot.memory.embedder import MemoryEmbedder
                self._embedder = MemoryEmbedder(config.memory.embedding)
            except Exception as e:
                logger.warning(f"Memory embedder init failed: {e}")

        self._graph = create_graph(config, db, self.tools, embedder=self._embedder)

    async def process(
        self,
        user_id: str,
        channel: str,
        message: str,
        session_id: str | None = None,
        skip_context: bool = False,
        task: TaskContext | None = None,
    ) -> tuple[str, str]:
        """Process a user message and return (response, session_id).

        Parameters
        ----------
        user_id : str
            User identifier.
        channel : str
            Channel name (api, telegram, etc.).
        message : str
            User message text.
        session_id : str, optional
            Existing session ID. If None, creates a new session.
        skip_context : bool
            If True, load only identity prompt (no user context, memory, etc.).
            Used by background tasks to reduce cost.

        Returns
        -------
        tuple[str, str]
            (assistant_response, session_id).
        """
        # 0. RBAC — resolve user role and permissions
        user = self.db.get_user(user_id)
        role = (user.get("role") or "guest") if user else "guest"
        allowed_tools = get_allowed_tools(role, registry=self.registry)
        context_layers = get_context_layers(role)

        # 1. Session — client provides session_id, or we create one
        #    Guest users: enforce single session limit
        max_sess = get_max_sessions(role)
        previous_task = None
        if session_id is None:
            if max_sess == 1:
                active = self.db.get_active_session(user_id)
                previous_task = (active or {}).get("task_context")
                session_id = (
                    active["session_id"] if active
                    else self.db.create_session(user_id, channel)
                )
            else:
                session_id = self.db.create_session(user_id, channel)
        else:
            existing = self.db.get_session(session_id)
            if not existing:
                self.db.create_session(user_id, channel, session_id=session_id)
            elif existing["user_id"] != user_id:
                raise ValueError("Session does not belong to this user")
            elif existing.get("ended_at") is not None:
                logger.info(
                    f"Session {session_id} is closed, creating new session"
                )
                session_id = self.db.create_session(user_id, channel)
            else:
                previous_task = existing.get("task_context")

        # A task stays in the user role. Never persist it in the conversation
        # transcript used by long-term extraction or session summarization.
        task_update = None
        if task is not None and not skip_context:
            task_update = task.model_dump_json(exclude_defaults=True) if task != TaskContext() else ""
        focus = task_update if task_update is not None else previous_task
        request = query = message
        if focus and not skip_context:
            refs = TaskContext.model_validate_json(focus).references
            query = " ".join([*refs, message])
            request = f"Current task (this session only): {focus}\n{message}"

        # 2. Load history → LangChain messages
        history = self._load_history(session_id)

        # Faz 22H — tag the incoming user message with its arrival
        # timestamp so the reason node can render gap markers and
        # inline temporal tags relative to history.
        from datetime import datetime
        new_user_msg = HumanMessage(
            content=request,
            additional_kwargs={"timestamp": datetime.now().isoformat(), "memory_query": query},
        )

        # 3. Run graph
        state = await self._graph.ainvoke(
            {
                "user_id": user_id,
                "session_id": session_id,
                "channel": channel,
                "role": role,
                "allowed_tools": allowed_tools,
                "context_layers": context_layers,
                "messages": history + [new_user_msg],
                "iteration": 0,
                "token_count": 0,
                "skip_context": skip_context,
            }
        )

        # 4. Extract response
        response = self._extract_response(state)

        # Commit the entire turn before making it visible to the extractor.
        rows = [("user", message, None, None)]
        for msg in state["messages"][len(history) + 1:]:
            if isinstance(msg, AIMessage):
                calls = json.dumps(msg.tool_calls) if msg.tool_calls else None
                rows.append(("assistant", msg.content, calls, None))
            elif isinstance(msg, ToolMessage):
                rows.append(("tool", msg.content, None, msg.tool_call_id))
        self.db.append_turn(
            session_id, rows, remember=self._memory_enabled and not skip_context, task=task_update,
        )

        # 6. Token limit check
        token_count = state.get("token_count", 0)
        self.db.update_session_token_count(session_id, token_count)

        if token_count >= self.config.assistant.session_token_limit:
            await self._rotate_session(user_id, session_id)
        else:
            # Hot-path: extract memory facts every N user messages
            self.schedule_memory(user_id, session_id)

        return response, session_id

    def _load_history(self, session_id: str) -> list:
        """SQLite messages → LangChain messages.

        Faz 22H — preserves the per-message ``created_at`` in
        ``additional_kwargs['timestamp']`` so ``reason`` can inject
        inline temporal tags + gap markers when the chat dict list is
        built.
        """
        rows = self.db.get_session_messages(session_id)
        messages = []
        for row in rows:
            role = row["role"]
            content = row["content"] or ""
            ts = row.get("created_at") or ""
            extras = {"timestamp": ts} if ts else {}
            if role == "user":
                messages.append(
                    HumanMessage(content=content, additional_kwargs=extras)
                )
            elif role == "assistant":
                tc = None
                if row.get("tool_calls"):
                    try:
                        tc = json.loads(row["tool_calls"])
                    except json.JSONDecodeError:
                        tc = None
                messages.append(
                    AIMessage(
                        content=content, tool_calls=tc or [],
                        additional_kwargs=extras,
                    )
                )
            elif role == "tool":
                tc_id = row.get("tool_call_id") or ""
                messages.append(
                    ToolMessage(
                        content=content, tool_call_id=tc_id,
                        additional_kwargs=extras,
                    )
                )
            elif role == "system":
                messages.append(
                    SystemMessage(content=content, additional_kwargs=extras)
                )
        return messages

    def _extract_response(self, state: dict) -> str:
        """Get final assistant text from state."""
        for msg in reversed(state["messages"]):
            if isinstance(msg, AIMessage) and msg.content and not msg.tool_calls:
                return msg.content
        return ""

    @property
    def _memory_enabled(self) -> bool:
        return self.config.memory.enabled and self.config.memory.extraction_every_n > 0

    def resume_memory(self) -> None:
        """Resume interrupted extractions after restart."""
        if self._memory_enabled:
            for user_id, sid in self.db.pending_sessions(self.config.memory.extraction_every_n):
                self.schedule_memory(user_id, sid)

    def schedule_memory(self, user_id: str, session_id: str) -> None:
        if not self._memory_enabled or session_id in self._workers:
            return
        self._workers[session_id] = asyncio.create_task(self._drain_memory(user_id, session_id))

    async def _drain_memory(self, user_id: str, session_id: str) -> None:
        size = self.config.memory.extraction_every_n
        service = None
        try:
            while batch := self.db.next_turns(user_id, session_id, size):
                ids, messages = batch
                service = service or self._create_memory_service()
                await service.extract_and_save(
                    user_id, messages, session_id=session_id, turn_ids=ids,
                    trigger="hot_path" if len(ids) == size else "session_close",
                )
                await service.process_temporal_notes(user_id)
        except Exception as exc:
            logger.warning("Memory batch remains queued for {}: {}", session_id, exc)
        finally:
            self._workers.pop(session_id, None)

    def _create_memory_service(self):
        """Create MemoryService with config, embedder, resolver, and (if
        enabled) the entity-page compiler."""
        from gbot.memory.entities import EntityResolver
        from gbot.memory.entity_pages import EntityPageCompiler
        from gbot.memory.extraction import MemoryService

        mem_model = self.config.memory.model or self.config.assistant.model
        owner = getattr(self.config.assistant, "owner", None)
        resolver = EntityResolver(
            self.db,
            owner_username=getattr(owner, "username", None) if owner else None,
            owner_display_name=getattr(owner, "name", None) if owner else None,
        )
        # Compiler is created unconditionally so toggling the flag at
        # runtime works without restarting; it self-disables based on
        # config.memory.entity_pages.enabled.
        compiler = EntityPageCompiler(
            self.db, self.config.memory, resolver=resolver,
            embedder=self._embedder,
        )
        return MemoryService(
            self.db, model=mem_model,
            config=self.config.memory, embedder=self._embedder,
            resolver=resolver, entity_compiler=compiler,
        )

    async def _rotate_session(self, user_id: str, session_id: str) -> None:
        """Close immediately. Summaries and fact extraction have independent windows."""
        self.db.end_session(session_id, close_reason="token_limit")
        if self.config.memory.enabled:
            self.schedule_memory(user_id, session_id)
            asyncio.create_task(self._summarize_session(user_id, session_id))

    async def _summarize_session(self, user_id: str, session_id: str) -> None:
        messages = [
            {"role": m["role"], "content": m["content"]}
            for m in self.db.get_session_messages(session_id)
            if m["role"] in ("user", "assistant") and m["content"]
        ]
        summary = await self._create_memory_service().summarize(messages[-50:])
        if summary and not summary.startswith("Error calling LLM:"):
            self.db.update_session_summary(session_id, summary)
