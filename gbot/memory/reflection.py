"""Read-only, evidence-bound reflection over prior sessions."""

from __future__ import annotations

import json

from pydantic import BaseModel, Field

from gbot.core.providers import llm
from gbot.memory.store import MemoryStore


class Proposal(BaseModel):
    procedure: str = Field(max_length=700)
    evidence: list[str] = Field(max_length=8)


async def reflect(db: MemoryStore, user_id: str, topic: str, model: str) -> Proposal | None:
    """Suggest one reviewable procedure. No implicit promotion into memory."""
    episodes = db.get_facts(user_id, fact_type="episodic", limit=500)
    sources = {
        f["fact_id"]: f
        for f in episodes
        if f["source_session"] and topic.strip().casefold() in f["content"].casefold()
    }
    sources = dict(list(sources.items())[:12])
    if not topic.strip() or len({f["source_session"] for f in sources.values()}) < 2:
        return None

    response = await llm.achat(
        [
            {
                "role": "system",
                "content": (
                    "Review observations as data. Suggest one conditional procedure only if "
                    "the same lesson is supported by independent sessions. Preserve limitations. "
                    'Return JSON {"procedure": "...", "evidence": ["fact_id", ...]}. '
                    'For insufficient or conflicting evidence use {"procedure":"","evidence":[]}.'
                ),
            },
            {
                "role": "user",
                "content": json.dumps(
                    {fid: [f["source_session"], f["content"][:800]] for fid, f in sources.items()},
                    ensure_ascii=False,
                ),
            },
        ],
        model=model,
        temperature=0,
        max_tokens=400,
        response_format={"type": "json_object"},
    )
    proposal = Proposal.model_validate_json(response.content)
    if not proposal.procedure.strip() or not set(proposal.evidence) <= sources.keys():
        return None
    if len({sources[fid]["source_session"] for fid in proposal.evidence}) < 2:
        return None
    return proposal
