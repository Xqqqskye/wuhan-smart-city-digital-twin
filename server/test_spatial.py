"""Unit tests for deeper spatial reasoning (route corridor buffer, isochrone) and live city pulse."""

from __future__ import annotations

import asyncio
import json
import unittest

from server.rag import LocalHybridRAG
from server.spatial import (
    _build_convex_hull,
    isochrone_reachable_search,
    point_to_polyline_metrics,
    route_corridor_search,
)
from server.state_graph import SQLiteCheckpointer
from server.supervisor_graph import UnifiedCitySupervisor


class SpatialAndLivePulseTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.rag = LocalHybridRAG(db_path=":memory:")
        cls.rag.ensure_loaded_sync()

    @classmethod
    def tearDownClass(cls) -> None:
        cls.rag.close()

    def test_point_to_polyline_metrics_distance_and_progress(self) -> None:
        line = [(114.3000, 30.5400), (114.3200, 30.5400)]
        # Midpoint directly on line -> ~0m, progress=0.5
        d0, p0 = point_to_polyline_metrics((114.3100, 30.5400), line)
        self.assertLessEqual(d0, 5)
        self.assertAlmostEqual(p0, 0.5, delta=0.02)

        # Offset ~111m north of midpoint
        d1, p1 = point_to_polyline_metrics((114.3100, 30.5410), line)
        self.assertTrue(95 <= d1 <= 125, f"expected ~111m, got {d1}")
        self.assertAlmostEqual(p1, 0.5, delta=0.02)

    def test_convex_hull_closes_ring(self) -> None:
        pts = [(0.0, 0.0), (1.0, 0.0), (1.0, 1.0), (0.0, 1.0), (0.5, 0.5)]
        ring = _build_convex_hull(pts)
        self.assertEqual(len(ring), 5)
        self.assertEqual(ring[0], ring[-1])

    def test_route_corridor_search_finds_places_within_buffer_offline(self) -> None:
        res = asyncio.run(
            route_corridor_search(
                "黄鹤楼",
                "武汉大学",
                mode="driving",
                category="food",
                buffer_m=900,
                limit=6,
                rag=self.rag,
                client=None,
            )
        )
        self.assertTrue(res["ok"])
        self.assertGreaterEqual(res["count"], 2)
        self.assertGreaterEqual(len(res["corridorCoords"]), 2)
        for p in res["places"]:
            self.assertLessEqual(p["distanceToRouteM"], 900)
            self.assertTrue(0.0 <= p["alongProgress"] <= 1.0)

    def test_isochrone_reachable_search_respects_time_limit_and_outputs_polygon(self) -> None:
        res = asyncio.run(
            isochrone_reachable_search(
                "黄鹤楼",
                max_minutes=25,
                mode="transit",
                category="attraction",
                reservation_free_only=True,
                limit=6,
                use_live_routing=False,
                rag=self.rag,
                client=None,
            )
        )
        self.assertTrue(res["ok"])
        self.assertGreaterEqual(res["count"], 2)
        for p in res["places"]:
            self.assertLessEqual(p["travelMinutes"], 25)
            self.assertNotEqual(p["reservationPolicy"], "required_ahead")
        self.assertGreaterEqual(len(res["isochronePolygon"]), 4)
        self.assertEqual(res["isochronePolygon"][0], res["isochronePolygon"][-1])

    def test_supervisor_auto_attaches_corridor_polyline_to_highlight_places(self) -> None:
        cp = SQLiteCheckpointer(":memory:")

        def fake_llm(**kwargs):
            return {
                "ok": True,
                "message": {
                    "content": "已找到黄鹤楼到武汉大学沿线 900 米内的口碑餐厅，并在地图标出。",
                    "tool_calls": [
                        {
                            "id": "call_cor",
                            "type": "function",
                            "function": {
                                "name": "highlight_places",
                                "arguments": json.dumps(
                                    {
                                        "title": "黄鹤楼→武大沿线餐厅",
                                        "places": [{"name": "肥肥虾庄", "lng": 114.3065, "lat": 30.5435, "category": "food"}],
                                    },
                                    ensure_ascii=False,
                                ),
                            },
                        }
                    ],
                },
            }

        sup = UnifiedCitySupervisor(rag=self.rag, checkpointer=cp, llm_call_fn=fake_llm)
        result = asyncio.run(
            sup.run_turn({
                "threadId": "test-corridor-thread",
                "messages": [{"role": "user", "content": "从黄鹤楼去武汉大学沿线900米内有哪些餐厅？在地图标出来"}],
            })
        )
        self.assertEqual(result["status"], 200)
        payload = result["payload"]
        self.assertIsNotNone(payload["routeCorridor"])
        action = payload["actions"][0]
        self.assertEqual(action["type"], "highlight_places")
        self.assertIn("corridorCoords", action["args"])
        self.assertGreaterEqual(len(action["args"]["corridorCoords"]), 2)
        cp.close()


if __name__ == "__main__":
    unittest.main()
