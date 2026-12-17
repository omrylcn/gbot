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
