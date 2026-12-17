"""Lexical and vector candidates share one visibility policy and one budget."""

from __future__ import annotations

import re
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from gbot.memory.store import MemoryStore


# External content keeps the authoritative text in memory_facts.
INDEX_SQL = """
CREATE VIRTUAL TABLE IF NOT EXISTS memory_terms USING fts5(
    content, keywords, fact_id, content='memory_facts', content_rowid='rowid'
);
CREATE TRIGGER IF NOT EXISTS index_fact AFTER INSERT ON memory_facts BEGIN
    INSERT INTO memory_terms(rowid, content, keywords, fact_id)
    VALUES (new.rowid, new.content, new.keywords, new.fact_id);
END;
CREATE TRIGGER IF NOT EXISTS unindex_fact AFTER DELETE ON memory_facts BEGIN
    INSERT INTO memory_terms(memory_terms, rowid, content, keywords, fact_id)
    VALUES ('delete', old.rowid, old.content, old.keywords, old.fact_id);
END;
CREATE TRIGGER IF NOT EXISTS reindex_fact AFTER UPDATE OF content, keywords ON memory_facts BEGIN
    INSERT INTO memory_terms(memory_terms, rowid, content, keywords, fact_id)
    VALUES ('delete', old.rowid, old.content, old.keywords, old.fact_id);
    INSERT INTO memory_terms(rowid, content, keywords, fact_id)
    VALUES (new.rowid, new.content, new.keywords, new.fact_id);
END;
INSERT INTO memory_terms(memory_terms) VALUES ('rebuild');
"""


def candidates(
    db: MemoryStore,
    user_id: str,
    query: str,
    embedding: list[float] | None,
    limit: int,
    max_distance: float | None,
) -> list[dict]:
    """Fuse by rank, without treating BM25 as a cosine distance."""
    terms = list(dict.fromkeys(re.findall(r"\w{2,}", query.casefold())))[:32]
    lexical = db.match_facts(user_id, terms, limit) if terms else []
    semantic = (
        db.search_similar_facts(user_id, embedding, top_k=limit, max_distance=max_distance)
        if embedding and any(embedding)
        else []
    )
    pool = {}
    scores = {}
    for hits in (lexical, semantic):
        for rank, row in enumerate(hits, 1):
            key = row["fact_id"]
            pool[key] = row
            scores[key] = scores.get(key, 0) + 1 / (60 + rank)
    for key, row in pool.items():
        row["retrieval_score"] = scores[key]
        row["exact_id"] = key.casefold() in terms
    return sorted(pool.values(), key=lambda f: (f["exact_id"], f["retrieval_score"]), reverse=True)[
        :limit
    ]


def install_revisions(conn) -> None:
    """Invalidate only the affected user's context, never on read counters."""
    conn.execute("""CREATE TABLE IF NOT EXISTS memory_revisions(
                    user_id TEXT PRIMARY KEY, revision INTEGER NOT NULL)""")
    for table, fields in {
        "user_notes": "",
        "memory_facts": " OF content, state, valid_until",
        "memory_relations": "",
        "memory_entity_pages": " OF content_md, stale",
    }.items():
        for event in ("INSERT", "UPDATE", "DELETE"):
            columns = fields if event == "UPDATE" else ""
            row = "OLD" if event == "DELETE" else "NEW"
            conn.execute(f"""
                CREATE TRIGGER IF NOT EXISTS revision_{table}_{event}
                AFTER {event}{columns} ON {table}
                BEGIN
                    INSERT INTO memory_revisions VALUES ({row}.user_id, 1)
                    ON CONFLICT(user_id) DO UPDATE SET revision = revision + 1;
                END""")
    conn.execute("""
        CREATE TRIGGER IF NOT EXISTS stale_fact_pages
        AFTER UPDATE OF content, state, valid_until ON memory_facts
        WHEN NEW.state IN ('inhibited', 'archived') OR NEW.content != OLD.content
             OR NEW.valid_until IS NOT NULL
        BEGIN
            UPDATE memory_entity_pages SET stale = 1 WHERE user_id = OLD.user_id
            AND (instr(source_fact_ids, json_quote(OLD.fact_id)) > 0
                 OR EXISTS (SELECT 1 FROM memory_evidence e
                            WHERE e.fact_id = OLD.fact_id
                            AND instr(source_relation_ids, json_quote(e.relation_id)) > 0));
        END""")
