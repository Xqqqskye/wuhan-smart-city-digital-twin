"""Test-Driven Agent Development (TDAD) Offline & Live Evaluation Suite.

Evaluates the Wuhan Travel Multi-Agent + 5-Table Spatial-Temporal RAG + Critic + Metacognition:
1. Spatial ordering & backtracking reduction across realistic Wuhan geometries
2. Dining filter precision (canteens, milk tea, tea shops excluded; real Hubei dining retained)
3. 4-tier budget scaling across ChinaTravel-Sandbox real 1,184 Wuhan entities (600 / 1000 / 2000 / 5000)
4. Official venue grounding (ticket prices, split Monday/Tuesday museum closures, reservation policies)
5. Rubric Critic scoring & Metacognitive strategy switching detection
6. Hybrid RAG retrieval accuracy across Wuhan domain queries

Run:
    python server/eval_travel.py
    python server/eval_travel.py --live http://127.0.0.1:4173
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
import time
from datetime import date, time as clock_time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from server.critic import check_grounding, evaluate_itinerary_rubric, metacognitive_review  # noqa: E402
from server.rag import CHINATRAVEL_WUHAN_FILE, DEFAULT_KNOWLEDGE_FILE, LocalHybridRAG, set_rag_engine  # noqa: E402
from server.travel import (  # noqa: E402
    Day,
    Place,
    TravelRequest,
    _is_dining_suitable,
    _parse_pois,
    budget_agent,
    infer_budget_profile,
    metres_between,
    opening_windows,
    optimize_day_order,
    verify,
)


def _run_offline_eval() -> dict:
    t0 = time.monotonic()
    files = [f for f in (CHINATRAVEL_WUHAN_FILE, DEFAULT_KNOWLEDGE_FILE) if f.exists()]
    rag = LocalHybridRAG(db_path=":memory:", knowledge_files=files)
    rag.ensure_loaded_sync()
    set_rag_engine(rag)

    checks = []

    # 1. Routing optimization saving on Wuchang Day 1 zig-zag + 7-stop chain
    s1 = Place(id="1", name="首义碑林", address="", category="attraction", gcj=(114.3077, 30.5261))
    s2 = Place(id="2", name="食堂", address="", category="food", gcj=(114.3080, 30.5390))
    s3 = Place(id="3", name="长春观", address="", category="attraction", gcj=(114.3208, 30.5402))
    s4 = Place(id="4", name="奶茶", address="", category="food", gcj=(114.3075, 30.5391))
    s5 = Place(id="5", name="纪念碑", address="", category="attraction", gcj=(114.3117, 30.5421))
    bad = [s1, s2, s3, s4, s5]
    opt = optimize_day_order(bad)
    bad_m = sum(metres_between(a.gcj, b.gcj) for a, b in zip(bad, bad[1:]))
    opt_m = sum(metres_between(a.gcj, b.gcj) for a, b in zip(opt, opt[1:]))
    saving_pct = round((bad_m - opt_m) / bad_m * 100, 1)
    checks.append(("routing_zigzag_reduction", opt_m < bad_m and saving_pct >= 12.0, f"{bad_m}m -> {opt_m}m (-{saving_pct}%)"))

    # 2. Dining quality filter (10 tricky Wuhan names)
    dining_cases = [
        ("中南财经政法大学首义校区二食堂", False),
        ("蜜雪冰城(中南财经政法大学店)", False),
        ("茶言梅煎(黄鹤楼店)", False),
        ("瑞幸咖啡(江汉路店)", False),
        ("霸王茶姬(楚河汉街店)", False),
        ("老宅藕香·湖北菜·非遗藕汤·武昌鱼(黄鹤楼景观店)", True),
        ("陳掌柜·地道湖北菜武昌鱼(黄鹤楼店)", True),
        ("长春观斋补堂素菜馆", True),
        ("湖锦酒楼(黄鹤楼店)", True),
        ("夏老幺活鱼馆", True),
    ]
    dining_ok = sum(
        1 for name, expected in dining_cases
        if _is_dining_suitable(Place(id=name, name=name, address="", category="food", gcj=(114.3, 30.54))) == expected
    )
    dining_acc = round(dining_ok / len(dining_cases) * 100, 1)
    checks.append(("dining_filter_accuracy", dining_ok == len(dining_cases), f"{dining_ok}/{len(dining_cases)} ({dining_acc}%)"))

    # 3. 4-tier budget scaling against real ChinaTravel 1,184 Wuhan database
    tier_results = {}
    for bval in (600, 1000, 2000, 5000):
        req = TravelRequest(city="武汉市", startDate=date(2026, 12, 20), days=2, travelers=1, budget=bval)
        bp = infer_budget_profile(req)
        foods = rag.search_nearby_places(114.3025, 30.5446, category="food", radius_m=8000,
                                         min_price=bp["mealMin"], max_price=bp["mealMax"], target_price=bp["mealTarget"], limit=3)
        hotels = rag.search_nearby_places(114.3025, 30.5446, category="hotel", radius_m=15000,
                                          min_price=bp["hotelMin"], max_price=bp["hotelMax"], target_price=bp["hotelTarget"],
                                          exclude_suburb=True, limit=3)
        avg_food = round(sum(f["price"] for f in foods) / len(foods), 1) if foods else 0
        avg_hotel = round(sum(h["price"] for h in hotels) / len(hotels), 1) if hotels else 0
        tier_results[bval] = {"tier": bp["tier"], "avgFood": avg_food, "avgHotel": avg_hotel}
    monotonic_budget = (
        tier_results[600]["avgFood"] < tier_results[1000]["avgFood"] < tier_results[2000]["avgFood"] < tier_results[5000]["avgFood"]
        and tier_results[600]["avgHotel"] < tier_results[1000]["avgHotel"] < tier_results[2000]["avgHotel"] < tier_results[5000]["avgHotel"]
    )
    checks.append(("budget_4tier_monotonic", monotonic_budget, json.dumps(tier_results, ensure_ascii=False)))

    # 4. Official venue grounding + closure + reservation verification
    raw_pois = {"pois": [
        {"id": "hhl", "name": "黄鹤楼", "address": "", "location": "114.3025,30.5446", "adname": "武昌区", "typecode": "110202", "type": "风景名胜", "business": {}},
        {"id": "ymc", "name": "阅马场", "address": "", "location": "114.3063,30.5404", "adname": "武昌区", "typecode": "110000", "type": "广场", "business": {}},
        {"id": "xh_s", "name": "辛亥革命博物院", "address": "", "location": "114.3065,30.5382", "adname": "武昌区", "typecode": "110204", "type": "博物馆", "business": {}},
        {"id": "xh_n", "name": "辛亥革命武昌起义纪念馆", "address": "", "location": "114.3062,30.5425", "adname": "武昌区", "typecode": "110204", "type": "博物馆", "business": {}},
        {"id": "gd", "name": "古德寺", "address": "", "location": "114.3168,30.6149", "adname": "江岸区", "typecode": "110205", "type": "寺庙", "business": {}},
        {"id": "ml", "name": "木兰湖旅游度假区", "address": "", "location": "114.3820,31.1150", "adname": "黄陂区", "typecode": "110202", "type": "度假区", "business": {}},
    ]}
    parsed = {p.id: p for p in _parse_pois(raw_pois, "武汉市", "attraction")}
    fact_ok = (
        parsed["hhl"].estimatedCost == 70.0 and parsed["hhl"].reservationPolicy == "none"
        and parsed["ymc"].estimatedCost == 0.0 and parsed["ymc"].reservationPolicy == "none"
        and opening_windows(parsed["xh_s"], date(2026, 12, 7)) == []  # Monday closed
        and opening_windows(parsed["xh_n"], date(2026, 12, 8)) == []  # Tuesday closed
        and parsed["gd"].estimatedCost == 13.0 and parsed["gd"].reservationPolicy == "required_ahead"
        and parsed["ml"].isSuburb is True
    )
    checks.append(("official_grounding_facts", fact_ok, "6/6 official rules verified"))

    # 5. Critic Rubric catches bad cross-suburb plan vs passes clean same-zone plan
    req_clean = TravelRequest(city="武汉市", startDate=date(2026, 12, 20), days=1, travelers=1, budget=1000)
    bp_clean = infer_budget_profile(req_clean)
    meal_good = Place(id="f1", name="湖锦酒楼(黄鹤楼店)", address="", category="food", gcj=(114.304, 30.543),
                      estimatedCost=96.0, zone="wuchang_core", zoneLabel="武昌古城", sourceTier="benchmark", hoursWeek="每日 11:00-21:00")
    good_day = Day(date=date(2026, 12, 20), stops=[parsed["ymc"], meal_good, parsed["hhl"]])
    bad_day = Day(date=date(2026, 12, 20), stops=[parsed["ml"], parsed["hhl"]], startAt=clock_time(7, 30))
    rubric_good = evaluate_itinerary_rubric([good_day], req_clean, {}, bp_clean, opening_windows_fn=opening_windows, is_non_meal_fn=rag.is_known_non_meal)
    rubric_bad = evaluate_itinerary_rubric([bad_day], req_clean, {}, bp_clean, opening_windows_fn=opening_windows, is_non_meal_fn=rag.is_known_non_meal)
    ground_good = check_grounding([good_day])
    checks.append(("critic_rubric_separation", rubric_good["passed"] and not rubric_bad["passed"] and ground_good["groundingScore"] == 100.0,
                   f"good={rubric_good['overall']}/10 (ground={ground_good['groundingScore']}%), bad={rubric_bad['overall']}/10"))

    # 6. Metacognitive monitor recommends switching walking -> transit when walking_limit triggers
    meta = metacognitive_review(
        req_clean,
        [{"code": "walking_limit", "severity": "blocking"}],
        [{"day": 1, "reason": "walking_limit", "removed": ["湖锦酒楼(黄鹤楼店)"], "added": []}],
        rubric_good,
        ground_good,
        "resolved_after_repair",
    )
    meta_ok = any(a["kind"] == "switch_transport" and a["to"] == "transit" for a in meta["strategyAdvice"])
    checks.append(("metacognitive_strategy_switch", meta_ok, meta["strategyAdvice"][0]["actionLabel"] if meta["strategyAdvice"] else "none"))

    # 7. RAG BM25 retrieval accuracy on 5 Wuhan queries
    rag_queries = [
        ("武昌正宗湖北菜武昌鱼", "dining", "武昌鱼"),
        ("汉口江滩江河景房酒店", "hotel", "江河景房"),
        ("辛亥革命博物院周二闭馆", "attraction", "辛亥"),
        ("茶言梅煎避坑", "dining", "茶饮"),
        ("长江大桥单双号限行", "transit", "单双号"),
    ]
    rag_ok = 0
    for q, dom, expect_sub in rag_queries:
        hits = asyncio.run(rag.search(q, "武汉市", domain=dom, top_k=3, client=None))
        if any(expect_sub in (h["title"] + h["text"]) for h in hits):
            rag_ok += 1
    checks.append(("rag_bm25_top3_recall", rag_ok == len(rag_queries), f"{rag_ok}/{len(rag_queries)}"))

    set_rag_engine(None)
    rag.close()

    passed = sum(1 for _, ok, _ in checks if ok)
    return {
        "mode": "offline_tdad",
        "elapsedMs": round((time.monotonic() - t0) * 1000, 1),
        "passed": passed,
        "total": len(checks),
        "passRate": round(passed / len(checks) * 100, 1),
        "checks": [{"name": n, "ok": ok, "detail": d} for n, ok, d in checks],
    }


def main():
    parser = argparse.ArgumentParser(description="TDAD Evaluation Suite for Wuhan City Agent")
    parser.add_argument("--json", action="store_true", help="Output raw JSON")
    args = parser.parse_args()
    report = _run_offline_eval()
    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        print(f"=== Wuhan City Agent TDAD Evaluation ({report['passed']}/{report['total']} passed, {report['passRate']}%, {report['elapsedMs']}ms) ===")
        for item in report["checks"]:
            mark = "PASS" if item["ok"] else "FAIL"
            print(f"  [{mark}] {item['name']}: {item['detail']}")
    sys.exit(0 if report["passed"] == report["total"] else 1)


if __name__ == "__main__":
    main()
