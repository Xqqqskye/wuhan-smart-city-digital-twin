"""Unit and HTTP API tests for the B-End Spatial Site-Selection & Investment ROI Agent."""

from __future__ import annotations

import asyncio
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient

from server.siting import (
    WUHAN_SITING_HUBS,
    apply_hitl_decision,
    compute_financial_model,
    evaluate_site_selection,
    get_siting_catalog,
    rollback_siting_checkpoint,
    set_siting_checkpointer,
)
from server.state_graph import SQLiteCheckpointer
from server.supervisor_graph import route_deterministic
from server.travel import app


class TestSitingFinancialModel(unittest.TestCase):
    def test_ev_charging_deterministic_tiers_and_override(self):
        hub = WUHAN_SITING_HUBS["光谷软件园"]
        base = compute_financial_model(
            scenario="ev_charging",
            hub=hub,
            demand_index=0.75,
            competition_pressure=0.35,
            gun_count=12,
            power_kw=120,
        )
        self.assertEqual(base["scenario"], "ev_charging")
        # 12 * 2.8 + 26.0 + 12 * 1.2 = 33.6 + 26.0 + 14.4 = 74.0 Wan
        self.assertAlmostEqual(base["totalCapexWan"], 74.0, places=2)
        self.assertEqual(base["assumptions"]["rentSource"], "reference_benchmark")

        tiers = base["tiers"]
        self.assertIsNotNone(tiers["optimistic"]["paybackMonths"])
        self.assertIsNotNone(tiers["neutral"]["paybackMonths"])
        self.assertIsNotNone(tiers["conservative"]["paybackMonths"])
        self.assertLess(tiers["optimistic"]["paybackMonths"], tiers["neutral"]["paybackMonths"])
        self.assertLess(tiers["neutral"]["paybackMonths"], tiers["conservative"]["paybackMonths"])

        # Field-survey override reduces grid upgrade cost & rent -> shorter payback
        overridden = compute_financial_model(
            scenario="ev_charging",
            hub=hub,
            demand_index=0.75,
            competition_pressure=0.35,
            gun_count=12,
            power_kw=120,
            overrides={"gridUpgradeCostWan": 12.0, "monthlyRentPerUnit": 280.0},
        )
        self.assertEqual(overridden["assumptions"]["rentSource"], "field_survey_override")
        self.assertEqual(overridden["assumptions"]["gridSource"], "field_survey_override")
        self.assertLess(overridden["totalCapexWan"], base["totalCapexWan"])
        self.assertLess(
            overridden["tiers"]["neutral"]["paybackMonths"],
            base["tiers"]["neutral"]["paybackMonths"],
        )

    def test_coffee_retail_deterministic_tiers(self):
        hub = WUHAN_SITING_HUBS["王家湾"]
        model = compute_financial_model(
            scenario="coffee_retail",
            hub=hub,
            demand_index=0.72,
            competition_pressure=0.30,
            store_area_sqm=45,
        )
        self.assertEqual(model["scenario"], "coffee_retail")
        # 45 * 0.48 + 16.5 + 12.0 = 50.1 Wan
        self.assertAlmostEqual(model["totalCapexWan"], 50.1, places=2)
        self.assertLess(
            model["tiers"]["optimistic"]["paybackMonths"],
            model["tiers"]["neutral"]["paybackMonths"],
        )


class TestSitingEngineAndHitl(unittest.TestCase):
    def setUp(self):
        self.cp = SQLiteCheckpointer(":memory:")

    def _run_offline_eval(self, payload: dict) -> dict:
        with patch("server.siting._amap_key", return_value=""):
            return asyncio.run(evaluate_site_selection(payload, checkpointer=self.cp))

    def test_feasible_evaluation_and_hitl_recalculate_approve_rollback(self):
        res = self._run_offline_eval({
            "scenario": "ev_charging",
            "candidates": ["光谷软件园", "徐东商圈", "沌口经开永旺"],
            "maxBudgetWan": 150,
            "maxPaybackMonths": 48,
            "exclusionRadiusM": 800,
            "maxCompetitorsInRadius": 8,
        })
        self.assertTrue(res["ok"])
        self.assertEqual(len(res["candidates"]), 3)
        self.assertIn(res["verdict"]["decisionMode"], ("approved_candidate", "needs_tradeoff"))
        self.assertEqual(res["hitl"]["status"], "pending_review")
        self.assertGreaterEqual(len(res["policies"]), 2)

        thread_id = res["threadId"]
        first_cp_id = res["checkpointId"]
        top_cand = res["candidates"][0]

        # HITL step 1: field-survey override recalculates deterministically with diff
        recalc = apply_hitl_decision(
            {
                "threadId": thread_id,
                "action": "recalculate",
                "candidateId": top_cand["id"],
                "reviewerNote": "物业确认余量充足，增容降至14万、车位月租300元",
                "overrides": {"gridUpgradeCostWan": 14.0, "monthlyRentPerUnit": 300.0},
            },
            checkpointer=self.cp,
        )
        self.assertEqual(recalc["hitl"]["status"], "survey_updated")
        diff = recalc["hitl"]["lastDiff"]
        self.assertEqual(diff["candidateName"], top_cand["name"])
        self.assertLess(diff["newCapexWan"], diff["prevCapexWan"])
        self.assertLess(diff["newPaybackMonths"], diff["prevPaybackMonths"])

        # HITL step 2: approve
        approved = apply_hitl_decision(
            {
                "threadId": thread_id,
                "action": "approve",
                "candidateId": top_cand["id"],
                "reviewerNote": "通过投委会立项",
            },
            checkpointer=self.cp,
        )
        self.assertEqual(approved["hitl"]["status"], "approved")
        self.assertEqual(approved["hitl"]["approvedCandidateId"], top_cand["id"])
        self.assertGreaterEqual(len(approved["checkpoints"]), 3)

        # HITL step 3: rollback to initial checkpoint
        rolled = rollback_siting_checkpoint(thread_id, first_cp_id, checkpointer=self.cp)
        self.assertEqual(rolled["hitl"]["status"], "pending_review")
        self.assertIsNone(rolled["hitl"]["approvedCandidateId"])
        self.assertEqual(rolled["hitl"]["auditTrail"][-1]["action"], "rollback")

    def test_unsat_tri_state_gate_refuses_fabrication_and_offers_relaxations(self):
        # Impossible constraints: 30 Wan budget, 5 months payback, 0 competitors allowed
        res = self._run_offline_eval({
            "scenario": "ev_charging",
            "candidates": ["光谷软件园", "汉口江汉路"],
            "maxBudgetWan": 30,
            "maxPaybackMonths": 5,
            "exclusionRadiusM": 1000,
            "maxCompetitorsInRadius": 0,
        })
        verdict = res["verdict"]
        self.assertEqual(verdict["decisionMode"], "unsat")
        self.assertIsNone(verdict["recommendedId"])
        self.assertEqual(len(verdict["conflictSummary"]), 2)
        self.assertGreaterEqual(len(verdict["relaxationOptions"]), 3)
        # Verify maxCompetitorsInRadius=0 was NOT silently replaced by default 6
        all_violation_keys = {v["constraint"] for c in res["candidates"] for v in c["violations"]}
        self.assertIn("max_budget", all_violation_keys)
        self.assertIn("max_payback", all_violation_keys)
        self.assertIn("max_competitors", all_violation_keys)


class TestSitingSupervisorRoutingAndApi(unittest.TestCase):
    def test_supervisor_routes_siting_queries_without_regressing_existing_routes(self):
        r1 = route_deterministic("光谷软件园、徐东和沌口哪里适合建12枪新能源超充站？帮我做选址评估和回本测算")
        self.assertEqual(r1["id"], "siting_agent")
        self.assertIn("evaluate_site_selection", r1["toolNames"])

        r2 = route_deterministic("想在楚河汉街和王家湾开一家45平连锁咖啡店，对比一下竞品密度和坪租回本周期")
        self.assertEqual(r2["id"], "siting_agent")

        # Existing commute route must stay on commute_agent
        r3 = route_deterministic("从黄鹤楼去武汉站，坐公交地铁，尽量少走路")
        self.assertEqual(r3["id"], "commute_agent")

    def test_fastapi_siting_endpoints_end_to_end(self):
        mem_cp = SQLiteCheckpointer(":memory:")
        set_siting_checkpointer(mem_cp)
        try:
            client = TestClient(app)
            cat = client.get("/api/siting/catalog")
            self.assertEqual(cat.status_code, 200)
            cat_data = cat.json()
            self.assertEqual(len(cat_data["scenarios"]), 2)
            self.assertEqual(len(cat_data["hubs"]), len(WUHAN_SITING_HUBS))
            self.assertEqual(cat_data, get_siting_catalog())

            with patch("server.siting._amap_key", return_value=""):
                ev = client.post(
                    "/api/siting/evaluate",
                    json={
                        "scenario": "coffee_retail",
                        "candidates": ["光谷软件园", "王家湾"],
                        "maxBudgetWan": 60,
                        "maxPaybackMonths": 24,
                    },
                )
            self.assertEqual(ev.status_code, 200)
            ev_data = ev.json()
            thread_id = ev_data["threadId"]
            cp_id = ev_data["checkpointId"]
            cand_id = ev_data["candidates"][0]["id"]

            hitl = client.post(
                "/api/siting/hitl",
                json={
                    "threadId": thread_id,
                    "action": "recalculate",
                    "candidateId": cand_id,
                    "overrides": {"monthlyRentPerUnit": 140.0, "dailyCups": 340},
                },
            )
            self.assertEqual(hitl.status_code, 200)
            self.assertEqual(hitl.json()["hitl"]["status"], "survey_updated")

            detail = client.get(f"/api/siting/threads/{thread_id}")
            self.assertEqual(detail.status_code, 200)
            self.assertEqual(detail.json()["threadId"], thread_id)

            rb = client.post(
                "/api/siting/rollback",
                json={"threadId": thread_id, "checkpointId": cp_id},
            )
            self.assertEqual(rb.status_code, 200)
            self.assertEqual(rb.json()["hitl"]["status"], "pending_review")

            threads = client.get("/api/siting/threads")
            self.assertEqual(threads.status_code, 200)
            self.assertTrue(any(t["threadId"] == thread_id for t in threads.json()["threads"]))
        finally:
            set_siting_checkpointer(None)


if __name__ == "__main__":
    unittest.main()
