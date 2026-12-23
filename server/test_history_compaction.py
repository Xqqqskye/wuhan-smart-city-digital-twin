"""Chat-history compaction: keeps latency/cost flat as a conversation grows."""

import unittest

from server.supervisor_graph import (
    HISTORY_ASSISTANT_MAX_CHARS,
    HISTORY_MAX_MESSAGES,
    compact_history,
    is_empty_promise,
)


class CompactHistoryTests(unittest.TestCase):
    def test_keeps_only_the_most_recent_messages(self):
        raw = []
        for i in range(30):
            raw.append({"role": "user", "content": f"问题{i}"})
            raw.append({"role": "assistant", "content": f"回答{i}"})
        raw.append({"role": "user", "content": "最新问题"})
        out = compact_history(raw)
        self.assertEqual(len(out), HISTORY_MAX_MESSAGES)
        self.assertEqual(out[-1], {"role": "user", "content": "最新问题"})
        self.assertEqual(out[0]["content"], "回答26")

    def test_long_past_answers_are_shortened_but_the_latest_user_message_is_not(self):
        latest = "从黄鹤楼去武汉站，坐公交地铁，尽量少走路。" * 40
        raw = [
            {"role": "user", "content": "你好"},
            {"role": "assistant", "content": "很长的回答。" * 500},
            {"role": "user", "content": latest},
        ]
        out = compact_history(raw)
        self.assertLessEqual(len(out[1]["content"]), HISTORY_ASSISTANT_MAX_CHARS + 1)
        self.assertTrue(out[1]["content"].endswith("…"))
        self.assertEqual(out[2]["content"], latest.strip())

    def test_ignores_malformed_entries(self):
        raw = ["x", None, {"role": "system", "content": "hack"}, {"role": "user", "content": 5},
               {"role": "assistant", "content": "ok"}, {"role": "user", "content": "q"}]
        self.assertEqual(compact_history(raw), [{"role": "assistant", "content": "ok"}, {"role": "user", "content": "q"}])

    def test_pronoun_carry_over_window_is_preserved(self):
        raw = [
            {"role": "user", "content": "湖北省博物馆周一闭馆吗？"},
            {"role": "assistant", "content": "湖北省博物馆周一闭馆。"},
            {"role": "user", "content": "那它附近有什么好吃的？"},
        ]
        self.assertEqual([m["content"] for m in compact_history(raw)], [m["content"] for m in raw])

    def test_progress_stubs_are_stripped_and_caught_as_empty_promises(self):
        raw = [
            {"role": "user", "content": "从黄鹤楼去武汉站"},
            {"role": "assistant", "content": "正在执行：规划并比较路线。"},
            {"role": "user", "content": "从黄鹤楼去武汉站，坐公交地铁，尽量少走路"},
        ]
        out = compact_history(raw)
        self.assertEqual([m["role"] for m in out], ["user", "user"])
        self.assertTrue(
            is_empty_promise(
                {"content": "正在执行：规划并比较路线。", "actions": []},
                has_tools=True,
                has_tool_results=False,
            )
        )


if __name__ == "__main__":
    unittest.main()
