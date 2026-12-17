"""One editable contract for the extractor and the relation validator."""

from __future__ import annotations

from hashlib import sha256
from pathlib import Path

import yaml
from pydantic import BaseModel, Field


class Ontology(BaseModel):
    relations: dict[str, tuple[str, str]] = Field(min_length=1)
    instructions: str
    revision: str

    @classmethod
    def load(cls, path: Path) -> Ontology:
        text = path.read_text(encoding="utf-8")
        header, separator, _ = text.removeprefix("---\n").partition("\n---\n")
        if not separator or not text.startswith("---\n"):
            raise ValueError(f"Missing memory schema frontmatter in {path}")
        return cls(
            relations=yaml.safe_load(header)["relations"],
            instructions=text,
            revision=sha256(text.encode()).hexdigest()[:12],
        )

    def edge(self, raw: dict, count: int) -> tuple[int, dict[str, str]] | None:
        """Only a single-fact response can omit its evidence index."""
        index = raw.get("fact_index", 0 if count == 1 else None)
        if type(index) is not int or not 0 <= index < count:
            return None
        fields = (raw.get("source"), raw.get("relation"), raw.get("target"))
        if not all(isinstance(field, str) and field.strip() for field in fields):
            return None
        source, name, target = (field.strip() for field in fields)
        signature = self.relations.get(name)
        if not signature:
            return None
        domain, range_type = signature
        if (
            raw.get("source_type", domain) != domain
            or raw.get("target_type", range_type) != range_type
        ):
            return None
        return index, {
            "source_entity": source,
            "source_type": domain,
            "relation": name,
            "target_entity": target,
            "target_type": range_type,
        }
