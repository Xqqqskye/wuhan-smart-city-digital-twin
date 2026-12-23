"""Unit & HTTP API tests for the 6 Production Agent Engineering Pillars."""

from __future__ import annotations

import asyncio
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient

from server.context_engineering import (
    ArtifactStore,
    build_kv_cache_friendly_messages,
    compact_history_with_pins,
    measure_kv_cache_prefix_match,
    offload_tool_results,
    set_artifact_store,
)
from server.eval.self_evolution import verify_evolved_regressions
from server.sandbox import run_python_calc_sandbox
from server.siting import apply_hitl_decision, evaluate_site_selection, set_siting_checkpointer
from server.state_graph import END, SQLiteCheckpointer, StateGraph
from server.supervisor_graph import SUB_AGENTS, TOOL_GOVERNANCE, TOOL_SCHEMAS
from server.telemetry import get_trace_tree, set_trace_db_path, trace_span
from server.travel import app


class TestContextEngineering(unittest.TestCase):
    def test_tool_output_offloading_and_lossless_section_read(self):
        store = ArtifactStore(":memory:")
        big_payload = {
            "type": "evaluate_site_selection",
            "summary": "3个候选完成勘察",
            "verdict": {"decisionMode": "needs_tradeoff", "recommendedName": "沌口经开永旺"},
            "rawPois": [{"name": f"充电站_{i}", "dist": i * 30, "addr": "武汉经开区东风大道"} for i in range(45)],
        }
        compact, stats = offload_tool_results([big_payload], thread_id="t-offload", store=store, threshold_chars=400)
        self.assertEqual(stats["offloadedCount"], 1)
        self.assertGreater(stats["savedPct"], 70.0)
        self.assertTrue(compact[0]["offloaded"])
        art_id = compact[0]["artifactId"]

        sec = store.read_section(art_id, section="verdict")
        self.assertTrue(sec["ok"])
        self.assertIn("沌口经开永旺", sec["content"])

        q = store.read_section(art_id, section="rawPois", query="充电站_12")
        self.assertTrue(q["ok"])
        self.assertIn("充电站_12", q["content"])
        store.close()

    def test_pinned_compaction_preserves_evicted_numeric_constraints(self):
        msgs = [
            {"role": "user", "content": "光谷软件园建12枪超充站，预算150万，回本26个月，月租300元。"},
            {"role": "assistant", "content": "已记录。"},
        ]
        for i in range(6):
            msgs.append({"role": "user", "content": f"第{i}轮闲聊：武汉今天天气如何？"})
            msgs.append({"role": "assistant", "content": "武汉多云。"})

        compacted, meta = compact_history_with_pins(msgs, max_recent_messages=6)
        self.assertTrue(meta["triggered"])
        joined = " ".join(m["content"] for m in compacted)
        for pin in ("150万", "26个月", "12枪", "300元", "光谷软件园"):
            self.assertIn(pin, joined)

    def test_kv_cache_static_prefix_reuse_beats_dynamic_system_prompt(self):
        static_sys = SUB_AGENTS["siting_agent"]["prompt"]
        hist1 = [{"role": "user", "content": "先分析光谷软件园"}]
        s1, c1, _ = build_kv_cache_friendly_messages(
            static_system_prompt=static_sys,
            history_messages=hist1,
            volatile_context={"pulse": 1.2},
            bj_time_str="2026-12-24 00:01:00",
        )
        hist2 = [*hist1, {"role": "assistant", "content": "光谷软件园中性回本24月。"}, {"role": "user", "content": "再看徐东"}]
        s2, c2, _ = build_kv_cache_friendly_messages(
            static_system_prompt=static_sys,
            history_messages=hist2,
            volatile_context={"pulse": 1.5},
            bj_time_str="2026-12-24 00:02:15",
        )
        # System prefix stays 100% byte-identical even though timestamp & pulse changed!
        self.assertEqual(s1, s2)
        reuse = measure_kv_cache_prefix_match([*s1, *c1], [*s2, *c2])
        self.assertGreater(reuse["sharedPrefixTokens"], 100)
        self.assertGreater(reuse["prefixReuseRatio"], 0.35)


class TestDurableLoopAndSideEffects(unittest.TestCase):
    def test_state_graph_loop_and_token_budget_circuit_breakers(self):
        cp = SQLiteCheckpointer(":memory:")

        # 1. Loop breaker
        g1 = StateGraph(checkpointer=cp)

        async def _spin(state):
            return {"count": state.get("count", 0) + 1, "_loop_signature": "dup"}

        g1.add_node("spin", _spin).set_entry_point("spin").add_edge("spin", "spin").compile()
        res1 = asyncio.run(g1.ainvoke({}, thread_id="loop-1", max_steps=15, max_repeat_node=3))
        self.assertEqual(res1.status, "halted_loop_detected")
        self.assertLessEqual(len(res1.visited_nodes), 4)

        # 2. Token budget breaker
        g2 = StateGraph(checkpointer=cp)

        async def _burn(state):
            n = state.get("n", 0) + 1
            return {"n": n, "_tokens_used": n * 1200, "_loop_signature": f"s{n}"}

        g2.add_node("burn", _burn).set_entry_point("burn").add_edge("burn", "burn").compile()
        res2 = asyncio.run(g2.ainvoke({}, thread_id="tok-1", max_steps=10, max_token_budget=2000))
        self.assertEqual(res2.status, "halted_token_budget")
        self.assertEqual(len(res2.visited_nodes), 2)

        # 3. Max steps breaker
        g3 = StateGraph(checkpointer=cp)

        async def _step(state):
            n = state.get("n", 0) + 1
            return {"n": n, "_loop_signature": f"k{n}"}

        g3.add_node("step", _step).set_entry_point("step").add_edge("step", "step").compile()
        res3 = asyncio.run(g3.ainvoke({}, thread_id="max-1", max_steps=3, max_repeat_node=10))
        self.assertEqual(res3.status, "halted_max_steps")
        self.assertEqual(len(res3.visited_nodes), 3)

    def test_hitl_dry_run_and_idempotency_key_deduplication(self):
        cp = SQLiteCheckpointer(":memory:")
        art = ArtifactStore(":memory:")
        with patch("server.siting._amap_key", return_value=""):
            ev = asyncio.run(
                evaluate_site_selection(
                    {"scenario": "ev_charging", "candidates": ["光谷软件园", "徐东商圈", "沌口经开永旺"]},
                    checkpointer=cp,
                    artifact_store=art,
                )
            )
        # Verify bounded parallel subagent isolation metrics!
        orch = ev["orchestration"]
        self.assertEqual(orch["pattern"], "orchestrator_isolated_subagents")
        self.assertEqual(orch["subagentCount"], 3)
        self.assertGreater(orch["contextIsolationSavingsPct"], 65.0)
        for cand in ev["candidates"]:
            self.assertTrue(cand["artifactId"].startswith("art_"))

        tid = ev["threadId"]
        cand_id = ev["candidates"][0]["id"]
        initial_cp_cnt = len(cp.list_history(tid))

        # Dry-run preview must NOT write a checkpoint
        dry = apply_hitl_decision(
            {
                "threadId": tid,
                "action": "recalculate",
                "candidateId": cand_id,
                "overrides": {"monthlyRentPerUnit": 260, "gridUpgradeCostWan": 12},
                "dryRun": True,
            },
            checkpointer=cp,
        )
        self.assertTrue(dry["dryRun"])
        self.assertEqual(len(cp.list_history(tid)), initial_cp_cnt)
        self.assertIn("lastDiff", dry["hitl"])

        # Idempotent approve: second identical key must replay without adding a checkpoint
        a1 = apply_hitl_decision(
            {"threadId": tid, "action": "approve", "candidateId": cand_id, "idempotencyKey": "idem-xyz"},
            checkpointer=cp,
        )
        self.assertFalse(a1["idempotentReplay"])
        cnt_after_a1 = len(cp.list_history(tid))

        a2 = apply_hitl_decision(
            {"threadId": tid, "action": "approve", "candidateId": cand_id, "idempotencyKey": "idem-xyz"},
            checkpointer=cp,
        )
        self.assertTrue(a2["idempotentReplay"])
        self.assertEqual(len(cp.list_history(tid)), cnt_after_a1)
        art.close()


class TestSandboxAndGovernanceAndTraceTree(unittest.TestCase):
    def test_python_sandbox_math_and_security_blocks(self):
        res = run_python_calc_sandbox(
            "cfs = [-740000, 320000, 330000, 340000, 345000, 350000]\n"
            "result = {'npv': npv(0.08, cfs), 'irr_pct': round(irr(cfs) * 100, 2)}"
        )
        self.assertTrue(res["ok"])
        self.assertAlmostEqual(res["result"]["npv"], 600910.49, delta=0.1)
        self.assertAlmostEqual(res["result"]["irr_pct"], 34.87, delta=0.1)

        for bad in ("import os", "eval('1+1')", "().__class__.__bases__", "while True: pass", "open('/etc/passwd')"):
            out = run_python_calc_sandbox(bad)
            self.assertFalse(out["ok"], f"Expected sandbox to block: {bad}")

    def test_tool_governance_covers_every_registered_tool(self):
        for tname in TOOL_SCHEMAS:
            self.assertIn(tname, TOOL_GOVERNANCE)
            self.assertIn(TOOL_GOVERNANCE[tname]["sideEffect"], ("read_only", "write_reversible", "write_irreversible"))

    def test_trace_tree_and_http_engineering_endpoints(self):
        set_trace_db_path(":memory:")
        art = ArtifactStore(":memory:")
        set_artifact_store(art)
        set_siting_checkpointer(SQLiteCheckpointer(":memory:"))
        try:
            tid = "trace-tree-test-001"
            with trace_span("supervisor.route", {"route_id": "siting_agent"}, trace_id=tid):
                pass
            with trace_span("siting.subagent.audit", {"candidate": "光谷软件园"}, trace_id=tid):
                pass
            tree = get_trace_tree(tid)
            self.assertIsNotNone(tree)
            self.assertEqual(tree["spanCount"], 2)

            ptr = art.put(thread_id="t1", tool_name="probe", payload={"k": "v", "nums": [1, 2, 3]}, summary="test")
            client = TestClient(app)

            r_gov = client.get("/api/agent/governance")
            self.assertEqual(r_gov.status_code, 200)
            self.assertEqual(r_gov.json()["totalTools"], len(TOOL_SCHEMAS))

            r_sb = client.post("/api/agent/sandbox/calc", json={"code": "result = payback_months(630000, 33510)"})
            self.assertEqual(r_sb.status_code, 200)
            self.assertAlmostEqual(r_sb.json()["result"], 18.8, delta=0.05)

            r_art = client.get(f"/api/agent/artifacts/{ptr['artifactId']}", params={"section": "nums"})
            self.assertEqual(r_art.status_code, 200)
            self.assertIn("[1, 2, 3]", r_art.json()["content"])

            r_tree = client.get(f"/api/agent/traces/{tid}")
            self.assertEqual(r_tree.status_code, 200)
            self.assertEqual(r_tree.json()["spanCount"], 2)
        finally:
            set_artifact_store(None)
            set_siting_checkpointer(None)


if __name__ == "__main__":
    unittest.main()
