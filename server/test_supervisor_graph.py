"""Unit tests for the Unified Single-Runtime Python Supervisor StateGraph (Option B)."""

from __future__ import annotations

import asyncio
import datetime as dt
import json
import unittest
from pathlib import Path

from server.critic import audit_commute_constraints, evaluate_chat_grounding
from server.rag import LocalHybridRAG
from server.state_graph import SQLiteCheckpointer
from server.supervisor_graph import UnifiedCitySupervisor, route_deterministic, stream_supervisor_sse
from server.telemetry import clear_traces, recent_traces


class SupervisorStateGraphTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.rag = LocalHybridRAG(db_path=":memory:")
        cls.rag.ensure_loaded_sync()

    @classmethod
    def tearDownClass(cls) -> None:
        cls.rag.close()

    def test_balanced_routing_across_all_four_specialists(self) -> None:
        r_commute = route_deterministic("从黄鹤楼开车去江汉路怎么走")
        self.assertIn("commute_agent", r_commute["subAgents"])

        r_map = route_deterministic("武昌核心片区有哪些免预约景点？请在地图上标出来")
        self.assertIn("map_agent", r_map["subAgents"])
        self.assertIn("highlight_places", r_map["toolNames"])

        r_intel = route_deterministic("湖北省博物馆周一闭馆吗？门票多少钱？")
        self.assertIn("city_intel_agent", r_intel["subAgents"])

        r_itin = route_deterministic("帮我规划一个武汉两日游历史文化行程")
        self.assertIn("itinerary_agent", r_itin["subAgents"])

    def test_commute_multi_constraint_audit_detects_closed_museum_and_bridge_restriction(self) -> None:
        mentioned = self.rag.extract_mentioned_places("从江汉路开车去湖北省博物馆")
        self.assertTrue(any("湖北省博物馆" in p["name"] for p in mentioned))
        # Monday 2026-12-21: odd day + Monday (Hubei Museum closed!)
        audit = audit_commute_constraints(
            "从江汉路开车去湖北省博物馆",
            mentioned,
            mode="driving",
            target_date=dt.date(2026, 12, 21),
        )
        self.assertTrue(audit["crossRiver"])
        self.assertGreaterEqual(audit["blockingCount"], 1)
        kinds = {w["kind"] for w in audit["warnings"]}
        self.assertIn("destination_closed", kinds)
        self.assertIn("traffic_restriction", kinds)
        self.assertIn("reservation_required", kinds)

    def test_spatial_zone_exploration_returns_real_places_and_corridors(self) -> None:
        explored = self.rag.explore_spatial_zone(
            zone="wuchang_core",
            category="attraction",
            reservation_free_only=True,
            limit=5,
        )
        self.assertGreaterEqual(explored["count"], 2)
        for p in explored["places"]:
            self.assertEqual(p["zone"], "wuchang_core")
            self.assertNotEqual(p["reservationPolicy"], "required_ahead")
            self.assertEqual(len(p["gcj"]), 2)
        self.assertTrue(len(explored["zoneOverview"]) >= 4)

    def test_unified_supervisor_graph_runs_map_highlight_and_records_traces_and_checkpoint(self) -> None:
        clear_traces()
        cp = SQLiteCheckpointer(":memory:")

        def fake_llm(**kwargs):
            return {
                "ok": True,
                "message": {
                    "content": "已为您筛选武昌核心片区的免预约景点，并在地图上标出位置。",
                    "tool_calls": [
                        {
                            "id": "call_1",
                            "type": "function",
                            "function": {
                                "name": "highlight_places",
                                "arguments": json.dumps(
                                    {
                                        "title": "武昌核心免预约景点",
                                        "places": [
                                            {"name": "黄鹤楼", "lng": 114.3025, "lat": 30.5447, "category": "attraction", "summary": "门票¥70，免预约"},
                                            {"name": "辛亥革命博物院", "lng": 114.3065, "lat": 30.5396, "category": "attraction", "summary": "免费免预约"},
                                        ],
                                    },
                                    ensure_ascii=False,
                                ),
                            },
                        }
                    ],
                },
                "usage": {"total_tokens": 120},
            }

        sup = UnifiedCitySupervisor(rag=self.rag, checkpointer=cp, llm_call_fn=fake_llm)
        result = asyncio.run(
            sup.run_turn(
                {
                    "threadId": "test-map-thread",
                    "messages": [{"role": "user", "content": "武昌片区有哪些免预约景点？在地图标出来"}],
                    "context": {"memory": {"profile": {"syncId": "u-test-1", "home": "光谷广场", "preferredMode": "transit"}}},
                }
            )
        )
        self.assertEqual(result["status"], 200)
        payload = result["payload"]
        self.assertEqual(payload["agent"]["runtime"], "python_supervisor_stategraph")
        self.assertEqual(payload["actions"][0]["type"], "highlight_places")
        self.assertEqual(len(payload["actions"][0]["args"]["places"]), 2)
        self.assertGreaterEqual(payload["grounding"]["groundingScore"], 90.0)
        self.assertIn("memory_and_rag_enrich", payload["graph"]["visitedNodes"])
        self.assertIn("response_critic_guardrail", payload["graph"]["visitedNodes"])

        # Verify unified SQLite memory was auto-synced from frontend profile
        recalled = asyncio.run(self.rag.recall_user_memories("回家 光谷", user_id="u-test-1"))
        self.assertTrue(any("光谷广场" in m["content"] for m in recalled))

        # Verify SQLite checkpoint was persisted
        history = cp.list_history("test-map-thread")
        self.assertGreaterEqual(len(history), 1)
        self.assertEqual(history[0].status, "completed")

        # Verify OpenTelemetry spans recorded under supervisor.*
        traces = recent_traces(limit=20, name_prefix="supervisor.")
        self.assertGreaterEqual(traces["count"], 4)
        cp.close()

    def test_empty_promise_reflexion_retry_forces_tool_call(self) -> None:
        cp = SQLiteCheckpointer(":memory:")
        calls = {"n": 0}

        def fake_llm(**kwargs):
            calls["n"] += 1
            if calls["n"] == 1:
                return {"ok": True, "message": {"content": "好的，我正在为你查询武汉今天的天气和路况。"}}
            self.assertEqual(kwargs.get("tool_choice"), "required")
            return {
                "ok": True,
                "message": {
                    "content": "",
                    "tool_calls": [
                        {"id": "c_w", "type": "function", "function": {"name": "query_weather", "arguments": "{}"}}
                    ],
                },
            }

        sup = UnifiedCitySupervisor(rag=self.rag, checkpointer=cp, llm_call_fn=fake_llm)
        result = asyncio.run(
            sup.run_turn({"messages": [{"role": "user", "content": "武汉今天天气怎么样？"}]})
        )
        self.assertEqual(result["status"], 200)
        self.assertTrue(result["payload"]["agent"]["retried"])
        self.assertEqual(result["payload"]["actions"][0]["type"], "query_weather")
        cp.close()

    def test_sse_stream_emits_route_graph_node_delta_and_done(self) -> None:
        cp = SQLiteCheckpointer(":memory:")

        def fake_llm(**kwargs):
            return {"ok": True, "message": {"content": "黄鹤楼门票70元，常规无需提前预约。"}}

        sup = UnifiedCitySupervisor(rag=self.rag, checkpointer=cp, llm_call_fn=fake_llm)

        async def collect():
            events = []
            async for chunk in stream_supervisor_sse(
                {"messages": [{"role": "user", "content": "黄鹤楼门票多少钱？需要预约吗？"}]},
                supervisor=sup,
            ):
                events.append(chunk)
            return "".join(events)

        raw_sse = asyncio.run(collect())
        self.assertIn("event: route", raw_sse)
        self.assertIn("event: graph_node", raw_sse)
        self.assertIn("event: delta", raw_sse)
        self.assertIn("event: done", raw_sse)
        cp.close()


if __name__ == "__main__":
    unittest.main()
