import unittest
from datetime import date, time
from unittest.mock import AsyncMock, patch

from server.travel import (Day, DaySelection, ModelSchedule, Place, Quote, TravelRequest, WorkflowState,
                           better_repair, budget_agent, classify_venue, map_agent, opening_policy, opening_windows,
                           proposed_repair, route_cache, validate_model_schedule, verify)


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
