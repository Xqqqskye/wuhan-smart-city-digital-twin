"""Token & CNY cost accounting for LLM + Embedding evaluation runs."""

from __future__ import annotations

import json
import math
from dataclasses import dataclass, field
from typing import Any

from server.telemetry import estimate_llm_cost_cny


def estimate_tokens(text_or_obj: Any) -> int:
    """Fast deterministic token estimator (~1.5 chars/token for mixed CJK+JSON)."""
    raw = text_or_obj if isinstance(text_or_obj, str) else json.dumps(text_or_obj, ensure_ascii=False)
    if not raw:
        return 0
    cjk = sum(1 for ch in raw if "\u4e00" <= ch <= "\u9fff")
    other = len(raw) - cjk
    return max(1, math.ceil(cjk * 0.75 + other / 3.8))


@dataclass
class CostTracker:
    model: str = "qwen-plus"
    records: list[dict[str, Any]] = field(default_factory=list)

    def add(self, label: str, *, prompt_tokens: int, completion_tokens: int = 0, model: str | None = None) -> float:
        m = model or self.model
        cost = estimate_llm_cost_cny(m, prompt_tokens, completion_tokens)
        self.records.append({
            "label": label,
            "model": m,
            "promptTokens": int(prompt_tokens),
            "completionTokens": int(completion_tokens),
            "totalTokens": int(prompt_tokens) + int(completion_tokens),
            "costCny": cost,
        })
        return cost

    def summary(self) -> dict[str, Any]:
        total_in = sum(r["promptTokens"] for r in self.records)
        total_out = sum(r["completionTokens"] for r in self.records)
        total_cost = round(sum(r["costCny"] for r in self.records), 6)
        n = max(1, len(self.records))
        return {
            "calls": len(self.records),
            "totalPromptTokens": total_in,
            "totalCompletionTokens": total_out,
            "totalTokens": total_in + total_out,
            "avgPromptTokens": round(total_in / n, 1),
            "totalCostCny": total_cost,
            "avgCostPerCallCny": round(total_cost / n, 6),
        }
