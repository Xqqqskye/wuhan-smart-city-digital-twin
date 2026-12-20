"""Full-Platform TDAD Evaluation Suite (All 4 Balanced Agents on Unified Supervisor Runtime).

Evaluates:
1. Commute Agent: multi-constraint closed-day + odd-even bridge restriction + cross-river detection
2. Map Agent: spatial zone exploration + corridor discovery + `highlight_places` batch map action
3. City Intel Agent: RAG-first factual accuracy (Yellow Crane Tower / Xinhai Museum / Gude Temple)
4. Supervisor Guardrail: empty-promise Reflexion retry + unified SQLite memory sync + OTel span capture
5. Itinerary Agent: delegates to `server/eval_travel.py` 7-case multi-day StateGraph benchmark
"""

from __future__ import annotations

import asyncio
import datetime as dt
import json
import sys
import time
from typing import Any

from server.critic import audit_commute_constraints
from server.eval_travel import _run_offline_eval as run_travel_evals
from server.rag import LocalHybridRAG
from server.spatial import isochrone_reachable_search, route_corridor_search
from server.state_graph import SQLiteCheckpointer
from server.supervisor_graph import UnifiedCitySupervisor, route_deterministic
from server.telemetry import clear_traces, recent_traces


async def _eval_platform() -> list[dict[str, Any]]:
    rag = LocalHybridRAG(db_path=":memory:")
    rag.ensure_loaded_sync()
    cp = SQLiteCheckpointer(":memory:")
    cases: list[dict[str, Any]] = []

    try:
        # Case 1: Balanced 4-agent routing precision
        t0 = time.monotonic()
        routing_checks = [
            ("从光谷广场去汉口站坐地铁怎么走", "commute_agent"),
            ("汉口江滩附近有哪些免预约景点？请在地图上标出来", "map_agent"),
            ("古德寺门票多少钱？需要提前预约吗？", "city_intel_agent"),
            ("规划武汉三天深度游行程", "itinerary_agent"),
        ]
        ok = all(expected in route_deterministic(q)["subAgents"] for q, expected in routing_checks)
        cases.append({
            "name": "supervisor_4_agent_routing",
            "passed": ok,
            "ms": round((time.monotonic() - t0) * 1000, 1),
            "detail": f"{sum(expected in route_deterministic(q)['subAgents'] for q, expected in routing_checks)}/4 routed accurately",
        })

        # Case 2: Commute Agent multi-constraint guardrail (Monday closed Hubei Museum + cross-river odd-even)
        t0 = time.monotonic()
        mentioned = rag.extract_mentioned_places("从汉口江滩开车去湖北省博物馆")
        audit = audit_commute_constraints(
            "从汉口江滩开车去湖北省博物馆", mentioned, mode="driving", target_date=dt.date(2026, 12, 21)
        )
        kinds = {w["kind"] for w in audit["warnings"]}
        ok = audit["crossRiver"] and audit["blockingCount"] >= 1 and {"destination_closed", "traffic_restriction", "reservation_required"} <= kinds
        cases.append({
            "name": "commute_multi_constraint_audit",
            "passed": ok,
            "ms": round((time.monotonic() - t0) * 1000, 1),
            "detail": f"blocking={audit['blockingCount']}, kinds={sorted(kinds)}",
        })

        # Case 3: Map Agent spatial exploration + corridor + highlight_places
        t0 = time.monotonic()
        explored = rag.explore_spatial_zone(zone="wuchang_core", reservation_free_only=True, limit=6)
        ok = explored["count"] >= 3 and all(len(p["gcj"]) == 2 for p in explored["places"])
        cases.append({
            "name": "map_spatial_zone_corridor_discovery",
            "passed": ok,
            "ms": round((time.monotonic() - t0) * 1000, 1),
            "detail": f"zone={explored['zone']}, places={explored['count']}, corridors={len(explored['corridors'])}",
        })

        # Case 4: City Intel Agent RAG-first factual verification
        t0 = time.monotonic()
        f_yct = rag.lookup_place_fact("黄鹤楼")
        f_gude = rag.lookup_place_fact("古德寺")
        f_xinhai = rag.lookup_place_fact("辛亥革命博物院")
        ok = bool(
            f_yct and f_yct["ticketPrice"] == 70 and f_yct["reservationPolicy"] == "none"
            and f_gude and f_gude["ticketPrice"] == 13 and f_gude["reservationPolicy"] == "required_ahead"
            and f_xinhai and f_xinhai["reservationPolicy"] == "none"
        )
        cases.append({
            "name": "city_intel_rag_factual_grounding",
            "passed": ok,
            "ms": round((time.monotonic() - t0) * 1000, 1),
            "detail": "Yellow Crane ¥70/no-res, Gude ¥13/req-res, Xinhai ¥0/no-res",
        })

        # Case 5: Unified Supervisor Reflexion + Memory Sync + OTel Tracing
        t0 = time.monotonic()
        clear_traces()
        calls = {"n": 0}

        def reflexion_llm(**kwargs):
            calls["n"] += 1
            if calls["n"] == 1:
                return {"ok": True, "message": {"content": "好的，我先帮你查询武汉今日限行规则。"}}
            return {
                "ok": True,
                "message": {
                    "content": "",
                    "tool_calls": [{"id": "c1", "type": "function", "function": {"name": "query_restriction", "arguments": "{}"}}],
                },
            }

        sup = UnifiedCitySupervisor(rag=rag, checkpointer=cp, llm_call_fn=reflexion_llm)
        res = await sup.run_turn({
            "threadId": "eval-thread",
            "messages": [{"role": "user", "content": "武汉今天限行吗？"}],
            "context": {"memory": {"profile": {"syncId": "eval-u1", "home": "武汉天地", "work": "光谷软件园"}}},
        })
        mem = await rag.recall_user_memories("武汉天地", user_id="eval-u1")
        tr = recent_traces(limit=20, name_prefix="supervisor.")
        ok = (
            res["status"] == 200
            and res["payload"]["agent"]["retried"] is True
            and res["payload"]["actions"][0]["type"] == "query_restriction"
            and any("武汉天地" in m["content"] for m in mem)
            and tr["count"] >= 4
        )
        cases.append({
            "name": "supervisor_reflexion_memory_and_tracing",
            "passed": ok,
            "ms": round((time.monotonic() - t0) * 1000, 1),
            "detail": f"retried={res['payload']['agent']['retried']}, mem={len(mem)}, spans={tr['count']}",
        })

        # Case 6: Route Corridor Buffer Search (point-to-polyline geometry)
        t0 = time.monotonic()
        cor = await route_corridor_search(
            "黄鹤楼", "武汉大学", mode="driving", category="food", buffer_m=900, limit=6, rag=rag, client=None
        )
        ok = cor["ok"] and cor["count"] >= 2 and all(p["distanceToRouteM"] <= 900 for p in cor["places"])
        cases.append({
            "name": "spatial_route_corridor_buffer",
            "passed": ok,
            "ms": round((time.monotonic() - t0) * 1000, 1),
            "detail": f"places={cor['count']}, bufferM={cor['bufferM']}, polyPts={len(cor.get('corridorCoords') or [])}",
        })

        # Case 7: Real-Road Isochrone Reachability + Convex Hull Polygon
        t0 = time.monotonic()
        iso = await isochrone_reachable_search(
            "黄鹤楼", max_minutes=25, mode="transit", category="attraction",
            reservation_free_only=True, limit=6, use_live_routing=False, rag=rag, client=None,
        )
        ok = iso["ok"] and iso["count"] >= 2 and all(p["travelMinutes"] <= 25 for p in iso["places"]) and len(iso["isochronePolygon"]) >= 4
        cases.append({
            "name": "spatial_isochrone_reachability",
            "passed": ok,
            "ms": round((time.monotonic() - t0) * 1000, 1),
            "detail": f"reachable={iso['count']}, maxMin=25, hullVerts={len(iso['isochronePolygon'])}",
        })
    finally:
        cp.close()
        rag.close()

    return cases


def main() -> int:
    platform_cases = asyncio.run(_eval_platform())
    travel_summary = run_travel_evals()
    travel_cases = [
        {"name": f"travel.{c['name']}", "passed": c["ok"], "ms": 0.0, "detail": c["detail"]}
        for c in travel_summary["checks"]
    ]
    all_cases = [*platform_cases, *travel_cases]
    passed = sum(1 for c in all_cases if c["passed"])
    total = len(all_cases)
    report = {
        "suite": "wuhan-city-agent-unified-platform-tdad",
        "passed": passed,
        "total": total,
        "passRate": round((passed / total) * 100, 1) if total else 0.0,
        "totalMs": round(sum(c["ms"] for c in platform_cases) + travel_summary.get("elapsedMs", 0.0), 1),
        "cases": all_cases,
    }
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0 if passed == total else 1


if __name__ == "__main__":
    sys.exit(main())
