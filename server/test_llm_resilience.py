"""Resilience of the Qwen LLM calls: fail fast on stalled upstream connections and retry once before any byte arrives."""

import json
import unittest
from unittest.mock import patch

import httpx

from server import supervisor_graph as sg
from server.rag import LocalHybridRAG
from server.state_graph import SQLiteCheckpointer


def _sse(*texts: str) -> bytes:
    lines = []
    for text in texts:
        lines.append("data: " + json.dumps({"choices": [{"delta": {"content": text}}]}, ensure_ascii=False))
        lines.append("")
    lines.append('data: {"choices": [], "usage": {"prompt_tokens": 7, "completion_tokens": 3}}')
    lines.append("")
    lines.append("data: [DONE]")
    lines.append("")
    return "\n".join(lines).encode("utf-8")


class _FailsAfterFirstChunk(httpx.AsyncByteStream):
    """Delivers one SSE chunk, then the connection dies (data already reached the caller)."""

    async def __aiter__(self):
        yield _sse("部分内容")[: _sse("部分内容").index(b"\n\n") + 2]
        raise httpx.ReadTimeout("stalled mid-stream")


class QwenCallResilienceTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.sup = sg.UnifiedCitySupervisor(
            rag=LocalHybridRAG(db_path=":memory:"), checkpointer=SQLiteCheckpointer(":memory:")
        )
        self.sup._api_config = lambda: ("test-key", "http://qwen.test/v1", "qwen-plus", "qwen-plus")
        self.calls = 0

    def _patch_client(self, handler):
        def factory(timeout):
            return httpx.AsyncClient(timeout=timeout, transport=httpx.MockTransport(handler))

        return patch.object(sg, "_new_http_client", factory)

    async def _stream(self):
        deltas = []
        result = await self.sup._call_qwen_stream(
            system_messages=[], messages=[{"role": "user", "content": "hi"}], tools=[], final_synthesis=True,
            on_delta=deltas.append,
        )
        return result, deltas

    async def test_stream_stalled_before_first_byte_is_retried_once(self):
        def handler(request):
            self.calls += 1
            if self.calls == 1:
                raise httpx.ReadTimeout("no first token", request=request)
            return httpx.Response(200, content=_sse("你好", "武汉"))

        with self._patch_client(handler):
            result, deltas = await self._stream()
        self.assertEqual(self.calls, 2)
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["message"]["content"], "你好武汉")
        self.assertEqual(deltas, ["你好", "武汉"])
        self.assertEqual(result["usage"]["prompt_tokens"], 7)

    async def test_stream_gives_up_after_one_retry_with_a_clear_error(self):
        def handler(request):
            self.calls += 1
            raise httpx.ConnectTimeout("dashscope unreachable", request=request)

        with self._patch_client(handler):
            result, _ = await self._stream()
        self.assertEqual(self.calls, 2)
        self.assertFalse(result["ok"])
        self.assertIn("超时或中断", result["error"])

    async def test_stream_is_not_retried_once_data_has_been_delivered(self):
        def handler(request):
            self.calls += 1
            return httpx.Response(200, stream=_FailsAfterFirstChunk())

        with self._patch_client(handler):
            result, deltas = await self._stream()
        self.assertEqual(self.calls, 1, "retrying after partial output would duplicate text for the user")
        self.assertFalse(result["ok"])
        self.assertEqual(deltas, ["部分内容"])

    async def test_http_errors_are_not_retried(self):
        def handler(request):
            self.calls += 1
            return httpx.Response(401, json={"error": {"message": "invalid api key"}})

        with self._patch_client(handler):
            result, _ = await self._stream()
        self.assertEqual(self.calls, 1)
        self.assertEqual(result, {"ok": False, "error": "invalid api key"})

    async def test_non_stream_call_retries_connect_failures_once(self):
        def handler(request):
            self.calls += 1
            if self.calls == 1:
                raise httpx.ConnectError("connection refused", request=request)
            return httpx.Response(200, json={"choices": [{"message": {"content": "ok"}}], "usage": {"total_tokens": 5}})

        with self._patch_client(handler):
            result = await self.sup._call_qwen_once(
                system_messages=[], messages=[{"role": "user", "content": "hi"}], tools=[], final_synthesis=True
            )
        self.assertEqual(self.calls, 2)
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["message"]["content"], "ok")

    def test_timeouts_fail_fast_instead_of_a_flat_35_seconds(self):
        self.assertLessEqual(sg.QWEN_STREAM_TIMEOUT.connect, 5)
        self.assertLessEqual(sg.QWEN_STREAM_TIMEOUT.read, 20)
        # worst case = (connect + read) * 2 attempts must stay below the browser's 50s idle timeout
        worst_case = (sg.QWEN_STREAM_TIMEOUT.connect + sg.QWEN_STREAM_TIMEOUT.read) * 2
        self.assertLess(worst_case, 50)


if __name__ == "__main__":
    unittest.main()
