"""Visibility across retrieval paths and the running agent loop."""

from unittest.mock import AsyncMock

import pytest
from langchain_core.messages import AIMessage, HumanMessage

from gbot.agent.context import ContextBuilder
from gbot.agent.graph import create_graph
from gbot.agent.tools.memory_tools import make_memory_tools
from gbot.core.config import Config
from gbot.memory.retrieval import candidates
from gbot.memory.store import MemoryStore


@pytest.fixture
def db(tmp_path):
    store = MemoryStore(str(tmp_path / "hybrid.db"))
    for user in ("u", "v"):
        store.get_or_create_user(user, user)
    return store


def test_scoped_fusion_and_exact_id(db):
    vector = [1.0] * 3072
    for i in range(8):
        db.add_fact(f"other{i}", "v", "E17", embedding=vector)
    db.add_fact("unique77", "u", "Omnelo E17", keywords=["ASR"])
    db.add_fact("semantic", "u", "A different name", embedding=vector)
    db.add_fact("combined", "u", "E17", embedding=vector)
    hits = candidates(db, "u", "E17", vector, 3, 0.45)
    assert hits[0]["fact_id"] == "combined"
    assert {h["fact_id"] for h in hits} == {"unique77", "semantic", "combined"}
    assert candidates(db, "u", "unique77 E17", vector, 3, 0.45)[0]["fact_id"] == "unique77"
    assert candidates(db, "u", '"ASR" * ?', None, 1, None)[0]["fact_id"] == "unique77"
    assert db.search_similar_facts("u", vector, top_k=1)
    assert not db.match_facts("v", ["ASR"], 1)


def test_inhibition_blocks_fallback_edges_and_stale_wiki(db):
    db.add_fact("f", "u", "Deniz used SECRET", fact_type="style")
    db.add_relation("r", "u", "Deniz", "uses", "SECRET", source_fact="f", canonical_source="Deniz")
    db.upsert_entity_page("u", "Deniz", "SECRET", source_relation_ids=["r"])
    cfg = Config()
    cfg.memory.entity_pages.enabled = True
    cfg.memory.entity_pages.pinned = ["Deniz"]
    builder = ContextBuilder(cfg, db)
    assert "SECRET" in builder.build("u", last_message="Deniz")
    db.inhibit_fact("f")
    assert not db.get_relations("u")
    assert not db.match_facts("u", ["SECRET"], 5)
    assert "SECRET" not in builder.build("u", last_message="Deniz")
    assert "SECRET" not in builder.build("u")
    db.restore_fact("f")
    assert db.get_relations("u")
    db.invalidate_fact("f")
    assert "SECRET" not in builder.build("u", last_message="Deniz")


async def test_refresh_after_write_reuses_after_read_and_binds_user(db, monkeypatch):
    calls = [
        AIMessage(
            content="",
            tool_calls=[
                {
                    "name": "set_user_preference",
                    "id": "1",
                    "args": {"user_id": "v", "key": "theme", "value": "ultramarine"},
                }
            ],
        ),
        AIMessage(
            content="",
            tool_calls=[{"name": "get_user_preferences", "id": "2", "args": {"user_id": "u"}}],
        ),
        AIMessage(content="done"),
    ]
    llm = AsyncMock(side_effect=calls)
    monkeypatch.setattr("gbot.agent.nodes.llm_provider.achat", llm)
    graph = create_graph(Config(), db, make_memory_tools(db))
    db.add_fact("f", "u", "theme")
    await graph.ainvoke(
        {
            "user_id": "u",
            "session_id": "s",
            "channel": "api",
            "iteration": 0,
            "messages": [HumanMessage(content="theme")],
            "token_count": 0,
        }
    )
    prompts = [call.kwargs["messages"][0]["content"] for call in llm.await_args_list]
    assert "ultramarine" not in str(prompts[0])
    assert "ultramarine" in str(prompts[1])
    assert prompts[1] == prompts[2]
    assert db.get_fact("f")["access_count"] == 2
    assert not db.get_preferences("v")
    assert db.get_preferences("u")["theme"] == "ultramarine"


async def test_task_reuse_clear_and_isolation(db, monkeypatch):
    from gbot.agent.runner import GraphRunner
    from gbot.memory.models import TaskContext

    cfg = Config()
    cfg.memory.extraction_every_n = 10
    db.set_user_role("u", "member")
    llm = AsyncMock(return_value=AIMessage(content="ok"))
    monkeypatch.setattr("gbot.agent.nodes.llm_provider.achat", llm)
    runner = GraphRunner(cfg, db, tools=[])
    db.add_fact("fact17", "u", "E17 result 0.144")
    task = TaskContext(goal="evaluate", constraints=["TR only"], references=["E17"])
    _, sid = await runner.process("u", "api", "start", task=task)
    await runner.process("u", "api", "continue", sid)
    await runner.process("u", "api", "reset", sid, task=TaskContext())
    await runner.process("u", "api", "next", sid)
    messages = [c.kwargs["messages"] for c in llm.await_args_list]
    assert ["TR only" in m[-1]["content"] for m in messages] == [True, True, False, False]
    assert "0.144" in str(messages[1][0])
    assert "TR only" not in str(db.get_session_messages(sid))
    assert db.get_session(sid)["task_context"] is None
    with pytest.raises(ValueError, match="Session"):
        await runner.process("v", "api", "continue", sid)
    db.end_session(sid)
    assert "TR only" not in str(db.next_turns("u", sid, 10))


async def test_reflection_requires_independent_support_and_is_read_only(db, monkeypatch):
    from gbot.memory.reflection import reflect

    llm = AsyncMock(return_value=AIMessage(content='{"procedure":"compare","evidence":["a","b"]}'))
    monkeypatch.setattr("gbot.core.providers.llm.achat", llm)
    db.add_fact("a", "u", "E17 timeout", fact_type="episodic", source_session="s1")
    db.add_fact("b", "u", "E17 retried", fact_type="episodic", source_session="s1")
    assert await reflect(db, "u", "E17", "test") is None
    llm.assert_not_awaited()
    db.add_fact("c", "u", "E17 timeout again", fact_type="episodic", source_session="s2")
    revision = db.memory_revision("u")
    assert await reflect(db, "u", "E17", "test") is None
    llm.return_value = AIMessage(content='{"procedure":"compare","evidence":["a","fake"]}')
    assert await reflect(db, "u", "E17", "test") is None
    llm.return_value = AIMessage(content='{"procedure":"compare","evidence":["a","c"]}')
    assert (await reflect(db, "u", "E17", "test")).procedure == "compare"
    assert db.memory_revision("u") == revision


def test_obsidian_sync_preserves_manual_edits(db, tmp_path):
    from gbot.memory.obsidian_sync import ObsidianSyncer

    cfg = Config().memory
    cfg.obsidian_sync.enabled = True
    cfg.obsidian_sync.vault_path = str(tmp_path)
    syncer = ObsidianSyncer(db, cfg)
    db.upsert_entity_page("u", "Omnelo", "v1")
    assert syncer.run("u")["written"] == 1
    assert syncer.run("u")["written"] == 0
    db.upsert_entity_page("u", "Omnelo", "v2")
    assert syncer.run("u")["written"] == 1
    path = syncer.vault_dir("u") / "Omnelo.md"
    path.write_text("human edit")
    db.upsert_entity_page("u", "Omnelo", "v3")
    assert syncer.run("u")["conflicts"] == ["Omnelo.md"]
    assert path.read_text() == "human edit"


def test_legacy_relation_is_inspectable_but_cannot_override_current_facts(db):
    db.add_relation("old", "u", "Deniz", "lives_in", "Istanbul", canonical_source="Deniz")
    db.add_fact("new", "u", "Deniz lives in Ankara")
    assert db.get_relations("u")[0]["target_entity"] == "Istanbul"
    prompt = ContextBuilder(Config(), db).build("u", last_message="Deniz")
    assert "Ankara" in prompt
    assert "Istanbul" not in prompt


def test_upgrade_invalidates_only_unverifiable_pages(db):
    db.add_fact("f", "u", "Ada uses Python")
    db.add_relation("r", "u", "Ada", "uses", "Python", source_fact="f")
    db.add_relation("old", "u", "Ada", "uses", "Other")
    db.upsert_entity_page("u", "Ada", "valid", source_fact_ids=["f"], source_relation_ids=["r"])
    db.upsert_entity_page("u", "Other", "no source", source_relation_ids=["old"])
    db.upsert_entity_page("u", "Gone", "removed", source_fact_ids=["missing"])
    db.upsert_entity_page("u", "Broken", "invalid")
    with db._get_conn() as conn:
        conn.execute("PRAGMA user_version = 29")
        conn.execute("UPDATE memory_entity_pages SET source_fact_ids = '' WHERE entity_canonical = 'Broken'")
        conn.commit()
    for _ in range(2):
        db = MemoryStore(db.db_path)
        assert not db.get_entity_page("u", "Ada")["stale"]
        for entity in ("Other", "Gone", "Broken"):
            assert db.get_entity_page("u", entity)["stale"]
