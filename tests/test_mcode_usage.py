"""MiniMax subscription observations must follow the selected native login."""
import base64
import contextlib
import hashlib
import io
import json
import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from agent_box import cli, paths, usage


class MiniMaxUsageTests(unittest.TestCase):
    def setUp(self):
        stack = self.enterContext(contextlib.ExitStack())
        self.root = Path(stack.enter_context(tempfile.TemporaryDirectory()))
        stack.enter_context(mock.patch("agent_box.runtime.inside_box", return_value=False))
        self.cache = self.root / "cache"
        stack.enter_context(mock.patch.object(usage, "XDG_CACHE_HOME", self.cache))
        stack.enter_context(mock.patch.object(paths, "HOST_HOME", self.root))
        stack.enter_context(mock.patch.dict(os.environ, {"HOME": "/wrong", "MINIMAX_PROFILE": "work"}, clear=True))
        self.http = stack.enter_context(mock.patch.object(usage, "http_json"))
        self.now = int(time.time() * 1000)
        self.row = {"current_interval_total_count": 20, "current_interval_usage_count": 4,
                    "end_time": self.now + 3600000, "current_weekly_remaining_percent": 72,
                    "weekly_end_time": self.now + 172800000}
        self.http.return_value = {"model_remains": [self.row], "extra": "sensitive"}
        self.login(self.root / ".minimax-work")

    def login(self, root, region="en", epoch="first", **overrides):
        prefs = root / "preferences"
        prefs.mkdir(parents=True, exist_ok=True)
        (prefs / "mcode-region.json").write_text(json.dumps({"version": 1, "regions": {"prod": region}}))
        auth = root / "auth" / "prod" / region / "mcode-public"
        auth.mkdir(parents=True, exist_ok=True)
        digest = hashlib.sha256(f"{root}/auth\0mcode-public".encode()).digest()
        key = f"com.minimax.mcode.oauth.prod.{region}\0" + base64.urlsafe_b64encode(digest).decode().rstrip("=")
        fields = dict(clientId="mcode-public", audience="agent-backend", scopes=["agent.default"],
                      generation=1, expiresAtMs=self.now + 3600000)
        state = dict(fields, schemaVersion=2, status="authenticated", storeKind="file", region=region, buildEnv="prod")
        state.update(overrides)
        record = dict(fields, schemaVersion=1, accessToken="private", loginEpoch=epoch, tokenType="Bearer")
        (auth / "auth-state.json").write_text(json.dumps(state))
        path = auth / "auth.json"
        path.write_text(json.dumps({"schemaVersion": 1, "records": {key: record}}))
        path.chmod(0o600)
        return path

    def test_explicit_cli_and_cache_keep_only_selected_plan_limits(self):
        """The native count is remaining, and raw account details must stay out of reports and caches."""
        with contextlib.redirect_stdout(io.StringIO()) as output:
            cli.usage_command(["mcode", "--json", "--no-cache"])
        report = json.loads(output.getvalue())
        self.assertTrue(report["fresh"])
        self.assertEqual([w["remaining"] for w in report["windows"]], [20, 72])
        self.assertTrue(usage.format_snapshot(report).startswith("20/72"))
        self.assertEqual(usage.usage_snapshot("mcode")["source"], "cache")
        self.http.assert_called_once()
        self.assertTrue(self.http.call_args.args[0].startswith("https://platform.minimax.io/"))
        self.assertEqual(self.http.call_args.kwargs["headers"]["Authorization"], "Bearer private")
        for text in [output.getvalue(), *(p.read_text() for p in self.cache.rglob("*.json"))]:
            self.assertNotRegex(text, "private|sensitive|first")

    def test_region_directory_and_relogin_separate_cached_evidence(self):
        """A failed fetch can retain stale evidence only for the same login."""
        usage.usage_snapshot("mcode")
        self.http.side_effect = OSError("private")
        old = usage.usage_snapshot("mcode", no_cache=True)
        self.assertFalse(old["fresh"])
        self.assertEqual(old["source"], "cache")
        self.assertNotIn("private", old["error"])
        self.login(self.root / ".minimax-work", epoch="second")
        self.assertEqual(usage.usage_snapshot("mcode")["windows"], [])
        self.login(self.root / "custom", region="cn")
        os.environ["MINIMAX_DATA_DIR"] = str(self.root / "custom")
        self.assertEqual(usage.usage_snapshot("mcode")["windows"], [])
        self.assertTrue(self.http.call_args.args[0].startswith("https://www.minimaxi.com/"))
        os.environ["MAVIS_REGION"] = "en"
        self.assertFalse(usage.usage_snapshot("mcode")["fresh"])
        self.assertEqual(self.http.call_count, 4)

    def test_unsupported_or_inconsistent_login_never_sends_a_token(self):
        """A refresh race, logout or moved account must not fall through to a different record."""
        for changes in (dict(generation=2), dict(status="signed_out"), dict(storeKind="keychain"),
                        dict(expiresAtMs=0), dict(buildEnv="test"), dict(schemaVersion=3)):
            with self.subTest(changes=changes):
                self.login(self.root / ".minimax-work", **changes)
                self.assertFalse(usage.usage_snapshot("mcode")["fresh"])
        self.login(self.root / ".minimax-work")
        (self.root / ".minimax-work").rename(self.root / ".minimax-other")
        os.environ["MINIMAX_PROFILE"] = "other"
        self.assertFalse(usage.usage_snapshot("mcode")["fresh"])
        self.http.assert_not_called()

    def test_box_uses_only_the_mounted_profile(self):
        """A missing mount cannot select a native host login in a home workspace."""
        with mock.patch("agent_box.runtime.inside_box", return_value=True), \
                mock.patch("agent_box.runtime.KEEPER_PATH", Path(__file__)), \
                mock.patch("agent_box.mcode.profiles_mounted", return_value=False) as mounted, \
                mock.patch.object(paths, "CONTAINER_MCODE_ROOT", self.root / "box"):
            self.assertFalse(usage.usage_snapshot("mcode")["fresh"])
            self.http.assert_not_called()
            mounted.return_value = True
            self.login(self.root / "box/work", region="cn")
            self.assertTrue(usage.usage_snapshot("mcode")["fresh"])
            self.assertTrue(self.http.call_args.args[0].startswith("https://www.minimaxi.com/"))

    def test_errors_and_unlimited_are_distinct_from_exhaustion(self):
        """Ignore invalid or rejected windows, and never apply a zero count to an unlimited plan."""
        for bad in ({"base_resp": {"status_code": 1}, "model_remains": [self.row]},
                    {"model_remains": [{"current_interval_remaining_percent": True, "end_time": self.now}]},
                    {"model_remains": [{}]}):
            self.http.return_value = bad
            self.assertFalse(usage.usage_snapshot("mcode", no_cache=True)["fresh"])
        self.http.return_value = {"model_remains": [{"current_interval_status": 3,
                                                    "current_weekly_remaining_percent": 0,
                                                    "weekly_end_time": self.now + 90000}]}
        self.assertTrue(usage.format_snapshot(usage.usage_snapshot("mcode")).startswith("∞/0"))
