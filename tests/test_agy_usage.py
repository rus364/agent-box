"""Antigravity quota keeps subscription pools distinct and never refreshes on redraw."""

import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest import mock

from agent_box import agy, paths, runtime, statusline, usage
from agent_box.config import Config, StatuslineConfig


class AgyUsageTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.cache = self.root / "cache"
        self.enterContext(mock.patch.object(paths, "AGY_USAGE_CACHE_DIR", self.cache))
        self.enterContext(mock.patch.object(paths, "CONTAINER_AGY_ROOT", self.root / "profile"))
        self.enterContext(mock.patch.object(agy, "managed_binary", return_value="/test/agy"))
        self.enterContext(mock.patch.object(runtime, "runtime_config_base", return_value=Config()))
        self.enterContext(mock.patch.dict(os.environ, {"NO_COLOR": "1"}, clear=True))

    def test_cli_quota_preserves_both_pools_and_untouched_windows(self):
        """The primary segment stays stable while structured usage includes third-party pools."""
        data = {"status": "SUCCESS", "command": {"name": "usage", "data": {"groups": [
            {"name": "Gemini Models", "buckets": [
                {"id": "gemini-5h", "window": "5h", "remaining_fraction": 0.91, "reset_time": "2026-12-16T18:06:47Z"},
                {"id": "gemini-weekly", "window": "weekly", "remaining_fraction": 1},
            ]},
            {"name": "Claude and GPT models", "buckets": [
                {"id": "3p-5h", "window": "5h", "remaining_fraction": 1},
                {"id": "3p-weekly", "window": "weekly", "remaining_fraction": 0.5, "reset_time": "2026-12-22T07:06:47Z"},
            ]},
        ]}}}
        now = usage.parse_epoch("2026-12-16T17:06:47Z")
        result = subprocess.CompletedProcess([], 0, json.dumps(data), "")
        with (mock.patch.object(usage.time, "time", return_value=now),
              mock.patch.object(usage.subprocess, "run", return_value=result) as run):
            snapshot = usage.usage_snapshot("agy")
            self.assertEqual(snapshot["source"], "live")
            self.assertEqual(usage.format_snapshot(snapshot), "91/100 · 1h0m/—")
            self.assertEqual([w["models"] for w in snapshot["windows"]], [[], [], ["3p"], ["3p"]])
            self.assertEqual(snapshot["windows"][1], {
                "seconds": 604800, "remaining": 100, "reset_at": None, "models": [], "unstarted": True,
            })
            self.assertEqual(usage.usage_snapshot("agy")["source"], "cache")
        run.assert_called_once_with(["/test/agy", "usage", "--json"], input="", env={"NO_COLOR": "1"},
                                    text=True, capture_output=True, timeout=10)
        self.assertEqual(usage.agy_usage_cache_path().stat().st_mode & 0o777, 0o600)

    def test_payload_quota_supplies_shared_cache_and_context_without_cli(self):
        """A redraw can display current account data without a token-bearing request."""
        payload = {"product": "antigravity", "cwd": str(self.root), "email": "person@example.invalid",
                   "context_window": {"used_percentage": 20, "context_window_size": 100000,
                                      "total_input_tokens": 20000},
                   "quota": {"gemini-5h": {"remaining_fraction": 0.8, "reset_in_seconds": 3600},
                             "gemini-weekly": {"remaining_fraction": 1, "reset_in_seconds": 0}}}
        with (mock.patch.object(statusline, "format_prompt", return_value="prompt"),
              mock.patch.object(usage, "configured_usage_blocks", return_value=StatuslineConfig(agy_usage=True)),
              mock.patch.object(usage.subprocess, "run", side_effect=AssertionError("queried provider")),
              mock.patch.object(usage.time, "time", return_value=10_000)):
            self.assertEqual(statusline.render(json.dumps(payload)), "prompt │ ctx 20% · 20k/100k │ 80/100 · 1h0m/—")
            cached = usage._agy_snapshot(no_cache=False, allow_refresh=False)
            self.assertEqual(cached["source"], "cache")
            self.assertEqual(usage.format_snapshot(cached), "80/100 · 1h0m/—")
        self.assertNotIn(payload["email"], usage.agy_usage_cache_path().read_text())

    def test_cache_only_after_expiry_and_on_demand_fallback(self):
        """Neither a cold status line nor an expired observation may invoke the provider."""
        with mock.patch.object(usage.subprocess, "run", side_effect=AssertionError("queried provider")):
            self.assertEqual(usage.usage_snapshot("agy", allow_refresh=False)["source"], "unavailable")
            with mock.patch.object(usage.time, "time", return_value=1000):
                usage.agy_usage_from_payload({"quota": {"gemini-5h": {"remaining_fraction": 0.5,
                                                                       "reset_in_seconds": 600}}})
            with mock.patch.object(usage.time, "time", return_value=1030):
                self.assertTrue(usage.usage_snapshot("agy", allow_refresh=False)["fresh"])
            with mock.patch.object(usage.time, "time", return_value=1061):
                self.assertFalse(usage.usage_snapshot("agy", allow_refresh=False)["fresh"])
        with (mock.patch.object(usage.time, "time", return_value=1061),
              mock.patch.object(usage.subprocess, "run", side_effect=subprocess.TimeoutExpired("agy", 10))):
            snapshot = usage.usage_snapshot("agy", no_cache=True)
        self.assertEqual(snapshot["source"], "cache")
        self.assertFalse(snapshot["fresh"])
        self.assertEqual(snapshot["windows"][0]["reset_at"], 1600)

    def test_subscription_usage_rejects_api_key_billing_without_running_agy(self):
        """A usable Gemini key does not give access to an Antigravity subscription quota."""
        settings = paths.agy_settings_path()
        settings.parent.mkdir(parents=True)
        settings.write_text('{"modelProvider": "gemini"}')
        with (mock.patch.dict(os.environ, {"GEMINI_API_KEY": "fixture"}),
              mock.patch.object(usage.subprocess, "run", side_effect=AssertionError("queried provider"))):
            self.assertIn("API-key billing has no Antigravity subscription quota", usage.usage_snapshot("agy")["error"])
