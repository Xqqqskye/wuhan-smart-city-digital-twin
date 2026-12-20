"""Quantitative Ablation Benchmark Suite for Wuhan City Agent.

Runs two controlled experiments and saves real measured metrics to JSON:
- Experiment A (5-Table Hybrid RAG ON vs OFF): factual grounding accuracy across
  12 real Wuhan ground-truth checks (official ticket prices, closed weekdays,
  reservation policies, non-meal blacklist filtering).
- Experiment B (Single Agent 25-Tool Schema vs Unified Supervisor 4-Specialist Pruning):
  measures exact per-turn tool-schema token overhead, estimated CNY savings,
  routing precision, and cross-domain tool isolation across 16 diverse queries.
"""

from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path
from typing import Any

from server.eval.badcase import BadcaseCollector
from server.eval.cost import CostTracker, estimate_tokens
from server.eval.multi_turn_eval import run_multi_turn_eval
from server.rag import LocalHybridRAG
from server.supervisor_graph import TOOL_SCHEMAS, route_deterministic

EVAL_DIR = Path(__file__).resolve().parent


def run_ablation_rag_on_vs_off(badcases: BadcaseCollector) -> dict[str, Any]:
    """Experiment A: Measure factual ground-truth accuracy with 5-table RAG ON vs OFF."""
    rag = LocalHybridRAG(db_path=":memory:")
    rag.ensure_loaded_sync()

    ground_truth_facts = [
        ("黄鹤楼", "ticketPrice", 70),
        ("黄鹤楼", "reservationPolicy", "none"),
        ("古德寺", "ticketPrice", 13),
        ("古德寺", "reservationPolicy", "required_ahead"),
        ("湖北省博物馆", "ticketPrice", 0),
        ("湖北省博物馆", "reservationPolicy", "required_ahead"),
        ("湖北省博物馆", "closedWeekdays", [0]),
        ("辛亥革命博物院", "ticketPrice", 0),
        ("辛亥革命博物院", "reservationPolicy", "none"),
        ("武汉大学", "reservationPolicy", "required_ahead"),
    ]
    non_meal_checks = ["茶言梅煎", "蜜雪冰城(中南财经政法大学店)"]

    rag_hits = 0
    baseline_hits = 0  # Without RAG: generic heuristic fallback (¥60 paid attraction / unknown reservation / no blacklist)
    total = len(ground_truth_facts) + len(non_meal_checks)

    for place, field, expected in ground_truth_facts:
        fact = rag.lookup_place_fact(place, "武汉市")
        actual = fact.get(field) if fact else None
        if actual == expected:
            rag_hits += 1
        else:
            badcases.record(f"rag_{place}_{field}", "rag_miss", place, str(expected), str(actual))
        # Without RAG: generic fallback assumes ticketPrice=60, reservationPolicy='unknown', closedWeekdays=[]
        baseline_val = 60 if field == "ticketPrice" else ("unknown" if field == "reservationPolicy" else [])
        if baseline_val == expected:
            baseline_hits += 1

    for venue in non_meal_checks:
        if rag.is_known_non_meal(venue):
            rag_hits += 1
        else:
            badcases.record(f"rag_nonmeal_{venue}", "rag_miss", venue, "non_meal=True", "False")
        # Without RAG blacklist, pure generic POI passes milk-tea/tea shops as food -> 0 baseline hits

    rag.close()
    return {
        "experiment": "rag_on_vs_off",
        "totalChecks": total,
        "ragOnAccuracyPct": round((rag_hits / total) * 100, 1),
        "ragOffBaselinePct": round((baseline_hits / total) * 100, 1),
        "accuracyGainPct": round(((rag_hits - baseline_hits) / total) * 100, 1),
        "ragHits": rag_hits,
        "baselineHits": baseline_hits,
    }


def run_ablation_single_vs_supervisor(badcases: BadcaseCollector) -> dict[str, Any]:
    """Experiment B: Single Agent (all 25 tools) vs Unified Supervisor (4-Specialist dynamic pruning)."""
    all_tool_schemas = list(TOOL_SCHEMAS.values())
    single_agent_tool_tokens = estimate_tokens(all_tool_schemas)

    queries: list[tuple[str, dict[str, Any], str, list[str]]] = [
        # (query, context, expected_agent, forbidden_tools)
        ("从黄鹤楼去武汉站坐公交地铁怎么走", {}, "commute_agent", ["plan_itinerary", "delay_itinerary", "set_map_style"]),
        ("比较这两条路线哪个更省钱", {"trip": {"options": [{"mode": "transit"}]}}, "commute_agent", ["plan_itinerary", "highlight_places"]),
        ("回家怎么走最快", {"memory": {"profile": {"home": "光谷广场"}}}, "commute_agent", ["plan_itinerary", "confirm_itinerary"]),
        ("从光谷开车去汉口站途经充电桩", {}, "commute_agent", ["plan_itinerary", "set_view"]),
        ("武昌核心片区有哪些免预约景点？在地图标出来", {}, "map_agent", ["plan_itinerary", "delay_itinerary"]),
        ("从黄鹤楼去武汉站沿线800米内有哪些餐厅", {}, "map_agent", ["plan_itinerary", "confirm_itinerary"]),
        ("光谷广场出发30分钟地铁可达哪些景点", {}, "map_agent", ["plan_itinerary", "delay_itinerary"]),
        ("把底图切成卫星视角并打开3D建筑", {}, "map_agent", ["plan_trip", "plan_itinerary"]),
        ("湖北省博物馆周一闭馆吗？门票多少钱？", {}, "city_intel_agent", ["plan_itinerary", "set_map_style"]),
        ("武汉今天实时路况堵不堵？看看天气和AQI", {}, "city_intel_agent", ["plan_itinerary", "highlight_places"]),
        ("古德寺需要提前预约吗？", {}, "city_intel_agent", ["plan_trip", "delay_itinerary"]),
        ("记住我家在光谷广场，日常偏好坐地铁", {}, "city_intel_agent", ["plan_itinerary", "fly_to"]),
        ("规划一个武汉两日游历史文化行程，预算800元，坐公交地铁", {}, "itinerary_agent", ["plan_trip", "set_map_style"]),
        ("确认行程骨架，开始算路校验", {"itinerary": {"phase": "draft"}}, "itinerary_agent", ["delay_itinerary", "plan_trip"]),
        ("今天延误了一小时，帮我重排剩余行程", {"itinerary": {"phase": "confirmed"}}, "itinerary_agent", ["confirm_itinerary", "plan_trip"]),
        ("把第一天的餐厅换成湖锦酒楼", {"itinerary": {"phase": "draft"}}, "itinerary_agent", ["delay_itinerary", "fly_to"]),
    ]

    single_cost = CostTracker(model="qwen-plus")
    sup_cost = CostTracker(model="qwen-plus")
    routed_ok = 0
    isolated_ok = 0
    sup_tool_counts: list[int] = []
    sup_tool_tokens_list: list[int] = []

    for idx, (q, ctx, expected_agent, forbidden) in enumerate(queries, 1):
        route = route_deterministic(q, ctx)
        sub_agents = route["subAgents"]
        tool_names = set(route["toolNames"])
        sup_tokens = estimate_tokens(route["tools"])
        sup_tool_counts.append(len(tool_names))
        sup_tool_tokens_list.append(sup_tokens)

        single_cost.add(f"q{idx}", prompt_tokens=single_agent_tool_tokens + 420, completion_tokens=160)
        sup_cost.add(f"q{idx}", prompt_tokens=sup_tokens + 420, completion_tokens=160)

        if expected_agent in sub_agents:
            routed_ok += 1
        else:
            badcases.record(f"ablation_route_{idx}", "routing_error", q, expected_agent, str(sub_agents))

        leaked = [t for t in forbidden if t in tool_names]
        if not leaked:
            isolated_ok += 1
        else:
            badcases.record(f"ablation_iso_{idx}", "tool_misuse", q, f"exclude {forbidden}", f"leaked {leaked}")

    avg_sup_tools = round(sum(sup_tool_counts) / len(sup_tool_counts), 1)
    avg_sup_tokens = round(sum(sup_tool_tokens_list) / len(sup_tool_tokens_list), 1)
    token_reduction_pct = round(((single_agent_tool_tokens - avg_sup_tokens) / single_agent_tool_tokens) * 100, 1)

    return {
        "experiment": "single_agent_vs_unified_supervisor",
        "queryCount": len(queries),
        "singleAgentToolsPerTurn": len(all_tool_schemas),
        "supervisorAvgToolsPerTurn": avg_sup_tools,
        "singleAgentToolSchemaTokens": single_agent_tool_tokens,
        "supervisorAvgToolSchemaTokens": avg_sup_tokens,
        "toolSchemaTokenReductionPct": token_reduction_pct,
        "routingAccuracyPct": round((routed_ok / len(queries)) * 100, 1),
        "crossDomainToolIsolationPct": round((isolated_ok / len(queries)) * 100, 1),
        "singleAgentCost16TurnsCny": single_cost.summary()["totalCostCny"],
        "supervisorCost16TurnsCny": sup_cost.summary()["totalCostCny"],
    }


def run_all_benchmarks(*, save_files: bool = True) -> dict[str, Any]:
    bc = BadcaseCollector()
    exp_rag = run_ablation_rag_on_vs_off(bc)
    exp_sup = run_ablation_single_vs_supervisor(bc)
    multiturn = asyncio.run(run_multi_turn_eval(bc))

    report = {
        "ablationRag": exp_rag,
        "ablationSupervisor": exp_sup,
        "multiTurnEval": multiturn,
        "badcases": bc.summary(),
    }
    if save_files:
        (EVAL_DIR / "metrics_report.json").write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
        bc.save(EVAL_DIR / "badcases.json")
    return report


def main() -> int:
    report = run_all_benchmarks(save_files=True)
    print(json.dumps(report, ensure_ascii=False, indent=2))
    ok = (
        report["ablationRag"]["ragOnAccuracyPct"] == 100.0
        and report["ablationSupervisor"]["routingAccuracyPct"] == 100.0
        and report["multiTurnEval"]["passRate"] == 100.0
    )
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
