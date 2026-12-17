"""Exercise the runner and the memory writer against real SQLite."""

import asyncio
from unittest.mock import AsyncMock, Mock

import pytest

from gbot.agent.runner import GraphRunner
from gbot.core.config import Config
from gbot.memory.extraction import MemoryService
from gbot.memory.store import MemoryStore


@pytest.fixture
def db(tmp_path):
    store = MemoryStore(str(tmp_path / "memory.db"))
    store.get_or_create_user("u", "Deniz")
    return store


@pytest.fixture
def runner(db):
    instance = GraphRunner.__new__(GraphRunner)
    instance.config = Config()
    instance.db = db
    instance._workers = {}
    instance._embedder = None
    return instance


def add_turns(db, sid, count, tools=0):
    for i in range(count):
        rows = [("user", f"question {i}", None, None)]
        for _ in range(tools):
            rows.extend([("assistant", "", "[]", None), ("tool", "large payload", None, "c")])
        rows.append(("assistant", "answer", None, None))
        db.append_turn(sid, rows, remember=True)


async def test_hot_path_counts_user_turns(runner, db):
    sid = db.create_session("u", "api")
    add_turns(db, sid, 5, tools=5)
    service = MemoryService(db)
    service._extract_typed_facts = AsyncMock(return_value=([], []))
    runner._create_memory_service = lambda: service
    runner.schedule_memory("u", sid)
    await asyncio.sleep(0)
    messages = service._extract_typed_facts.await_args.args[0]
    assert [m["content"] for m in messages if m["role"] == "user"] == [
        f"question {i}" for i in range(5)
    ]
    assert len(messages) == 10


async def test_failed_note_transfer_retries_without_loss(db):
    db.add_note("u", "retry me")
    service = MemoryService(db)
    with db._get_conn() as conn:
        conn.execute("""CREATE TRIGGER fail BEFORE INSERT ON memory_facts
                        BEGIN SELECT RAISE(ABORT, 'injected'); END""")
    assert await service.process_temporal_notes("u") == 0
    assert db.get_notes_with_ids("u")[0]["content"] == "retry me"
    with db._get_conn() as conn:
        conn.execute("DROP TRIGGER fail")
    assert await service.process_temporal_notes("u") == 1
    assert await service.process_temporal_notes("u") == 0
    assert [f["content"] for f in db.get_facts("u")] == ["retry me"]


def extraction(city):
    return (
        [{"content": f"Deniz lives in {city}", "category": "location"}],
        [{"source": "Deniz", "relation": "lives_in", "target": city}],
    )


async def test_city_correction_retires_only_its_evidence(db):
    service = MemoryService(db)
    service._extract_typed_facts = AsyncMock(
        side_effect=[extraction("Istanbul"), extraction("Ankara")]
    )
    await service.extract_and_save("u", [])
    old = db.get_facts("u")[0]
    service.embedder = Mock(embed=Mock(return_value=[1.0] * 3072))
    db.search_similar_facts = Mock(return_value=[old])
    service._audn_decide = AsyncMock(
        return_value={"action": "update", "target_fact_id": old["fact_id"]}
    )
    await service.extract_and_save("u", [])
    current = db.get_facts("u")[0]["fact_id"]
    assert db.get_fact(old["fact_id"])["superseded_by"] == current
    assert [(r["target_entity"], r["source_fact"]) for r in db.get_relations("u")] == [
        ("Ankara", current)
    ]


def test_relation_survives_until_last_support_is_retired(db):
    for n in ("a", "b"):
        db.add_fact(n, "u", f"evidence {n}")
        db.add_relation(n, "u", "Deniz", "uses", "Python", source_fact=n)
    db.upsert_entity_page("u", "Python", "Uses Python", source_relation_ids=["a"])
    db.invalidate_fact("b")
    assert db.get_relations("u")[0]["source_fact"] == "a"
    db.invalidate_fact("a")
    assert db.get_relations("u") == []
    assert db.get_entity_page("u", "Python")["stale"]


async def test_failed_replacement_preserves_previous_version_and_note(db):
    db.add_note("u", "new")
    db.add_fact("old", "u", "old")
    db.add_relation("r", "u", "Deniz", "uses", "Python", source_fact="old")
    service = MemoryService(db, embedder=Mock(embed=Mock(return_value=[1.0])))
    db.search_similar_facts = Mock(return_value=[db.get_fact("old")])
    service._audn_decide = AsyncMock(return_value={"action": "update", "target_fact_id": "old"})
    # sqlite-vec rejects a one-dimensional embedding after the old row is archived.
    assert await service.process_temporal_notes("u") == 0
    assert [row["fact_id"] for row in db.get_facts("u")] == ["old"]
    assert db.get_relations("u")[0]["source_fact"] == "old"
    assert db.get_notes_with_ids("u")[0]["content"] == "new"


@pytest.mark.parametrize("action", ["noop", "delete"])
async def test_rejected_fact_does_not_create_an_edge(action, db):
    db.add_fact("f", "u", "original")
    service = MemoryService(db, embedder=Mock(embed=Mock(return_value=[1.0])))
    db.search_similar_facts = Mock(return_value=[db.get_fact("f")])
    service._audn_decide = AsyncMock(return_value={"action": action, "target_fact_id": "f"})
    service._extract_typed_facts = AsyncMock(return_value=extraction("Ankara"))
    await service.extract_and_save("u", [])
    assert db.get_relations("u") == []
    assert len(db.get_facts("u")) == (action == "noop")


async def test_invalid_model_target_cannot_delete_another_users_fact(db):
    db.get_or_create_user("v", "Visitor")
    db.add_fact("other", "v", "protected")
    db.add_fact("f", "u", "own")
    db.add_note("u", "correction")
    service = MemoryService(db, embedder=Mock(embed=Mock(return_value=[1.0])))
    db.search_similar_facts = Mock(return_value=[db.get_fact("f")])
    service._audn_decide = AsyncMock(return_value={"action": "delete", "target_fact_id": "other"})
    assert await service.process_temporal_notes("u") == 0
    assert db.get_fact("other")["valid_until"] is None


async def test_retry_after_restart_and_flush_partial_tail(runner, db):
    sid = db.create_session("u")
    db.add_message(sid, "user", "legacy history")
    add_turns(db, sid, 7, tools=2)
    service = MemoryService(db)
    runner._create_memory_service = lambda: service
    service._extract_typed_facts = AsyncMock(
        side_effect=[ValueError("bad response"), ([], []), ([], [])]
    )
    runner.schedule_memory("u", sid)
    await runner._workers[sid]
    assert db.pending_sessions(5) == [("u", sid)]
    runner.db = MemoryStore(db.db_path)
    runner.resume_memory()
    await runner._workers[sid]
    assert not db.pending_sessions(5)
    db.end_session(sid)
    runner.resume_memory()
    await runner._workers[sid]
    assert not db.pending_sessions(1)
    calls = service._extract_typed_facts.await_args_list
    assert calls[0] == calls[1]
    assert [len(c.args[0]) for c in calls] == [10, 10, 4]
    assert calls[-1].args[0][0]["content"] == "question 5"


async def test_duplicate_worker_cannot_replay_turns(db):
    sid = db.create_session("u")
    add_turns(db, sid, 1)
    ids, messages = db.next_turns("u", sid, 1)
    assert db.next_turns("v", sid, 1) is None
    service = MemoryService(db)
    service._extract_typed_facts = AsyncMock(return_value=extraction("Ankara"))
    for _ in range(2):
        await service.extract_and_save("u", messages, session_id=sid, turn_ids=ids)
    assert len(db.get_facts("u")) == 1
    assert len(db.get_relations("u")) == 1
    assert len(db.get_processing_log("u")) == 1


async def test_bad_response_does_not_consume_turns(db, monkeypatch):
    from langchain_core.messages import AIMessage

    sid = db.create_session("u")
    add_turns(db, sid, 1)
    ids, messages = db.next_turns("u", sid, 1)
    monkeypatch.setattr(
        "gbot.core.providers.llm.achat", AsyncMock(return_value=AIMessage(content="bad"))
    )
    with pytest.raises(ValueError):
        await MemoryService(db).extract_and_save("u", messages, session_id=sid, turn_ids=ids)
    assert db.next_turns("u", sid, 1) == (ids, messages)


async def test_schema_drives_prompt_and_persisted_types(db, monkeypatch, tmp_path):
    import json

    from langchain_core.messages import AIMessage

    cfg = Config().memory
    cfg.schema_path = tmp_path / "contract.md"
    cfg.schema_path.write_text("---\nrelations:\n  tests: [Experiment, Model]\n---\nTest rules")
    valid = {"source": "E17", "relation": "tests", "target": "M1", "fact_index": 1}
    answer = {
        "facts": [{"content": "unrelated"}, {"content": "E17 tested M1"}],
        "relations": [
            valid,
            {**valid, "target": "bad", "target_type": "Person"},
            {**valid, "relation": "runs"},
            {**valid, "fact_index": -1},
        ],
    }
    llm = AsyncMock(return_value=AIMessage(content=json.dumps(answer)))
    monkeypatch.setattr("gbot.core.providers.llm.achat", llm)
    await MemoryService(db, config=cfg).extract_and_save("u", [])
    assert "Test rules" in llm.await_args.args[0][0]["content"]
    (edge,) = db.get_relations("u")
    assert (edge["source_type"], edge["target_type"]) == ("Experiment", "Model")
    source = db.get_fact(edge["source_fact"])
    assert source["content"] == "E17 tested M1"
    assert source["schema_revision"] == MemoryService(db, config=cfg).ontology.revision
    assert len(db.get_facts("u")) == 2
