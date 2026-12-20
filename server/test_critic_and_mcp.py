import json
import unittest
from datetime import date, time

from fastapi.testclient import TestClient

from server.critic import check_grounding, evaluate_itinerary_rubric, metacognitive_review
from server.mcp_server import app as mcp_app
from server.rag import DEFAULT_KNOWLEDGE_FILE, LocalHybridRAG, set_rag_engine
from server.telemetry import clear_traces, recent_traces, trace_span
from server.travel import Day, Place, TravelRequest, infer_budget_profile, opening_windows


class CriticTelemetryAndMCPTests(unittest.TestCase):
    def setUp(self):
        self.rag = LocalHybridRAG(db_path=":memory:", knowledge_files=[DEFAULT_KNOWLEDGE_FILE])
        self.rag.ensure_loaded_sync()
        set_rag_engine(self.rag)
        clear_traces()

    def tearDown(self):
        set_rag_engine(None)
        self.rag.close()

    def test_rubric_critic_and_grounding_detect_suburb_mixing_and_low_grounding(self):
        req = TravelRequest(city="武汉市", startDate=date(2026, 12, 20), days=1, travelers=1, budget=1000)
        bp = infer_budget_profile(req)
        suburb = Place(id="ml", name="木兰湖", address="", category="attraction", gcj=(114.38, 31.11),
                       zone="suburb_huangpi", zoneLabel="黄陂远郊", isSuburb=True)
        urban = Place(id="hhl", name="黄鹤楼", address="", category="attraction", gcj=(114.30, 30.54),
                      zone="wuchang_core", zoneLabel="武昌古城", isSuburb=False, estimatedCost=70.0,
                      sourceTier="official", hoursWeek="每日 08:30-18:00")
        day = Day(date=date(2026, 12, 20), stops=[suburb, urban])
        rubric = evaluate_itinerary_rubric([day], req, {}, bp, opening_windows_fn=opening_windows)
        self.assertFalse(rubric["passed"])
        self.assertLess(rubric["dimensions"]["zone_coherence"], 7.0)
        self.assertTrue(any(c["dimension"] == "zone_coherence" for c in rubric["critiques"]))

        ground = check_grounding([day])
        self.assertEqual(ground["groundedStops"], 1)
        self.assertEqual(ground["groundingScore"], 50.0)

    def test_metacognitive_monitor_recommends_transit_when_walking_prunes_stops(self):
        req = TravelRequest(city="武汉市", startDate=date(2026, 12, 20), days=1, travelers=1, transport="walking")
        meta = metacognitive_review(
            req,
            [{"code": "walking_limit", "severity": "blocking"}],
            [{"day": 1, "reason": "walking_limit", "removed": ["湖锦酒楼"], "added": []}],
            {"overall": 8.0},
            {"groundingScore": 90.0},
            "resolved_after_repair",
        )
        self.assertEqual(meta["terminationGate"], "resolved_after_repair")
        self.assertTrue(any(a["kind"] == "switch_transport" and a["to"] == "transit" for a in meta["strategyAdvice"]))

    def test_telemetry_records_and_returns_structured_spans(self):
        with trace_span("travel.test_node", {"city": "武汉市"}) as attrs:
            attrs["hits"] = 5
        out = recent_traces(limit=10, name_prefix="travel.")
        self.assertEqual(out["count"], 1)
        self.assertEqual(out["spans"][0]["name"], "travel.test_node")
        self.assertEqual(out["spans"][0]["attributes"]["hits"], 5)

    def test_mcp_streamable_http_tools_resources_prompts_and_memory(self):
        with TestClient(mcp_app) as client:
            # 1. Initialize MCP session
            init = client.post("/mcp", json={
                "jsonrpc": "2.0", "id": 1, "method": "initialize",
                "params": {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "test", "version": "1.0"}},
            })
            self.assertEqual(init.status_code, 200)
            sid = init.headers.get("Mcp-Session-Id")
            self.assertTrue(sid)
            headers = {"Mcp-Session-Id": sid}

            # 2. tools/list + resources/list + prompts/list
            tools = client.post("/mcp", headers=headers, json={"jsonrpc": "2.0", "id": 2, "method": "tools/list"}).json()
            tool_names = {t["name"] for t in tools["result"]["tools"]}
            self.assertTrue({"wuhan_rag_search", "wuhan_nearby_places", "agent_memory_save", "agent_memory_get", "wuhan_traffic_restriction"} <= tool_names)

            resources = client.post("/mcp", headers=headers, json={"jsonrpc": "2.0", "id": 3, "method": "resources/list"}).json()
            uris = {r["uri"] for r in resources["result"]["resources"]}
            self.assertIn("wuhan://rag/status", uris)
            self.assertIn("wuhan://zones/wuchang_core/places", uris)

            prompts = client.post("/mcp", headers=headers, json={"jsonrpc": "2.0", "id": 4, "method": "prompts/get",
                                                                 "params": {"name": "wuhan_itinerary_brief", "arguments": {"days": 2, "budget": 1500}}}).json()
            self.assertIn("武昌古城", prompts["result"]["messages"][0]["content"]["text"])

            # 3. Call tools: restriction + MCP Memory Server save/get + resource read
            rest = client.post("/mcp", headers=headers, json={
                "jsonrpc": "2.0", "id": 5, "method": "tools/call",
                "params": {"name": "wuhan_traffic_restriction", "arguments": {"date": "2026-12-21"}},
            }).json()
            self.assertIn("单号", rest["result"]["structuredContent"]["allowed"])

            client.post("/mcp", headers=headers, json={
                "jsonrpc": "2.0", "id": 6, "method": "tools/call",
                "params": {"name": "agent_memory_save", "arguments": {"userId": "u1", "kind": "avoid", "content": "不要安排早于9点出发"}},
            })
            recalled = client.post("/mcp", headers=headers, json={
                "jsonrpc": "2.0", "id": 7, "method": "tools/call",
                "params": {"name": "agent_memory_get", "arguments": {"userId": "u1", "query": "早起"}},
            }).json()
            self.assertTrue(any("早于9点" in m["content"] for m in recalled["result"]["structuredContent"]["memories"]))

            res_read = client.post("/mcp", headers=headers, json={
                "jsonrpc": "2.0", "id": 8, "method": "resources/read",
                "params": {"uri": "wuhan://zones/wuchang_core/places"},
            }).json()
            zone_payload = json.loads(res_read["result"]["contents"][0]["text"])
            self.assertGreater(zone_payload["count"], 0)


if __name__ == "__main__":
    unittest.main()
