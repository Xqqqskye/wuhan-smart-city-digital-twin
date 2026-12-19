import asyncio
import unittest

from server.state_graph import END, SQLiteCheckpointer, StateGraph


async def research(state):
    # '_'-prefixed run-scoped keys may hold non-JSON values (sets) and must never break persistence.
    return {"facts": ["a"], "_attempted": {("x", "y")}}


async def draft(state):
    return {"draft": True}


async def finalize(state):
    return {"done": True}


def build(cp):
    graph = StateGraph(cp)
    graph.add_node("research", research).add_node("draft", draft).add_node("finalize", finalize)
    graph.set_entry_point("research")
    graph.add_edge("research", "draft").add_edge("draft", "finalize").add_edge("finalize", END)
    return graph.compile(interrupt_before=["finalize"])


class StateGraphTests(unittest.IsolatedAsyncioTestCase):
    async def test_interrupt_persists_then_resume_completes_without_serialization_errors(self):
        cp = SQLiteCheckpointer(":memory:")
        graph = build(cp)
        first = await graph.ainvoke({"q": 1}, thread_id="t1")
        self.assertEqual((first.status, first.next_node), ("interrupted", "finalize"))
        saved = cp.get_latest("t1")
        self.assertNotIn("_attempted", saved.state)
        self.assertEqual(saved.state["facts"], ["a"])

        resumed = await graph.ainvoke({}, thread_id="t1", resume=True)
        self.assertEqual(resumed.status, "completed")
        self.assertEqual(resumed.visited_nodes, ["finalize"])
        self.assertTrue(cp.get_latest("t1").state["done"])
        cp.close()

    async def test_checkpoints_are_pruned_per_thread(self):
        cp = SQLiteCheckpointer(":memory:", max_per_thread=3)
        for index in range(8):
            cp.put("t2", node=f"n{index}", next_node=END, status="completed", state={"i": index})
        history = cp.list_history("t2", limit=50)
        self.assertEqual([item.state["i"] for item in history], [7, 6, 5])
        cp.close()


if __name__ == "__main__":
    unittest.main()
