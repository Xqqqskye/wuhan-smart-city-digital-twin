"""Badcase attribution & JSON export for regression tracking."""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

BADCASE_CATEGORIES = {
    "routing_error",
    "rag_miss",
    "grounding_violation",
    "memory_pollution",
    "coref_failure",
    "tool_misuse",
    "spatial_error",
}


@dataclass
class BadcaseRecord:
    case_id: str
    category: str
    query: str
    expected: str
    actual: str
    detail: str = ""
    timestamp: str = field(default_factory=lambda: datetime.now(timezone.utc).isoformat())


class BadcaseCollector:
    def __init__(self) -> None:
        self.items: list[BadcaseRecord] = []

    def record(self, case_id: str, category: str, query: str, expected: str, actual: str, detail: str = "") -> None:
        cat = category if category in BADCASE_CATEGORIES else "grounding_violation"
        self.items.append(BadcaseRecord(case_id=case_id, category=cat, query=query, expected=expected, actual=actual, detail=detail))

    def summary(self) -> dict[str, Any]:
        by_cat: dict[str, int] = {}
        for item in self.items:
            by_cat[item.category] = by_cat.get(item.category, 0) + 1
        return {
            "totalBadcases": len(self.items),
            "byCategory": by_cat,
            "items": [asdict(i) for i in self.items],
        }

    def save(self, path: str | Path) -> Path:
        target = Path(path)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(json.dumps(self.summary(), ensure_ascii=False, indent=2), encoding="utf-8")
        return target
