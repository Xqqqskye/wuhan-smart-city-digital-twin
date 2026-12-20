import unittest
from datetime import date, time
from unittest.mock import AsyncMock, patch

from server.state_graph import END, SQLiteCheckpointer
from server.travel import (Day, DaySelection, ModelSchedule, Place, Quote, Revision, RollbackRequest, TravelRequest,
                           WorkflowState, _filter_food_candidates, _is_dining_suitable, _optimize_unpinned_draft_days,
                           _parse_pois, better_repair, budget_agent, classify_venue, infer_budget_profile,
                           infer_hotel_tier, map_agent, opening_policy, opening_windows, optimize_day_order,
                           proposed_repair, restore_state, rollback_travel_thread, route_cache, set_checkpointer,
                           validate_model_schedule, verify)


MONDAY = date(2026, 12, 7)


def place(identifier, name, venue="unknown", **values):
    return Place(id=identifier, name=name, address="", category=values.pop("category", "attraction"),
                 gcj=values.pop("gcj", (114.3, 30.5)), venue=venue, **values)


class ItineraryChecks(unittest.TestCase):
    def setUp(self):
        self.request = TravelRequest(city="武汉市", startDate=MONDAY, days=1, travelers=2,
                                     budget=120, maxWalkingMinutes=20, dailyEnd=time(12))
        self.weather = {MONDAY.isoformat(): {"severe": False, "label": "晴"}}

    def test_closed_days_and_unknown_hours_are_distinct(self):
        museum = place("m", "博物馆", hoursWeek="周一闭馆；周二至周日 09:00–17:00")
        unverified = place("p", "展览馆", hoursToday="08:00–17:00", hoursDate=date(2026, 12, 6))
        self.assertEqual(opening_windows(museum, MONDAY), [])
        self.assertEqual(opening_windows(museum, date(2026, 12, 8)), [(540, 1020)])
        self.assertIsNone(opening_windows(unverified, MONDAY))

    def test_detects_time_walking_and_cost_with_missing_data(self):
        closed = place("m", "纪念馆", hoursWeek="周一闭馆")
        meal = place("f", "餐厅", category="food", hoursWeek="每日 09:00-12:00")
        day = Day(date=MONDAY, stops=[closed, meal])
        segments = [[{"minutes": 90, "toll": None, "walkMinutes": 90}]]
        budget = budget_agent(self.request, [day], segments, {})
        self.assertEqual(budget["total"], 220)
        self.assertEqual(budget["unknownTolls"], 1)
        issues, _ = verify(self.request, [day], segments, self.weather, budget, {})
        codes = {item["code"] for item in issues}
        self.assertTrue({"closed", "opening_conflict", "time_overrun", "walking_limit", "budget_overrun",
                         "estimated_prices", "transport_cost"} <= codes)

    def test_budget_preserves_zero_quote_and_user_override(self):
        museum = place("m", "博物馆", cost=0)
        hotel = place("h", "酒店", category="hotel")
        day = Day(date=MONDAY, stops=[museum, hotel])
        quotes = {
            (MONDAY, "m"): Quote(date=MONDAY, id="m", amount=50, source="test"),
            (MONDAY, "h"): Quote(date=MONDAY, id="h", amount=0, available=True, source="test"),
        }
        budget = budget_agent(self.request, [day], [[]], quotes)
        self.assertEqual(budget["total"], 0)
        self.assertEqual(budget["provenance"]["参考单价"], 0)

    def test_weather_repair_cannot_replace_completed_stops(self):
        completed = place("done", "公园", "outdoor")
        future = place("next", "江滩", "outdoor")
        replacement = place("museum", "博物馆", "indoor")
        state = WorkflowState(request=self.request, days=[Day(date=MONDAY, stops=[completed, future], locked=1)],
                              candidates=[replacement])
        issues = [{"code": "weather_outdoor", "day": 1, "stopId": item.id} for item in [completed, future]]
        days, day, code = proposed_repair(state, issues, restricted_day=1)
        self.assertEqual(day, 1)
        self.assertEqual(code, "weather_outdoor")
        self.assertEqual([item.id for item in days[0].stops], ["done", "museum"])

    def test_delay_skips_completed_dwell_and_restarts_from_user_time(self):
        visited = place("done", "博物馆", duration=180)
        future = place("next", "餐厅", category="food", duration=30, cost=0)
        day = Day(date=MONDAY, stops=[visited, future], locked=1, startAt=time(11))
        legs = [[{"minutes": 15, "toll": 0, "walkMinutes": 15}]]
        budget = budget_agent(self.request, [day], legs, {})
        issues, timing = verify(self.request, [day], legs, self.weather, budget, {})
        self.assertTrue(timing[0][0]["completed"])
        self.assertEqual(timing[0][1]["start"], 675)
        self.assertNotIn("time_overrun", {item["code"] for item in issues})

    def test_last_admission_has_a_cutoff_instead_of_full_day_closure(self):
        museum = place("visit", "展览馆", duration=20, hoursDate=MONDAY, hoursToday="09:00-17:00，闭馆前30分钟停止入场")
        self.assertEqual(opening_policy(museum, MONDAY), ([(540, 1020)], None, 30))
        day = Day(date=MONDAY, stops=[museum], startAt=time(16, 35))
        budget = budget_agent(self.request, [day], [[]], {})
        issues, _ = verify(self.request, [day], [[]], self.weather, budget, {})
        self.assertIn("opening_conflict", {item["code"] for item in issues})
        self.assertNotIn("closed", {item["code"] for item in issues})

    def test_transit_fare_is_scaled_by_passengers_but_driving_toll_is_not(self):
        day = Day(date=MONDAY, stops=[place("a", "景点", cost=0)])
        legs = [[{"toll": 4}, {"toll": None}]]
        transit = budget_agent(self.request.model_copy(update={"transport": "transit"}), [day], legs, {})
        driving = budget_agent(self.request.model_copy(update={"transport": "driving"}), [day], legs, {})
        self.assertEqual(transit["breakdown"]["toll"], 8)
        self.assertEqual(transit["daily"], [8])
        self.assertEqual(transit["unknownTolls"], 1)
        self.assertEqual(driving["breakdown"]["toll"], 4)

    def test_repair_pins_manual_choices_and_tries_unattempted_verified_candidates(self):
        kept = place("keep", "已选景点")
        closed = place("closed", "闭馆展览馆")
        unknown = place("unknown", "营业时间未知")
        closest = place("closest", "附近博物馆", hoursWeek="每日 09:00-17:00")
        alternate = place("alternate", "备选博物馆", hoursWeek="每日 09:00-17:00", gcj=(114.4, 30.5))
        day = Day(date=MONDAY, stops=[kept, closed], pinned=["keep"])
        state = WorkflowState(request=self.request, days=[day], candidates=[unknown, closest, alternate])
        issues = [{"code": "closed", "day": 1, "stopId": stop.id} for stop in day.stops]
        days, _, _ = proposed_repair(state, issues, attempted={(("keep", "closest"),)})
        self.assertEqual([stop.id for stop in days[0].stops], ["keep", "alternate"])

    def test_repair_cannot_hide_a_conflict_by_replacing_it_with_unknown_data(self):
        report = lambda code, severity: {"issues": [{"code": code, "day": 1, "stopId": "a",
                                                       "severity": severity, "amount": 0}]}
        original = report("closed", "blocking")
        self.assertFalse(better_repair(original, report("route_unknown", "unverified")))
        self.assertFalse(better_repair(original, report("sold_out", "blocking")))
        self.assertTrue(better_repair(original, {"issues": []}))

    def test_opening_policy_supports_single_digit_wrap_around_and_overnight_hours(self):
        wrap_around = place("w", "特色馆", hoursWeek="周五至周一 9:00-17:30")
        overnight = place("n", "夜市", category="food", hoursWeek="每日 18:00~02:00")
        self.assertEqual(opening_windows(wrap_around, MONDAY), [(540, 1050)])
        self.assertEqual(opening_windows(wrap_around, date(2026, 12, 11)), [(540, 1050)])  # Friday
        self.assertIsNone(opening_windows(wrap_around, date(2026, 12, 9)))  # Wednesday
        self.assertEqual(opening_windows(overnight, MONDAY), [(1080, 1440)])

    def test_classify_venue_recognizes_broader_indoor_and_outdoor_types(self):
        self.assertEqual(classify_venue("东湖海洋世界海洋馆", "风景名胜"), "indoor")
        self.assertEqual(classify_venue("东湖绿道", "风景名胜"), "outdoor")
        self.assertEqual(classify_venue("琴台大剧院", "科教文化"), "indoor")

    def test_budget_repair_prioritizes_live_quote_and_walking_repair_prioritizes_detour(self):
        near_cheap = place("a", "近处景点", gcj=(114.30, 30.50), duration=120)
        far_expensive = place("b", "远处高价景点", gcj=(114.42, 30.62), duration=45)
        anchor_end = place("c", "终点餐厅", category="food", gcj=(114.305, 30.505))
        day = Day(date=MONDAY, stops=[near_cheap, far_expensive, anchor_end])
        state = WorkflowState(request=self.request, days=[day])
        quotes = {(MONDAY, "b"): Quote(date=MONDAY, id="b", amount=320, available=True, source="ota")}

        budget_days, _, _ = proposed_repair(state, [{"code": "budget_overrun", "day": None}], quotes=quotes)
        self.assertEqual([stop.id for stop in budget_days[0].stops], ["a", "c"])

        walk_days, _, _ = proposed_repair(state, [{"code": "walking_limit", "day": 1}])
        self.assertEqual([stop.id for stop in walk_days[0].stops], ["a", "c"])

    def test_validate_model_schedule_reports_specific_errors(self):
        a1 = place("a1", "景点1")
        f1 = place("f1", "餐厅1", category="food")
        h1 = place("h1", "酒店1", category="hotel")
        by_id = {p.id: p for p in (a1, f1, h1)}
        req = TravelRequest(city="武汉市", startDate=MONDAY, days=2, travelers=1)
        bad = ModelSchedule(days=[
            DaySelection(theme="D1", attractions=["a1"], meals=["f1"], hotel=None),
            DaySelection(theme="D2", attractions=["a1"], meals=["f1"], hotel=None),
        ])
        selection, err = validate_model_schedule(bad, req, by_id)
        self.assertIsNone(selection)
        self.assertIn("重复", err)

    def test_sqlite_checkpointer_restores_thread_state_and_supports_time_travel_rollback(self):
        cp = SQLiteCheckpointer(":memory:")
        set_checkpointer(cp)
        try:
            p1 = place("p1", "湖北省博物馆", venue="indoor")
            p2 = place("p2", "黄鹤楼", venue="outdoor")
            req = TravelRequest(city="武汉市", startDate=MONDAY, days=1, travelers=2)
            snap1 = {
                "request": req.model_dump(mode="json"),
                "days": [Day(date=MONDAY, stops=[p1]).model_dump(mode="json")],
                "candidates": [p1.model_dump(mode="json"), p2.model_dump(mode="json")],
                "weather": {MONDAY.isoformat(): {"date": MONDAY.isoformat(), "label": "晴", "severe": False}},
                "guides": [],
                "trace": [{"role": "主管智能体", "detail": "生成骨架"}],
                "method": "Qwen",
                "phase": "draft",
                "result": None,
                "repairs": [],
            }
            snap2 = {
                **snap1,
                "days": [Day(date=MONDAY, stops=[p1, p2]).model_dump(mode="json")],
                "phase": "confirmed",
            }
            rec1 = cp.put("t-demo", node="schedule_draft", next_node="evaluate_plan", status="interrupted",
                          state=snap1, metadata={"label": "生成骨架"})
            cp.put("t-demo", node="finalize", next_node=END, status="completed",
                   state=snap2, metadata={"label": "确认行程"}, parent_id=rec1.checkpoint_id)

            # restore_state can hydrate request + candidates purely from threadId without client resending them
            restored, method = restore_state(Revision(threadId="t-demo"))
            self.assertEqual(method, "Qwen")
            self.assertEqual(len(restored.candidates), 2)
            self.assertEqual([s.id for s in restored.days[0].stops], ["p1", "p2"])

            # Time-travel rollback restores checkpoint #1 while appending an auditable rollback checkpoint #3
            rolled = rollback_travel_thread("t-demo", RollbackRequest(checkpointId=rec1.checkpoint_id))
            self.assertEqual(rolled["phase"], "draft")
            self.assertEqual([s["id"] for s in rolled["days"][0]["stops"]], ["p1"])
            self.assertEqual(len(rolled["checkpoints"]), 3)
        finally:
            set_checkpointer(None)
            cp.close()

    def test_infer_hotel_tier_matches_budget_and_preferences(self):
        low = TravelRequest(city="武汉市", startDate=MONDAY, days=2, travelers=1, budget=500)
        mid = TravelRequest(city="武汉市", startDate=MONDAY, days=2, travelers=1, budget=900)
        high = TravelRequest(city="武汉市", startDate=MONDAY, days=2, travelers=1, budget=2000)
        homestay = TravelRequest(city="武汉市", startDate=MONDAY, days=2, travelers=1, preferences="江边特色民宿")
        self.assertEqual(infer_hotel_tier(low)["tier"], "value")
        self.assertEqual(infer_hotel_tier(mid)["tier"], "comfort")
        self.assertEqual(infer_hotel_tier(high)["tier"], "luxury")
        self.assertEqual(infer_hotel_tier(homestay)["tier"], "homestay")

    def test_optimize_day_order_reduces_backtracking_across_attractions_and_meals(self):
        a1 = place("a1", "北边景点", gcj=(114.30, 30.60))
        a2 = place("a2", "南边景点", gcj=(114.30, 30.50))
        f1 = place("f1", "北边餐厅", category="food", gcj=(114.301, 30.598))
        h1 = place("h1", "南边酒店", category="hotel", gcj=(114.301, 30.501))
        # Bad order: a1 (north) -> a2 (south) -> f1 (north!) -> h1 (south)
        optimized = optimize_day_order([a1, a2, f1, h1])
        self.assertEqual([p.id for p in optimized], ["a1", "f1", "a2", "h1"])

    def test_optimize_day_order_avoids_zigzag_even_when_two_meals_cluster(self):
        # Reproduces the Wuchang Day 1 screenshot geometry:
        # 1 (south) -> 2 (mid) -> 3 (east) -> 4 (mid, right next to 2) -> 5 (northwest)
        s1 = place("s1", "首义碑林", gcj=(114.3040, 30.5310))
        s2 = place("s2", "餐饮A", category="food", gcj=(114.3080, 30.5390))
        s3 = place("s3", "长春观", gcj=(114.3180, 30.5415))
        s4 = place("s4", "餐饮B", category="food", gcj=(114.3075, 30.5391))
        s5 = place("s5", "蛇山景点", gcj=(114.3070, 30.5440))
        bad_order = [s1, s2, s3, s4, s5]
        optimized = optimize_day_order(bad_order)
        from server.travel import metres_between
        bad_dist = sum(metres_between(a.gcj, b.gcj) for a, b in zip(bad_order, bad_order[1:]))
        opt_dist = sum(metres_between(a.gcj, b.gcj) for a, b in zip(optimized, optimized[1:]))
        self.assertLess(opt_dist, bad_dist * 0.8)
        # s2 and s4 should be visited consecutively instead of detouring to s3 in between
        ids = [p.id for p in optimized]
        self.assertEqual(abs(ids.index("s2") - ids.index("s4")), 1)

    def test_optimize_day_order_handles_seven_stops(self):
        # Linear chain scrambled badly with 7 stops (previously skipped optimization at > 5)
        chain = [place(f"p{i}", f"站点{i}", gcj=(114.30, 30.50 + i * 0.01)) for i in range(7)]
        scrambled = [chain[0], chain[6], chain[2], chain[5], chain[1], chain[4], chain[3]]
        optimized = optimize_day_order(scrambled)
        ids = [p.id for p in optimized]
        self.assertIn(ids, ([f"p{i}" for i in range(7)], [f"p{i}" for i in reversed(range(7))]))

    def test_food_filter_excludes_canteens_and_milk_tea_unless_requested(self):
        canteen = place("c", "中南财经政法大学首义校区二食堂", category="food", typecode="050100")
        mixue = place("m", "蜜雪冰城(中南财经政法大学店)", category="food", typecode="050500")
        dining = place("d", "三五醇酒店(武昌店)", category="food", typecode="050100", estimatedCost=85, rating=4.5)
        self.assertFalse(_is_dining_suitable(canteen))
        self.assertFalse(_is_dining_suitable(mixue))
        self.assertTrue(_is_dining_suitable(dining))
        filtered = _filter_food_candidates([canteen, mixue, dining], self.request)
        self.assertEqual([p.id for p in filtered], ["d"])
        casual_req = self.request.model_copy(update={"preferences": "想喝奶茶和咖啡"})
        casual_filtered = _filter_food_candidates([canteen, mixue, dining], casual_req)
        self.assertEqual([p.id for p in casual_filtered], ["m", "d"])

    def test_parse_pois_and_budget_use_amap_estimated_cost(self):
        raw = {"pois": [{
            "id": "f1",
            "name": "户部巷老字号馆",
            "address": "自由路",
            "location": "114.30,30.54",
            "typecode": "050100",
            "type": "餐饮服务;中餐厅;湖北菜",
            "business": {"cost": "68.5", "rating": "4.6"},
        }]}
        parsed = _parse_pois(raw, "武汉市", "food")
        self.assertEqual(parsed[0].estimatedCost, 68.5)
        self.assertEqual(parsed[0].rating, 4.6)
        day = Day(date=MONDAY, stops=parsed)
        budget = budget_agent(self.request, [day], [[]], {})
        self.assertEqual(budget["total"], 137.0)

    def test_parse_pois_marks_free_landmarks_zero_and_keeps_paid_unknown(self):
        raw = {"pois": [
            {"id": "a1", "name": "首义碑林", "address": "", "location": "114.30,30.53",
             "typecode": "110000", "type": "风景名胜;风景名胜", "business": {}},
            {"id": "a2", "name": "总理孙中山先生纪念碑", "address": "", "location": "114.31,30.54",
             "typecode": "110204", "type": "风景名胜;纪念地", "business": {}},
            {"id": "a3", "name": "黄鹤楼", "address": "", "location": "114.30,30.54",
             "typecode": "110202", "type": "风景名胜;国家级景点", "business": {}},
            {"id": "a4", "name": "长春观", "address": "", "location": "114.32,30.54",
             "typecode": "110205", "type": "风景名胜;寺庙道观", "business": {}},
            {"id": "a5", "name": "未知主题乐园", "address": "", "location": "114.35,30.55",
             "typecode": "110202", "type": "风景名胜;游乐园", "business": {}},
        ]}
        parsed = {p.id: p for p in _parse_pois(raw, "武汉市", "attraction")}
        self.assertEqual(parsed["a1"].estimatedCost, 0.0)
        self.assertEqual(parsed["a2"].estimatedCost, 0.0)
        self.assertEqual(parsed["a3"].estimatedCost, 70.0)
        self.assertEqual(parsed["a4"].estimatedCost, 10.0)
        self.assertIsNone(parsed["a5"].estimatedCost)

    def test_budget_scales_hotel_by_room_count_and_uses_hotel_tier(self):
        hotel = place("h1", "江景酒店", category="hotel")
        day = Day(date=MONDAY, stops=[hotel])
        req_two = TravelRequest(city="武汉市", startDate=MONDAY, days=2, travelers=2, budget=2000)
        req_three = TravelRequest(city="武汉市", startDate=MONDAY, days=2, travelers=3, budget=3000)
        req_lux = TravelRequest(city="武汉市", startDate=MONDAY, days=2, travelers=2, budget=4000)
        b_two = budget_agent(req_two, [day], [[]], {})
        b_three = budget_agent(req_three, [day], [[]], {})
        b_lux = budget_agent(req_lux, [day], [[]], {})
        # per_person_day=500 -> comfort tier (280/room); 2 travelers = 1 room
        self.assertEqual(b_two["rooms"], 1)
        self.assertEqual(b_two["hotelTierCost"], 280)
        self.assertEqual(b_two["breakdown"]["hotel"], 280)
        # 3 travelers = 2 rooms * 280 = 560
        self.assertEqual(b_three["rooms"], 2)
        self.assertEqual(b_three["breakdown"]["hotel"], 560)
        # per_person_day=1000 -> luxury tier (480/room); 2 travelers = 1 room
        self.assertEqual(b_lux["hotelTierCost"], 480)
        self.assertEqual(b_lux["breakdown"]["hotel"], 480)

    def test_confirm_reorders_unpinned_draft_but_respects_pinned(self):
        s1 = place("s1", "首义碑林", gcj=(114.3077, 30.5261))
        s2 = place("s2", "食堂", category="food", gcj=(114.3080, 30.5390))
        s3 = place("s3", "长春观", gcj=(114.3208, 30.5402))
        s4 = place("s4", "蜜雪", category="food", gcj=(114.3075, 30.5391))
        unpinned = WorkflowState(request=self.request, days=[Day(date=MONDAY, stops=[s1, s2, s3, s4])])
        _optimize_unpinned_draft_days(unpinned)
        ids = [p.id for p in unpinned.days[0].stops]
        self.assertEqual(abs(ids.index("s2") - ids.index("s4")), 1)
        pinned = WorkflowState(request=self.request, days=[Day(date=MONDAY, stops=[s1, s2, s3, s4], pinned=["s2"])])
        _optimize_unpinned_draft_days(pinned)
        self.assertEqual([p.id for p in pinned.days[0].stops], ["s1", "s2", "s3", "s4"])

    def test_budget_profile_scales_across_600_1000_2000_and_5000(self):
        p600 = infer_budget_profile(TravelRequest(city="武汉市", startDate=MONDAY, days=2, travelers=1, budget=600))
        p1000 = infer_budget_profile(TravelRequest(city="武汉市", startDate=MONDAY, days=2, travelers=1, budget=1000))
        p2000 = infer_budget_profile(TravelRequest(city="武汉市", startDate=MONDAY, days=2, travelers=1, budget=2000))
        p5000 = infer_budget_profile(TravelRequest(city="武汉市", startDate=MONDAY, days=2, travelers=1, budget=5000))
        self.assertEqual([p600["tier"], p1000["tier"], p2000["tier"], p5000["tier"]],
                         ["value", "comfort", "upscale", "luxury"])
        self.assertLess(p600["mealTarget"], p1000["mealTarget"])
        self.assertLess(p1000["mealTarget"], p2000["mealTarget"])
        self.assertLess(p2000["mealTarget"], p5000["mealTarget"])
        self.assertLess(p1000["hotelTarget"], p5000["hotelTarget"])

    def test_verify_respects_rag_reservation_policy_without_false_inventory_unknown(self):
        free_spot = place("ymc", "阅马场", reservationPolicy="none", hoursWeek="每日 00:00-23:59", estimatedCost=0.0)
        adv_spot = place("gd", "古德寺", reservationPolicy="required_ahead", hoursWeek="每日 08:00-17:00", estimatedCost=13.0)
        day = Day(date=MONDAY, stops=[free_spot, adv_spot])
        req = TravelRequest(city="武汉市", startDate=MONDAY, days=1, travelers=1, budget=500)
        budget = budget_agent(req, [day], [[{"minutes": 10, "toll": 0, "walkMinutes": 10}]], {})
        issues, _ = verify(req, [day], [[{"minutes": 10, "toll": 0, "walkMinutes": 10}]], self.weather, budget, {})
        inv_unknown_ids = {i["stopId"] for i in issues if i["code"] == "inventory_unknown"}
        res_adv_ids = {i["stopId"] for i in issues if i["code"] == "reservation"}
        self.assertNotIn("ymc", inv_unknown_ids)
        self.assertNotIn("gd", inv_unknown_ids)
        self.assertIn("gd", res_adv_ids)


class TransitDepartureTests(unittest.IsolatedAsyncioTestCase):
    async def test_delay_supplies_new_time_only_to_first_remaining_leg(self):
        route_cache.clear()
        request = TravelRequest(city="武汉市", startDate=MONDAY, days=1, travelers=1, transport="transit")
        stops = [place(str(i), f"站点{i}", gcj=(114 + .01 * i, 30)) for i in range(3)]
        day = Day(date=MONDAY, stops=stops, locked=1, startAt=time(11))
        provider = AsyncMock(return_value={"route": {"transits": [{"cost": {"duration": 600, "transit_fee": "3"},
                                                                  "walking_distance": "300", "segments": []}]}})
        with patch("server.travel.amap", provider):
            await map_agent(None, [day], request)
        self.assertEqual([call.kwargs.get("time") for call in provider.await_args_list], ["11-00", None])
