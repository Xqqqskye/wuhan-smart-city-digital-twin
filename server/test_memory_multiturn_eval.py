"""Unit tests for ephemeral vs stable memory, multi-turn coref carry-over, SQLite trace report, and eval suite."""

from __future__ import annotations

import asyncio
import unittest

from server.eval.ablation_eval import run_all_benchmarks
from server.eval.badcase import BadcaseCollector
from server.eval.cost import CostTracker, estimate_tokens
from server.rag import LocalHybridRAG
from server.telemetry import clear_traces, set_trace_db_path, trace_report, trace_span


class MemoryMultiTurnTelemetryTests(unittest.TestCase):
    def test_ephemeral_vs_stable_memory_scope_and_solo_override(self) -> None:
        rag = LocalHybridRAG(db_path=":memory:")
        rag.ensure_loaded_sync()
        try:
            self.assertEqual(rag.classify_memory_scope("今天带宝宝去东湖"), "ephemeral")
            self.assertEqual(rag.classify_memory_scope("家在光谷广场，习惯坐地铁"), "stable")

            asyncio.run(rag.add_user_memory("家在光谷广场", user_id="u1", scope="stable"))
            asyncio.run(rag.add_user_memory("本轮带宝宝出门", user_id="u1", thread_id="t1"))

            # Same thread recalls both
            m1 = asyncio.run(rag.recall_user_memories("出门", user_id="u1", thread_id="t1"))
            self.assertTrue(any("带宝宝" in m["content"] for m in m1))
            self.assertTrue(any("光谷广场" in m["content"] for m in m1))

            # Different thread isolates ephemeral memory
            m_other = asyncio.run(rag.recall_user_memories("出门", user_id="u1", thread_id="t2"))
            self.assertFalse(any("带宝宝" in m["content"] for m in m_other))
            self.assertTrue(any("光谷广场" in m["content"] for m in m_other))

            # Solo override clears conflicting companion ephemeral memory
            m_solo = asyncio.run(rag.recall_user_memories("出门", user_id="u1", thread_id="t1", current_query="我一个人出门"))
            self.assertFalse(any("带宝宝" in m["content"] for m in m_solo))
            self.assertTrue(any("光谷广场" in m["content"] for m in m_solo))
        finally:
            rag.close()

    def test_sqlite_telemetry_persistence_and_cost_report(self) -> None:
        set_trace_db_path(":memory:")
        clear_traces()
        with trace_span("supervisor.specialist.city_intel_agent", {"model": "qwen-plus"}) as attrs:
            attrs["prompt_tokens"] = 1000
            attrs["completion_tokens"] = 250
        rep = trace_report(limit=50)
        self.assertGreaterEqual(rep["totalSpans"], 1)
        self.assertEqual(rep["totalPromptTokens"], 1000)
        self.assertEqual(rep["totalCompletionTokens"], 250)
        self.assertAlmostEqual(rep["totalCostCny"], 0.0013, places=6)
        self.assertTrue(any(n["node"] == "supervisor.specialist.city_intel_agent" for n in rep["nodes"]))

    def test_cost_tracker_and_badcase_collector(self) -> None:
        ct = CostTracker(model="qwen-plus")
        ct.add("turn1", prompt_tokens=estimate_tokens({"hello": "武汉"}), completion_tokens=100)
        self.assertGreater(ct.summary()["totalCostCny"], 0.0)

        bc = BadcaseCollector()
        bc.record("c1", "memory_pollution", "我一个人出门", "no 老人", "带老人")
        self.assertEqual(bc.summary()["totalBadcases"], 1)
        self.assertEqual(bc.summary()["byCategory"]["memory_pollution"], 1)

    def test_full_ablation_and_multiturn_benchmarks_pass_100_pct(self) -> None:
        report = run_all_benchmarks(save_files=False)
        self.assertEqual(report["ablationRag"]["ragOnAccuracyPct"], 100.0)
        self.assertGreater(report["ablationRag"]["accuracyGainPct"], 50.0)
        self.assertEqual(report["ablationSupervisor"]["routingAccuracyPct"], 100.0)
        self.assertEqual(report["ablationSupervisor"]["crossDomainToolIsolationPct"], 100.0)
        self.assertGreater(report["ablationSupervisor"]["toolSchemaTokenReductionPct"], 40.0)
        self.assertEqual(report["multiTurnEval"]["passRate"], 100.0)
        self.assertEqual(report["badcases"]["totalBadcases"], 0)


if __name__ == "__main__":
    unittest.main()
