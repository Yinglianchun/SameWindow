from __future__ import annotations

import io
import json
import subprocess
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
import x_public_read as x

PID = "1985660000000000000"


class PublicXTest(unittest.TestCase):
    def test_targets(self):
        for url in (PID, f"https://x.com/test/status/{PID}?s=20",
                    f"https://twitter.com/i/web/status/{PID}"):
            self.assertEqual(x.post_id(url), PID)
        for url in ("https://evil.test/x.com/a/status/" + PID,
                    "https://x.com.evil.test/a/status/" + PID,
                    "https://u@x.com/a/status/" + PID, "https://x.com:443/a/status/" + PID,
                    "https://x.com/home", "--direct-network", "https://x.com/a/status/123/extra"):
            with self.assertRaises(ValueError):
                x.post_id(url)

    def test_worker_invocation_and_timeout(self):
        payload = {**x.failure(PID, "unavailable", "post")}
        with patch.object(x.subprocess, "run", return_value=subprocess.CompletedProcess(
            [], 0, json.dumps(payload).encode(), b"")) as run:
            self.assertEqual(x.read_public_x(PID), payload)
            self.assertEqual(run.call_args.args[0][-2:], [PID, "post"])
            self.assertEqual(run.call_args.kwargs["timeout"], x.TIMEOUT)
        with patch.object(x.subprocess, "run", side_effect=subprocess.TimeoutExpired([], 45)):
            self.assertEqual(x.read_public_x(PID)["error"]["kind"], "timeout")

    def test_invalid_worker_output(self):
        with patch.object(x.subprocess, "run", return_value=subprocess.CompletedProcess([], 0, b"{}", b"")):
            self.assertEqual(x.read_public_x(PID)["error"]["kind"], "invalid_worker_output")

    def test_budget_and_hosts(self):
        budget = x.Budget()
        with patch.object(budget.opener, "open") as opened:
            self.assertEqual(budget.get("example.com", "/", {})[0], 400)
            self.assertEqual(budget.get("x.com", "/home", {})[0], 400)
            opened.assert_not_called()
            budget.used = x.MAX_REQUESTS
            with self.assertRaisesRegex(x.ReadLimit, "request_limit"):
                budget.get("x.com", f"/a/status/{PID}", {})
            opened.assert_not_called()

    def test_rate_limit(self):
        budget = x.Budget()
        error = x.urllib.error.HTTPError("https://x.com", 429, "limited", {}, io.BytesIO(b""))
        with patch.object(budget.opener, "open", side_effect=error):
            with self.assertRaisesRegex(x.ReadLimit, "upstream_rate_limited"):
                budget.get("x.com", f"/a/status/{PID}", {})

    def test_post_and_thread_with_fake_public_data(self):
        sample = {"id_str": PID, "text": "hello", "user": {"screen_name": "test"},
                  "created_at": "2026-01-01", "favorite_count": 1,
                  "mediaDetails": [{"type": "photo", "media_url_https": "https://pbs.twimg.com/media/a.jpg"}]}
        def fake(budget, host, path, headers):
            if host == "cdn.syndication.twimg.com":
                return 200, {}, json.dumps(sample).encode()
            return 200, {"content-type": "text/html"}, b"<html></html>"
        with patch.object(x.Budget, "get", fake):
            for mode in ("post", "thread"):
                result = x.worker(PID, mode)
                self.assertTrue(result["ok"], result)
                self.assertEqual(result["posts"][0]["id"], PID)
                self.assertEqual(result["posts"][0]["text"], "hello")
                self.assertEqual(result["posts"][0]["photos"][0]["url"], "https://pbs.twimg.com/media/a.jpg")
            mismatch = x.worker("1985660000000000001", "post")
            self.assertFalse(mismatch["ok"])

    def test_no_browser_routing(self):
        import mcp_server
        # Import with the feature flag controlled by the smoke test; the worker
        # itself must not consult the browser even with a sleeping backend.
        with patch.object(mcp_server, "_control", side_effect=AssertionError("browser accessed")), \
             patch.object(x.subprocess, "run", return_value=subprocess.CompletedProcess(
                [], 0, json.dumps(x.failure(PID, "unavailable", "post")).encode(), b"")):
            self.assertFalse(x.read_public_x(PID)["ok"])


if __name__ == "__main__":
    unittest.main()
