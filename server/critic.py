"""Rubric-Based Critic Agent, Grounding Guardrail, Termination Gate & Metacognitive Monitor.

Implements key patterns from *AI Agents in Action (2nd Ed.)*:
- Ch 5.3.2 & Ch 7.3.5: Rubric-based Critic Agent driving Reflexion self-refinement.
- Ch 7.3.1–7.3.3: Grounding Guardrail auditing factual provenance of every stop.
- Ch 9.2.4: Explicit Termination Gate (early pass vs. stalled no-gain stop).
- Ch 10.1.1: Metacognitive Monitor detecting strategy-level failures (e.g., walking mode
  causing good restaurants to be pruned -> recommend switching to transit).
"""

from __future__ import annotations

import math
from typing import Any


def _metres(a: tuple[float, float], b: tuple[float, float]) -> int:
    lon = (b[0] - a[0]) * math.cos(math.radians((a[1] + b[1]) / 2))
    return round(111_195 * math.sqrt(lon * lon + (b[1] - a[1]) ** 2))


def evaluate_itinerary_rubric(
    days: list[Any],
    request: Any,
    weather: dict[str, Any],
    budget_profile: dict[str, Any],
    *,
    opening_windows_fn=None,
    is_non_meal_fn=None,
) -> dict[str, Any]:
    """Score a draft or confirmed itinerary on 5 explicit 0–10 rubric dimensions."""
    critiques: list[dict[str, Any]] = []
    n_days = max(1, len(days))

    # 1. Zone coherence (avoid cross-river / cross-zone / suburb mixing within the same day)
    zone_score = 10.0
    for idx, day in enumerate(days, 1):
        attrs = [s for s in day.stops if s.category == "attraction"]
        zones = {s.zone for s in attrs if getattr(s, "zone", "")}
        has_suburb = any(getattr(s, "isSuburb", False) for s in attrs)
        has_urban = any(not getattr(s, "isSuburb", False) for s in attrs)
        if has_suburb and has_urban:
            zone_score -= 5.0
            critiques.append({
                "dimension": "zone_coherence",
                "score": round(max(0.0, zone_score), 1),
                "day": idx,
                "message": f"第 {idx} 天将远郊景点与主城片区混排在同一天。",
                "suggestion": "请将远郊景点单独成日，或全部替换为同一主城片区景点。",
            })
        elif len(zones) > 1:
            penalty = 2.0 * (len(zones) - 1)
            zone_score -= penalty
            zone_labels = "、".join(sorted({getattr(s, "zoneLabel", "") or s.zone for s in attrs if getattr(s, "zone", "")}))
            critiques.append({
                "dimension": "zone_coherence",
                "score": round(max(0.0, zone_score), 1),
                "day": idx,
                "message": f"第 {idx} 天跨多个片区（{zone_labels}），可能产生跨江或长距离折返。",
                "suggestion": "尽量将同一天景点收敛在同一个片区内。",
            })
    zone_score = round(max(0.0, min(10.0, zone_score)), 1)

    # 2. Budget alignment (check whether meal & hotel prices fit the user's budget tier)
    budget_score = 10.0
    if request.budget is not None:
        m_min, m_max = budget_profile["mealMin"], budget_profile["mealMax"]
        h_min, h_max = budget_profile["hotelMin"], budget_profile["hotelMax"]
        meal_prices = [
            s.cost if s.cost is not None else s.estimatedCost
            for day in days for s in day.stops
            if s.category == "food" and (s.cost is not None or (s.estimatedCost is not None and s.estimatedCost > 0))
        ]
        hotel_prices = [
            s.cost if s.cost is not None else s.estimatedCost
            for day in days for s in day.stops
            if s.category == "hotel" and (s.cost is not None or (s.estimatedCost is not None and s.estimatedCost > 0))
        ]
        if meal_prices:
            avg_meal = sum(meal_prices) / len(meal_prices)
            if avg_meal < m_min * 0.7 or avg_meal > m_max * 1.25:
                budget_score -= 2.5
                critiques.append({
                    "dimension": "budget_alignment",
                    "score": round(max(0.0, budget_score), 1),
                    "day": None,
                    "message": f"当前人均餐标约 ¥{avg_meal:.0f}，与「{budget_profile['label']}」目标区间（¥{m_min:.0f}–¥{m_max:.0f}）偏差较大。",
                    "suggestion": "按目标消费档次匹配更契合预算的餐厅。",
                })
        if hotel_prices:
            avg_hotel = sum(hotel_prices) / len(hotel_prices)
            if avg_hotel < h_min * 0.75 or avg_hotel > h_max * 1.25:
                budget_score -= 2.5
                critiques.append({
                    "dimension": "budget_alignment",
                    "score": round(max(0.0, budget_score), 1),
                    "day": None,
                    "message": f"当前参考房价约 ¥{avg_hotel:.0f}/晚，与「{budget_profile['label']}」住宿区间（¥{h_min:.0f}–¥{h_max:.0f}）不够匹配。",
                    "suggestion": "替换为更符合预算档次的酒店。",
                })
    budget_score = round(max(0.0, min(10.0, budget_score)), 1)

    # 3. Pace and rhythm (attraction cap <=3, anti-consecutive-early-start, total dwell)
    pace_score = 10.0
    max_attr = 2 if request.pace == "relaxed" else 3
    early_days = 0
    prev_early = False
    for idx, day in enumerate(days, 1):
        attrs = [s for s in day.stops if s.category == "attraction"]
        if len(attrs) > max_attr:
            pace_score -= 2.0
            critiques.append({
                "dimension": "pace_and_rhythm",
                "score": round(max(0.0, pace_score), 1),
                "day": idx,
                "message": f"第 {idx} 天安排了 {len(attrs)} 个景点，超过「{request.pace}」节奏建议上限（{max_attr} 个）。",
                "suggestion": "精简该日景点数，留出游览与休息余量。",
            })
        start_t = day.startAt or request.dailyStart
        is_early = (start_t.hour * 60 + start_t.minute) < 8 * 60 + 30
        if is_early:
            early_days += 1
            if prev_early:
                pace_score -= 1.5
                critiques.append({
                    "dimension": "pace_and_rhythm",
                    "score": round(max(0.0, pace_score), 1),
                    "day": idx,
                    "message": f"第 {idx - 1}、{idx} 天连续早于 08:30 出发，节奏偏累。",
                    "suggestion": "避免连续两天安排早起行程。",
                })
        prev_early = is_early
    if n_days >= 3 and early_days > n_days / 3:
        pace_score -= 1.0
    pace_score = round(max(0.0, min(10.0, pace_score)), 1)

    # 4. Weather and opening hours compatibility
    weather_score = 10.0
    for idx, day in enumerate(days, 1):
        w = weather.get(day.date.isoformat()) or {}
        severe = bool(w.get("severe"))
        for stop in day.stops:
            if severe and stop.category == "attraction" and stop.venue == "outdoor":
                weather_score -= 2.5
                critiques.append({
                    "dimension": "weather_and_hours",
                    "score": round(max(0.0, weather_score), 1),
                    "day": idx,
                    "message": f"第 {idx} 天预报{w.get('label', '恶劣天气')}，但安排了户外景点「{stop.name}」。",
                    "suggestion": "恶劣天气日优先替换为室内博物馆、美术馆或展馆。",
                })
            if opening_windows_fn and stop.category != "hotel":
                if opening_windows_fn(stop, day.date) == []:
                    weather_score -= 3.5
                    critiques.append({
                        "dimension": "weather_and_hours",
                        "score": round(max(0.0, weather_score), 1),
                        "day": idx,
                        "message": f"第 {idx} 天的「{stop.name}」在 {day.date.isoformat()} 闭馆。",
                        "suggestion": f"避开闭馆日或将「{stop.name}」调整至其他日期。",
                    })
    weather_score = round(max(0.0, min(10.0, weather_score)), 1)

    # 5. Dining quality & diversity (no non-meals, no clustered meals < 500m, diverse restaurants)
    dining_score = 10.0
    seen_food_names: set[str] = set()
    for idx, day in enumerate(days, 1):
        meals = [s for s in day.stops if s.category == "food"]
        if not meals:
            dining_score -= 2.0
            critiques.append({
                "dimension": "dining_quality",
                "score": round(max(0.0, dining_score), 1),
                "day": idx,
                "message": f"第 {idx} 天缺少餐饮安排。",
                "suggestion": "为该日补充至少 1 顿沿途正餐。",
            })
        for meal in meals:
            if is_non_meal_fn and is_non_meal_fn(meal.name):
                dining_score -= 3.0
                critiques.append({
                    "dimension": "dining_quality",
                    "score": round(max(0.0, dining_score), 1),
                    "day": idx,
                    "message": f"第 {idx} 天正餐槽位出现非正餐/茶饮食堂「{meal.name}」。",
                    "suggestion": "替换为本地正餐餐厅。",
                })
            if meal.name in seen_food_names:
                dining_score -= 1.5
            seen_food_names.add(meal.name)
        if len(meals) >= 2 and _metres(meals[0].gcj, meals[1].gcj) < 400:
            dining_score -= 2.0
            critiques.append({
                "dimension": "dining_quality",
                "score": round(max(0.0, dining_score), 1),
                "day": idx,
                "message": f"第 {idx} 天两家餐厅（{meals[0].name}、{meals[1].name}）间距过近，易导致折返。",
                "suggestion": "按午/晚路线锚点分散选餐。",
            })
    dining_score = round(max(0.0, min(10.0, dining_score)), 1)

    dimensions = {
        "zone_coherence": zone_score,
        "budget_alignment": budget_score,
        "pace_and_rhythm": pace_score,
        "weather_and_hours": weather_score,
        "dining_quality": dining_score,
    }
    weights = {
        "zone_coherence": 0.25,
        "budget_alignment": 0.20,
        "pace_and_rhythm": 0.20,
        "weather_and_hours": 0.20,
        "dining_quality": 0.15,
    }
    overall = round(sum(dimensions[k] * weights[k] for k in dimensions), 2)
    min_dim = min(dimensions.values())
    passed = overall >= 7.8 and min_dim >= 6.0

    reflexion_lines = [f"- [{c['dimension']}] {c['message']} 建议：{c['suggestion']}" for c in critiques[:5]]
    return {
        "overall": overall,
        "passed": passed,
        "dimensions": dimensions,
        "critiques": critiques,
        "reflexionPrompt": "\n".join(reflexion_lines),
    }


def check_grounding(days: list[Any]) -> dict[str, Any]:
    """Grounding Guardrail: audit provenance of prices, hours, and reservation policies."""
    total = 0
    grounded = 0
    unverified_claims: list[str] = []
    source_breakdown: dict[str, int] = {"official": 0, "benchmark": 0, "amap": 0, "user": 0, "fallback": 0}

    for day in days:
        for stop in day.stops:
            total += 1
            tier = getattr(stop, "sourceTier", "") or ""
            has_price = stop.cost is not None or stop.estimatedCost is not None
            has_hours = bool(stop.hoursToday or stop.hoursWeek) or stop.category == "hotel"
            if stop.cost is not None:
                source_breakdown["user"] += 1
                grounded += 1
            elif tier == "official":
                source_breakdown["official"] += 1
                grounded += 1
            elif tier == "benchmark":
                source_breakdown["benchmark"] += 1
                grounded += 1
            elif has_price and has_hours:
                source_breakdown["amap"] += 1
                grounded += 1
            else:
                source_breakdown["fallback"] += 1
                missing = []
                if not has_price:
                    missing.append("价格")
                if not has_hours:
                    missing.append("营业时间")
                unverified_claims.append(f"{stop.name}缺少可核验{'与'.join(missing)}")

    score = round((grounded / total) * 100, 1) if total else 100.0
    return {
        "groundingScore": score,
        "groundedStops": grounded,
        "totalStops": total,
        "sourceBreakdown": source_breakdown,
        "unverifiedClaims": unverified_claims[:8],
    }


def metacognitive_review(
    request: Any,
    issues: list[dict[str, Any]],
    repairs: list[dict[str, Any]],
    rubric: dict[str, Any],
    grounding: dict[str, Any],
    termination_reason: str = "completed",
) -> dict[str, Any]:
    """Metacognitive Monitor: detect strategy-level mismatches instead of blindly pruning stops."""
    blocking = [i for i in issues if i.get("severity") == "blocking"]
    codes = {i.get("code") for i in issues}
    advice: list[dict[str, Any]] = []

    pruned_names = [name for rep in repairs for name in rep.get("removed", [])]
    if request.transport == "walking" and (
        "walking_limit" in codes or "time_overrun" in codes or any(rep.get("reason") in {"walking_limit", "time_overrun"} for rep in repairs)
    ):
        extra = f"（已因此精简 {'、'.join(pruned_names[:2])}）" if pruned_names else ""
        advice.append({
            "kind": "switch_transport",
            "from": "walking",
            "to": "transit",
            "message": f"检测到步行模式导致耗时或步行量触及上限{extra}。问题根源在于交通方式而非站点本身，建议切换为「公交 / 地铁」重新算路。",
            "actionLabel": "建议切换为公交/地铁",
        })

    if "budget_overrun" in codes:
        advice.append({
            "kind": "adjust_budget",
            "message": "当前方案在自动修订后仍超出设定预算，建议适当调高预算或替换为经济档酒店与免费文博景点。",
            "actionLabel": "调整预算或切换经济档",
        })

    if grounding.get("groundingScore", 100) < 70:
        advice.append({
            "kind": "low_grounding",
            "message": f"当前行程事实接地率为 {grounding['groundingScore']}%，部分站点缺少权威票价或营业时间，出发前建议核验。",
            "actionLabel": "核验待确认站点",
        })

    return {
        "terminationGate": termination_reason,
        "blockingCount": len(blocking),
        "rubricOverall": rubric.get("overall"),
        "groundingScore": grounding.get("groundingScore"),
        "strategyAdvice": advice,
    }
