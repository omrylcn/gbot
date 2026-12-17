"""Atomic memory mutations. No network calls while holding a write lock."""

from __future__ import annotations

import json
import sqlite3
import uuid
from dataclasses import dataclass
from typing import Any

# A triple can outlive one of its supporting facts. source_fact remains
# the representative pointer for older readers. Never guess legacy links.
EVIDENCE_SCHEMA = """
CREATE TABLE IF NOT EXISTS memory_evidence (
    fact_id TEXT REFERENCES memory_facts(fact_id) ON DELETE CASCADE,
    relation_id TEXT REFERENCES memory_relations(relation_id) ON DELETE CASCADE,
    PRIMARY KEY (fact_id, relation_id)
);
CREATE INDEX IF NOT EXISTS evidence_by_relation ON memory_evidence(relation_id);
INSERT OR IGNORE INTO memory_evidence
    SELECT f.fact_id, r.relation_id FROM memory_relations r
    JOIN memory_facts f ON f.fact_id = r.source_fact AND f.user_id = r.user_id;

CREATE TRIGGER IF NOT EXISTS retire_evidence AFTER UPDATE OF valid_until ON memory_facts
WHEN OLD.valid_until IS NULL AND NEW.valid_until IS NOT NULL
BEGIN
    UPDATE memory_relations SET source_fact = COALESCE((
        SELECT e.fact_id FROM memory_evidence e JOIN memory_facts f USING(fact_id)
        WHERE e.relation_id = memory_relations.relation_id AND f.valid_until IS NULL
        ORDER BY f.rowid DESC LIMIT 1
    ), OLD.fact_id)
    WHERE user_id = OLD.user_id AND source_fact = OLD.fact_id AND valid_until IS NULL;

    UPDATE memory_relations SET valid_until = NEW.valid_until
    WHERE user_id = OLD.user_id AND source_fact = OLD.fact_id AND valid_until IS NULL;
END;

CREATE TRIGGER IF NOT EXISTS stale_relation_pages AFTER UPDATE OF valid_until ON memory_relations
WHEN OLD.valid_until IS NULL AND NEW.valid_until IS NOT NULL
BEGIN
    UPDATE memory_entity_pages SET stale = 1 WHERE user_id = OLD.user_id
    AND instr(source_relation_ids, json_quote(OLD.relation_id)) > 0;
END;
"""


@dataclass(frozen=True)
class Change:
    """One audited decision with its supporting edges."""

    action: str
    target: str | None
    fact: dict[str, Any] | None = None
    relations: tuple[dict[str, str], ...] = ()


def apply(conn: sqlite3.Connection, user_id: str, change: Change) -> None:
    if change.target:
        live = conn.execute(
            """SELECT 1 FROM memory_facts WHERE user_id = ? AND fact_id = ?
               AND valid_until IS NULL AND state IN ('active', 'weak')""",
            (user_id, change.target),
        ).fetchone()
        if not live:
            raise ValueError("Memory target changed or is outside this user")
        archive(conn, change.target, change.fact["fact_id"] if change.fact else None)
    if change.fact:
        insert_fact(conn, user_id=user_id, **change.fact)
        for edge in change.relations:
            insert_relation(
                conn, uuid.uuid4().hex[:8], user_id, **edge, source_fact=change.fact["fact_id"]
            )


def insert_fact(
    conn: sqlite3.Connection,
    fact_id: str,
    user_id: str,
    content: str,
    fact_type: str = "semantic",
    source: str = "extraction",
    source_session: str | None = None,
    source_channel: str | None = None,
    confidence: float = 1.0,
    importance: float = 0.5,
    keywords: list[str] | None = None,
    category: str | None = None,
    embedding: list[float] | None = None,
    schema_revision: str | None = None,
    source_turns: list[int] | None = None,
) -> None:
    cursor = conn.execute(
        """INSERT INTO memory_facts
           (fact_id, user_id, content, fact_type, source,
            source_session, source_channel, confidence, importance,
            keywords, category, schema_revision, source_turns)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (
            fact_id,
            user_id,
            content,
            fact_type,
            source,
            source_session,
            source_channel,
            confidence,
            importance,
            json.dumps(keywords) if keywords else None,
            category,
            schema_revision,
            json.dumps(source_turns) if source_turns else None,
        ),
    )
    # Store embedding in vec table (same transaction)
    if embedding:
        rowid = cursor.lastrowid
        conn.execute("DELETE FROM vec_memory_facts WHERE rowid = ?", (rowid,))
        conn.execute(
            "INSERT INTO vec_memory_facts(rowid, embedding) VALUES (?, ?)",
            (rowid, json.dumps(embedding)),
        )


def archive(conn: sqlite3.Connection, fact_id: str, superseded_by: str | None = None) -> None:
    row = conn.execute(
        "SELECT rowid, user_id FROM memory_facts WHERE fact_id = ?",
        (fact_id,),
    ).fetchone()
    conn.execute(
        """UPDATE memory_facts
           SET valid_until = CURRENT_TIMESTAMP,
               state = 'archived',
               superseded_by = ?,
               updated_at = CURRENT_TIMESTAMP
           WHERE fact_id = ?""",
        (superseded_by, fact_id),
    )
    if row:
        conn.execute("DELETE FROM vec_memory_facts WHERE rowid = ?", (row[0],))
        # Faz 22D Step 7 — mark dependent entity pages stale
        # so the compiler refreshes them on the next cycle.
        pattern = f'%"{fact_id}"%'
        conn.execute(
            """UPDATE memory_entity_pages
                   SET stale = 1
                   WHERE user_id = ? AND source_fact_ids LIKE ?""",
            (row["user_id"], pattern),
        )


def insert_relation(
    conn: sqlite3.Connection,
    relation_id: str,
    user_id: str,
    source_entity: str,
    relation: str,
    target_entity: str,
    confidence: float = 1.0,
    source_fact: str | None = None,
    canonical_source: str | None = None,
    canonical_target: str | None = None,
    source_type: str | None = None,
    target_type: str | None = None,
) -> None:
    row = conn.execute(
        """INSERT INTO memory_relations
               (relation_id, user_id, source_entity, relation,
                target_entity, canonical_source, canonical_target,
                confidence, source_fact, source_type, target_type)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
           ON CONFLICT(user_id, source_entity, relation, target_entity)
               WHERE valid_until IS NULL
               DO UPDATE SET
                   confidence = excluded.confidence,
                   source_fact = COALESCE(excluded.source_fact, memory_relations.source_fact),
                   source_type = COALESCE(excluded.source_type, memory_relations.source_type),
                   target_type = COALESCE(excluded.target_type, memory_relations.target_type),
                   canonical_source = excluded.canonical_source,
                   canonical_target = excluded.canonical_target
           RETURNING relation_id""",
        (
            relation_id,
            user_id,
            source_entity,
            relation,
            target_entity,
            canonical_source,
            canonical_target,
            confidence,
            source_fact,
            source_type,
            target_type,
        ),
    ).fetchone()
    if source_fact:
        conn.execute(
            """INSERT OR IGNORE INTO memory_evidence(fact_id, relation_id)
               SELECT fact_id, ? FROM memory_facts WHERE fact_id = ? AND user_id = ?""",
            (row[0], source_fact, user_id),
        )
