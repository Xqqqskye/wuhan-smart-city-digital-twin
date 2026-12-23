"""Regression tests for the API hardening / code-hygiene fixes."""

import ast
import collections
import pathlib
import unittest

from fastapi.testclient import TestClient

from server.travel import app

SERVER_DIR = pathlib.Path(__file__).resolve().parent


class ChatEndpointBodyValidationTests(unittest.TestCase):
    """A bare JSON list/string used to reach `body.get(...)` downstream and surface as a 500."""

    @classmethod
    def setUpClass(cls):
        # No `with` block: skips the lifespan (RAG warm-up / network) — validation happens before any agent work.
        cls.client = TestClient(app)

    def test_non_object_json_is_rejected_with_400(self):
        for path in ("/api/agent/chat", "/api/qwen", "/api/agent/chat/stream", "/api/qwen/stream"):
            for payload in ("[]", '"hello"', "42", "null"):
                with self.subTest(path=path, payload=payload):
                    res = self.client.post(path, content=payload, headers={"content-type": "application/json"})
                    self.assertEqual(res.status_code, 400, res.text)
                    self.assertIn("JSON 对象", res.json()["detail"])

    def test_malformed_json_is_rejected_with_400(self):
        res = self.client.post("/api/agent/chat", content="{not-json", headers={"content-type": "application/json"})
        self.assertEqual(res.status_code, 400)
        self.assertEqual(res.json()["detail"], "请求格式无效")


class SourceHygieneTests(unittest.TestCase):
    def test_no_module_defines_the_same_top_level_name_twice(self):
        """The later definition silently shadows the earlier one (travel.py once had 4 duplicated Pydantic models)."""
        offenders = {}
        for path in sorted(SERVER_DIR.glob("*.py")) + sorted((SERVER_DIR / "eval").glob("*.py")):
            if path.name.startswith("test_"):
                continue
            tree = ast.parse(path.read_text(encoding="utf-8"))
            counts = collections.Counter(
                node.name
                for node in tree.body
                if isinstance(node, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef))
            )
            dups = {name: n for name, n in counts.items() if n > 1}
            if dups:
                offenders[path.name] = dups
        self.assertEqual(offenders, {})


if __name__ == "__main__":
    unittest.main()
