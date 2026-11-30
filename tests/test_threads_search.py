"""Anya, 30.11.2026: Threads keyword search in the admin Mini App (for Meta App Review)."""
import asyncio
import io
import json
import unittest
from types import SimpleNamespace
from unittest import mock
import urllib.error

import main


class ThreadsSearch(unittest.TestCase):
    def _call(self, opener, admin=True):
        with mock.patch.object(main, "_is_admin_request", return_value=admin), \
             mock.patch.object(main, "_threads_token", return_value="TOK"), \
             mock.patch("urllib.request.urlopen", side_effect=opener):
            return asyncio.run(main.admin_threads_search(SimpleNamespace(), q="habits", search_type="TOP", account="ru"))

    def test_results_without_the_token(self):
        def ok(url, timeout=30):
            self.assertIn("q=habits", url)
            return io.BytesIO(json.dumps({"data": [{"id": "1", "text": "hi", "username": "a",
                                                    "permalink": "https://x"}]}).encode())
        out = self._call(ok)
        self.assertTrue(out["ok"])
        self.assertEqual(out["items"][0]["text"], "hi")
        self.assertNotIn("TOK", json.dumps(out))

    def test_permission_error_is_shown_without_the_token(self):
        def denied(url, timeout=30):
            body = io.BytesIO(b'{"error":{"message":"Application does not have permission TOK"}}')
            raise urllib.error.HTTPError(url, 403, "x", {}, body)
        out = self._call(denied)
        self.assertFalse(out["ok"])
        self.assertIn("permission", out["error"])
        self.assertNotIn("TOK", out["error"])

    def test_only_admin(self):
        with self.assertRaises(Exception):
            self._call(lambda url, timeout=30: None, admin=False)


if __name__ == "__main__":
    unittest.main()
