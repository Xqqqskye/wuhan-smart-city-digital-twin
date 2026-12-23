"""Failure-Driven Self-Evolution & Trace Replay Harness.

Implements the closed-loop engineering lifecycle:
  Failure / Human Override Trace -> Structured Failure Diagnosis ->
  Distilled Regression Rule & Case -> Automated Regression Verification
  (proves new bug fixed AND zero regressions on existing suite).
"""

from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any

from server.siting import evaluate_site_selection
from server.state_graph import SQLiteCheckpointer
from server.supervisor_graph import route_deterministic

EVAL_DIR = Path(__file__).resolve().parent
EVOLVED_CASES_PATH = EVAL_DIR / "evolved_regression_cases.json"


def distill_failure_to_regression_case(
    *,
    case_id: str,
    failure_type: str,
    query_or_payload: dict[str, Any],
    observed_bug: str,
    expected_invariant: dict[str, Any],
    fix_rule: str,
    store_path: Path | None = None,
) -> dict[str, Any]:
    """Persist a structured regression case distilled from a failed trace or human correction."""
    path = store_path or EVOLVED_CASES_PATH
    existing: list[dict[str, Any]] = []
    if path.exists():
        try:
            loaded = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(loaded, list):
                existing = loaded
        except Exception:
            existing = []

    record = {
        "caseId": case_id,
        "failureType": failure_type,
        "input": query_or_payload,
        "observedBug": observed_bug,
        "expectedInvariant": expected_invariant,
        "fixRule": fix_rule,
        "capturedAt": time.strftime("%Y-%m-%d %H:%M:%S"),
    }
    existing = [r for r in existing if r.get("caseId") != case_id]
    existing.append(record)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(existing, ensure_ascii=False, indent=2), encoding="utf-8")
    return record


async def verify_evolved_regressions(
    cases: list[dict[str, Any]] | None = None,
    *,
    store_path: Path | None = None,
) -> dict[str, Any]:
    """Replay every distilled regression case against current runtime and verify 100% pass."""
    path = store_path or EVOLVED_CASES_PATH
    if cases is None:
        if not path.exists():
            return {"total": 0, "passed": 0, "passRate": 1.0, "details": []}
        cases = json.loads(path.read_text(encoding="utf-8"))

    details: list[dict[str, Any]] = []
    passed = 0
    for c in cases:
        ftype = c.get("failureType")
        inp = c.get("input") or {}
        inv = c.get("expectedInvariant") or {}
        ok = False
        actual: Any = None

        if ftype == "routing":
            res = route_deterministic(inp.get("query", ""), inp.get("context") or {})
            actual = {"id": res["id"], "toolNames": res["toolNames"]}
            ok = (
                res["id"] == inv.get("expectedAgentId")
                and all(t in res["toolNames"] for t in inv.get("mustIncludeTools", []))
                and all(t not in res["toolNames"] for t in inv.get("mustExcludeTools", []))
            )
        elif ftype == "siting_constraint":
            cp = SQLiteCheckpointer(":memory:")
            res = await evaluate_site_selection(inp, checkpointer=cp)
            actual = {
                "decisionMode": res["verdict"]["decisionMode"],
                "violationKeys": sorted({v["constraint"] for cand in res["candidates"] for v in cand["violations"]}),
            }
            ok = (
                actual["decisionMode"] == inv.get("expectedDecisionMode")
                and all(k in actual["violationKeys"] for k in inv.get("mustTriggerViolations", []))
            )

        if ok:
            passed += 1
        details.append({"caseId": c.get("caseId"), "failureType": ftype, "passed": ok, "actual": actual})

    total = len(cases)
    return {
        "total": total,
        "passed": passed,
        "passRate": round(passed / total, 4) if total else 1.0,
        "details": details,
    }
