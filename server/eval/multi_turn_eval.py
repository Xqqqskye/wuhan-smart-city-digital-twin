"""Multi-Turn State Continuity & Anti-Memory-Pollution Evaluation Suite.

Verifies 6 real multi-turn conversation challenges inspired by production Agent failure modes:
1. Pronoun entity carry-over (`湖北省博物馆 -> 那它附近有什么好吃的`)
2. Pronoun isochrone anchor carry-over (`黄鹤楼 -> 从那里坐地铁25分钟能去哪些免预约景点`)
3. Ephemeral companion tag isolation (`今天带老人去黄鹤楼` -> `明天我一个人去东湖`, zero pollution)
4. Stable profile memory persistence (`home: 光谷广场` survives ephemeral cleanup)
5. Cross-thread ephemeral isolation (`thread-A` `带宝宝` must NOT leak into `thread-B`)
6. Multi-turn commute mode-switch carry-over (`从黄鹤楼去武汉站开车` -> `那换地铁呢`)
"""

from __future__ import annotations

import asyncio
import json
import sys
import time
from typing import Any

from server.eval.badcase import BadcaseCollector
from server.rag import LocalHybridRAG
from server.state_graph import SQLiteCheckpointer
from server.supervisor_graph import UnifiedCitySupervisor


async def run_multi_turn_eval(badcases: BadcaseCollector | None = None) -> dict[str, Any]:
    rag = LocalHybridRAG(db_path=":memory:")
    rag.ensure_loaded_sync()
    cp = SQLiteCheckpointer(":memory:")
    bc = badcases or BadcaseCollector()
    results: list[dict[str, Any]] = []

    def stub_llm(**kwargs):
        return {"ok": True, "message": {"content": "已结合上下文完成核验。"}, "usage": {"prompt_tokens": 320, "completion_tokens": 48}}

    sup = UnifiedCitySupervisor(rag=rag, checkpointer=cp, llm_call_fn=stub_llm)

    try:
        # Scenario 1: Pronoun nearby carry-over
        t0 = time.monotonic()
        tid = "mt-coref-nearby"
        await sup.run_turn({"threadId": tid, "messages": [{"role": "user", "content": "湖北省博物馆周一闭馆吗？"}]})
        r2 = await sup.run_turn({
            "threadId": tid,
            "messages": [
                {"role": "user", "content": "湖北省博物馆周一闭馆吗？"},
                {"role": "assistant", "content": "湖北省博物馆周一闭馆。"},
                {"role": "user", "content": "那它附近有什么好吃的？"},
            ],
        })
        p2 = r2["payload"]
        carried = p2.get("carriedOverEntities") or []
        ok = any("湖北省博物馆" in e for e in carried) and bool(p2.get("spatialExplore") and p2["spatialExplore"].get("count", 0) >= 1)
        if not ok:
            bc.record("mt_1_pronoun_nearby", "coref_failure", "那它附近有什么好吃的？", "carry over 湖北省博物馆 + nearby dining", str(carried))
        results.append({
            "name": "mt_pronoun_nearby_carryover",
            "passed": ok,
            "ms": round((time.monotonic() - t0) * 1000, 1),
            "detail": f"carried={carried}, nearbyCount={(p2.get('spatialExplore') or {}).get('count', 0)}",
        })

        # Scenario 2: Pronoun isochrone anchor carry-over
        t0 = time.monotonic()
        tid = "mt-coref-iso"
        await sup.run_turn({"threadId": tid, "messages": [{"role": "user", "content": "黄鹤楼门票多少钱？"}]})
        r2 = await sup.run_turn({
            "threadId": tid,
            "messages": [
                {"role": "user", "content": "黄鹤楼门票多少钱？"},
                {"role": "assistant", "content": "黄鹤楼门票70元。"},
                {"role": "user", "content": "从那里坐地铁25分钟内可达哪些免预约景点？"},
            ],
        })
        p2 = r2["payload"]
        iso = p2.get("isochroneReachable") or {}
        ok = iso.get("anchor") == "黄鹤楼" and iso.get("count", 0) >= 1
        if not ok:
            bc.record("mt_2_pronoun_isochrone", "coref_failure", "从那里坐地铁25分钟内可达哪些免预约景点？", "anchor=黄鹤楼", str(iso))
        results.append({
            "name": "mt_pronoun_isochrone_anchor",
            "passed": ok,
            "ms": round((time.monotonic() - t0) * 1000, 1),
            "detail": f"anchor={iso.get('anchor')}, reachable={iso.get('count', 0)}",
        })

        # Scenario 3: Ephemeral companion memory does NOT pollute solo Turn 2
        t0 = time.monotonic()
        tid = "mt-ephemeral-isolation"
        uid = "u-mt-solo"
        await sup.run_turn({
            "threadId": tid,
            "messages": [{"role": "user", "content": "今天带老人去黄鹤楼怎么走？"}],
            "context": {"memory": {"profile": {"syncId": uid, "home": "光谷广场"}}},
        })
        await sup.run_turn({
            "threadId": tid,
            "messages": [
                {"role": "user", "content": "今天带老人去黄鹤楼怎么走？"},
                {"role": "assistant", "content": "建议地铁。"},
                {"role": "user", "content": "明天我一个人去东湖怎么走？"},
            ],
            "context": {"memory": {"profile": {"syncId": uid, "home": "光谷广场"}}},
        })
        mems_after = await rag.recall_user_memories("东湖 路线", user_id=uid, thread_id=tid, current_query="明天我一个人去东湖怎么走？")
        leaked = any("老人" in m["content"] for m in mems_after)
        stable_kept = any("光谷广场" in m["content"] for m in mems_after)
        ok = (not leaked) and stable_kept
        if not ok:
            bc.record("mt_3_ephemeral_no_pollution", "memory_pollution", "明天我一个人去东湖", "no 老人 & keep 光谷广场", str(mems_after))
        results.append({
            "name": "mt_ephemeral_companion_anti_pollution",
            "passed": ok,
            "ms": round((time.monotonic() - t0) * 1000, 1),
            "detail": f"leaked={leaked}, stableKept={stable_kept}",
        })

        # Scenario 4: Cross-thread ephemeral memory isolation
        t0 = time.monotonic()
        uid_x = "u-mt-cross-thread"
        await rag.add_user_memory("本轮临时出行场景：带宝宝", user_id=uid_x, thread_id="thread-A")
        await rag.add_user_memory("用户日常偏好出行方式：公交地铁", user_id=uid_x, scope="stable")
        mems_b = await rag.recall_user_memories("出门", user_id=uid_x, thread_id="thread-B")
        leaked_b = any("带宝宝" in m["content"] for m in mems_b)
        kept_stable_b = any("公交地铁" in m["content"] for m in mems_b)
        ok = (not leaked_b) and kept_stable_b
        if not ok:
            bc.record("mt_4_cross_thread_isolation", "memory_pollution", "thread-B recall", "no 带宝宝 in thread-B", str(mems_b))
        results.append({
            "name": "mt_cross_thread_ephemeral_isolation",
            "passed": ok,
            "ms": round((time.monotonic() - t0) * 1000, 1),
            "detail": f"leakedAcrossThread={leaked_b}, stableKept={kept_stable_b}",
        })

        # Scenario 5: Explicit ephemeral clear preserves stable profile
        t0 = time.monotonic()
        removed = rag.clear_ephemeral_memories(user_id=uid_x)
        mems_a = await rag.recall_user_memories("出门", user_id=uid_x, thread_id="thread-A")
        ok = removed >= 1 and not any("带宝宝" in m["content"] for m in mems_a) and any("公交地铁" in m["content"] for m in mems_a)
        results.append({
            "name": "mt_clear_ephemeral_preserves_stable",
            "passed": ok,
            "ms": round((time.monotonic() - t0) * 1000, 1),
            "detail": f"cleared={removed}, remaining={len(mems_a)}",
        })

        # Scenario 6: Mode-switch commute follow-up retains entities & commute_agent route
        t0 = time.monotonic()
        tid = "mt-mode-switch"
        await sup.run_turn({"threadId": tid, "messages": [{"role": "user", "content": "从黄鹤楼开车去湖北省博物馆怎么走？"}]})
        r2 = await sup.run_turn({
            "threadId": tid,
            "messages": [
                {"role": "user", "content": "从黄鹤楼开车去湖北省博物馆怎么走？"},
                {"role": "assistant", "content": "已规划驾车路线。"},
                {"role": "user", "content": "那换地铁呢？"},
            ],
        })
        p2 = r2["payload"]
        carried = p2.get("carriedOverEntities") or []
        ok = "commute_agent" in (p2.get("agent", {}).get("subAgents") or []) and len(carried) >= 1
        if not ok:
            bc.record("mt_6_mode_switch", "coref_failure", "那换地铁呢？", "commute_agent + carried entities", str(p2.get("agent")))
        results.append({
            "name": "mt_commute_mode_switch_carryover",
            "passed": ok,
            "ms": round((time.monotonic() - t0) * 1000, 1),
            "detail": f"agent={p2.get('agent', {}).get('id')}, carried={carried}",
        })
    finally:
        cp.close()
        rag.close()

    passed = sum(1 for r in results if r["passed"])
    return {
        "suite": "wuhan-city-agent-multiturn-eval",
        "passed": passed,
        "total": len(results),
        "passRate": round((passed / len(results)) * 100, 1) if results else 0.0,
        "totalMs": round(sum(r["ms"] for r in results), 1),
        "cases": results,
    }


def main() -> int:
    report = asyncio.run(run_multi_turn_eval())
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0 if report["passed"] == report["total"] else 1


if __name__ == "__main__":
    sys.exit(main())
