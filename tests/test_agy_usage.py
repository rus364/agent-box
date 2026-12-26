"""Antigravity keeps subscription pools distinct without blocking redraws on its CLI."""

import contextlib
import io
import json
import math
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest import mock

from agent_box import (
    agy, cli, config as config_module, external_launch, herdr, launch_options, paths, personal_config, project_config, runtime,
    statusline, usage,
)
from agent_box.config import AGENT_PROXY_FILE, Config
from agent_box.errors import SharedFileConflict
from agent_box.usage_config import Layout
from agent_box.workspace import Workspace
from test_external_config import agy_config


class AgyUsageTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.cache = self.root / "cache"
        self.enterContext(mock.patch.object(paths, "AGY_USAGE_CACHE_DIR", self.cache))
        self.enterContext(mock.patch.object(paths, "CONTAINER_AGY_ROOT", self.root / "profile"))
        self.resolver = agy.executable
        self.enterContext(mock.patch.object(agy, "executable", return_value="/test/agy"))
        self.enterContext(mock.patch.object(runtime, "inside_box", return_value=False))
        self.enterContext(mock.patch.object(config_module, "CONFIG_FILE", self.root / "config.json"))
        self.enterContext(mock.patch.dict(os.environ, {"NO_COLOR": "1"}, clear=True))
        self.token = paths.agy_oauth_paths()[0]
        self.token.parent.mkdir(parents=True)
        self.token.write_text("fixture oauth token")

    @staticmethod
    def quota_result():
        return subprocess.CompletedProcess([], 0, json.dumps({
            "quota": {"gemini-5h": {"remaining_fraction": 0.5, "reset_in_seconds": 600}},
        }), "")

    def test_a_save_during_usage_rechecks_billing_and_identity_without_repeating_the_query(self):
        """A login can be saved on either side of the live probe. Redraws cannot wait for a save."""
        conflict = SharedFileConflict("concurrent save")
        with (mock.patch.object(agy, "native_model_provider", side_effect=[conflict, None]),
              mock.patch.object(usage, "_agy_file_identity", side_effect=[conflict, "same", conflict, "same"]),
              mock.patch.object(usage.subprocess, "run", return_value=self.quota_result()) as run,
              mock.patch("time.sleep")):
            self.assertTrue(usage.usage_snapshot("agy")["fresh"])
            run.assert_called_once()
        with (mock.patch.object(agy, "native_model_provider", side_effect=conflict),
              mock.patch("time.sleep") as pause):
            self.assertFalse(usage.usage_snapshot("agy", _cache_only=True)["fresh"])
            pause.assert_not_called()

    def test_cli_quota_preserves_both_pools_and_untouched_windows(self):
        """The CLI and cache preserve both pools, exact percentages and partial quotas."""
        third_party = math.nextafter(0.34, 0)
        data = {"status": "SUCCESS", "identity": "fixture@example.invalid", "command": {"name": "usage", "data": {"groups": [
            {"name": "Gemini Models", "buckets": [
                {"id": "gemini-5h", "window": "5h", "remaining_fraction": 0.29, "reset_time": "2026-12-16T18:06:47Z"},
                {"id": "gemini-weekly", "window": "weekly", "remaining_fraction": 1},
            ]},
            {"name": "Claude and GPT models", "buckets": [
                {"id": "3p-5h", "window": "5h", "remaining_fraction": 1, "reset_in_seconds": 600},
                {"id": "3p-weekly", "window": "weekly", "remaining_fraction": third_party,
                 "reset_time": "2026-12-22T07:06:47Z"},
            ]},
        ]}}}
        now = usage.parse_epoch("2026-12-16T17:06:47Z")
        result = subprocess.CompletedProcess([], 0, json.dumps(data), "")
        with (mock.patch.object(usage.time, "time", return_value=now),
              mock.patch.object(usage.subprocess, "run", return_value=result) as run):
            snapshot = usage.usage_snapshot("agy")
            self.assertEqual(snapshot["source"], "live")
            with contextlib.redirect_stdout(io.StringIO()) as out:
                cli.usage_command(["agy"])
            self.assertTrue(out.getvalue().startswith("Gemini 29/100 · 1h0m/— / Third-party 100/33 · 10m/"))
            self.assertEqual([w["models"] for w in snapshot["windows"]], [[], [], ["3p"], ["3p"]])
            self.assertEqual(snapshot["windows"][1], {
                "seconds": 604800, "remaining": 100, "reset_at": None, "models": [], "unstarted": True,
            })
            self.assertEqual(snapshot["windows"][0]["remaining"], 29)
            self.assertEqual(snapshot["windows"][2], {
                "seconds": 18000, "remaining": 100, "reset_at": now + 600, "models": ["3p"],
            })
            self.assertLess(snapshot["windows"][3]["remaining"], 34)
            with contextlib.redirect_stdout(io.StringIO()) as out:
                cli.usage_command(["agy", "--json"])
            cached = json.loads(out.getvalue())
            self.assertEqual(cached["source"], "cache")
            self.assertCountEqual(cached["windows"], snapshot["windows"])
        run.assert_called_once_with(["/test/agy", "usage", "--json"], input="",
                                        env={"NO_COLOR": "1", "HOME": str(paths.HOST_HOME),
                                             "AGY_CLI_DISABLE_AUTO_UPDATE": "1"},
                                    text=True, capture_output=True, timeout=10)
        cache, = self.cache.iterdir()
        self.assertEqual(cache.stat().st_mode & 0o777, 0o600)
        stored = json.loads(cache.read_text())
        self.assertEqual(set(stored), {"quota", "observed_at"})
        self.assertEqual(stored["quota"]["3p-5h"]["reset_time"], now + 600)
        self.assertEqual(stored["quota"]["3p-weekly"]["remaining_fraction"], third_party)
        self.assertNotIn(data["identity"], cache.read_text())
        self.assertNotIn(self.token.read_text(), cache.read_text())

    def test_payload_quota_shows_both_pools_without_populating_the_current_cache(self):
        """A pane can outlive an account switch and its payload is valid only for that pane."""
        payload = {"product": "antigravity", "cwd": str(self.root), "email": "person@example.invalid",
                   "context_window": {"used_percentage": 20, "context_window_size": 100000,
                                      "total_input_tokens": 20000},
                   "quota": {"gemini-5h": {"remaining_fraction": 0.29, "reset_in_seconds": 3600},
                             "gemini-weekly": {"remaining_fraction": 1, "reset_in_seconds": 0},
                             "3p-5h": {"remaining_fraction": math.nextafter(0.34, 0), "reset_in_seconds": 3600},
                             "3p-weekly": {"remaining_fraction": 1, "reset_in_seconds": 1800}}}
        self.token.write_text("different oauth token")
        with (mock.patch.object(statusline, "format_prompt", return_value="prompt") as prompt,
              mock.patch.object(usage, "configured_usage_layout", return_value=Layout({"enabled": ["agy", "agy-third-party"]})),
              mock.patch.object(usage.subprocess, "run", side_effect=AssertionError("queried provider")),
              mock.patch.object(usage.time, "time", return_value=10_000)):
            self.assertEqual(statusline.render(json.dumps(payload)),
                             "prompt │ ctx 20% · 20k/100k │ Gemini 29/100 · 1h0m/— │ Third-party 33/100 · 1h0m/30m")
            self.assertEqual(prompt.call_args.args, (self.root,))
            cached = usage._agy_snapshot(no_cache=False, allow_refresh=False)
            self.assertEqual(cached["source"], "unavailable")
        self.assertFalse(self.cache.exists())

    def test_full_window_uses_absolute_reset_ahead_of_relative_reset(self):
        """The absolute deadline controls expiry even when a full pool reports a relative timer."""
        for relative in (0, 600):
            with self.subTest(relative=relative):
                quota = {"gemini-5h": {"remaining_fraction": 1, "reset_time": 1200, "reset_in_seconds": relative}}
                window, = usage.agy_usage_windows({"quota": quota}, 1000)
                self.assertEqual(window["reset_at"], 1200)
                self.assertNotIn("unstarted", window)

    def test_quota_normalization_preserves_the_side_of_a_whole_percent(self):
        """Scaling cannot promote a partial percentage or move an exact reserve threshold."""
        cases = ((-0.1, 0), (0, 0), (0.005, 0.5), (0.2899, 28.99), (0.29, 29), (0.58, 58),
                 (math.nextafter(0.34, 0), math.nextafter(34, 0)),
                 (math.nextafter(0.35, 1), math.nextafter(35, math.inf)),
                 (math.nextafter(1, 0), math.nextafter(100, 0)), (1, 100), (1.1, 100))
        for fraction, expected in cases:
            with self.subTest(fraction=fraction):
                quota = {"gemini-5h": {"remaining_fraction": fraction, "reset_in_seconds": 600}}
                window, = usage.agy_usage_windows({"quota": quota}, 1000)
                self.assertEqual(window["remaining"], expected)

    def test_cache_only_after_expiry_and_on_demand_fallback(self):
        """Neither a cold status line nor an expired observation may invoke the provider."""
        with (mock.patch.object(usage.time, "time", return_value=1000),
              mock.patch.object(usage.subprocess, "run", return_value=self.quota_result())):
            self.assertTrue(usage.usage_snapshot("agy")["fresh"])
        with mock.patch.object(usage.subprocess, "run", side_effect=AssertionError("queried provider")):
            with mock.patch.object(usage.time, "time", return_value=1030):
                self.assertTrue(usage.usage_snapshot("agy", allow_refresh=False)["fresh"])
            with mock.patch.object(usage.time, "time", return_value=1061):
                self.assertFalse(usage.usage_snapshot("agy", allow_refresh=False)["fresh"])
        with (mock.patch.object(usage.time, "time", return_value=1061),
              mock.patch.object(usage.subprocess, "run", side_effect=subprocess.TimeoutExpired("agy", 2.5))):
            snapshot = usage.usage_snapshot("agy", no_cache=True)
        self.assertEqual(snapshot["source"], "cache")
        self.assertFalse(snapshot["fresh"])
        self.assertEqual(snapshot["windows"][0]["reset_at"], 1600)
        self.assertIn("timed out after 2.5 seconds", snapshot["error"])

    def test_cli_quota_timeout_reports_safe_guidance_and_preserves_neighbors(self):
        """A slow quota lookup needs actionable diagnostics without exposing native details."""
        blocks = Layout({"enabled": ["codex", "agy", "agy-third-party"]})
        timeout = subprocess.TimeoutExpired(
            ["/private/agy", "usage", "--json"], 10,
            output="private fixture stdout", stderr="private fixture stderr",
        )
        diagnostic = ("agy: Antigravity usage timed out after 10 seconds. "
                      "Check connectivity and run agy usage --json directly.")
        line = f"Codex fixture │ Gemini {usage.PLACEHOLDER_USAGE} │ Third-party {usage.PLACEHOLDER_USAGE}"
        with (mock.patch.object(usage, "configured_usage_layout", return_value=blocks),
              mock.patch.object(usage, "codex_usage", return_value="Codex fixture"),
              mock.patch.object(statusline, "format_prompt", return_value="prompt"),
              mock.patch.object(usage.subprocess, "run", side_effect=timeout) as run):
            with contextlib.redirect_stdout(io.StringIO()) as out, contextlib.redirect_stderr(io.StringIO()) as err:
                cli.usage_command(["--panel"])
            self.assertEqual(out.getvalue().strip(), line)
            self.assertEqual(err.getvalue().splitlines(), [diagnostic])
            run.assert_called_once()
            run.reset_mock()

            with contextlib.redirect_stdout(io.StringIO()) as out, contextlib.redirect_stderr(io.StringIO()) as err:
                cli.usage_command(["agy", "--json"])
            self.assertEqual(json.loads(out.getvalue()), {
                "provider": "agy", "fresh": False, "source": "unavailable",
                "observed_at": 0, "windows": [], "error": diagnostic,
            })
            self.assertEqual(err.getvalue(), "")
            run.assert_called_once()
            run.reset_mock()

            with (contextlib.redirect_stderr(io.StringIO()) as err,
                  mock.patch("agent_box.usage_refresh.start") as refresh,
                  mock.patch.object(usage, "XDG_CACHE_HOME", self.root / "cold-cache")):
                self.assertEqual(statusline.render("{}"), f"prompt │ {line.replace('Codex fixture', usage.PLACEHOLDER_USAGE)}")
                self.assertEqual([call.args[0] for call in refresh.call_args_list], ["codex", "agy"])
            self.assertEqual(err.getvalue(), "")
            run.assert_not_called()
        self.assertFalse(self.cache.exists())

    def test_account_change_and_logout_cannot_reuse_cache_or_racing_cli_results(self):
        """Observation, lookup and publication use the same native login."""
        with mock.patch.object(usage.subprocess, "run", return_value=self.quota_result()):
            self.assertTrue(usage.usage_snapshot("agy")["fresh"])
        self.token.write_text("second account")
        with mock.patch.object(usage.subprocess, "run", side_effect=AssertionError("redraw queried provider")):
            self.assertEqual(usage.usage_snapshot("agy", allow_refresh=False)["windows"], [])

        accounts = iter(range(3))

        def switch(*args, **kwargs):
            self.token.write_text(f"account {next(accounts)}")
            return self.quota_result()

        with mock.patch.object(usage.subprocess, "run", side_effect=switch) as run:
            snapshot = usage.usage_snapshot("agy")
        self.assertEqual(run.call_count, 2)
        self.assertFalse(snapshot["fresh"])
        self.assertIn("login changed", snapshot["error"])
        self.assertEqual(snapshot["windows"], [])

        def switch_once(*args, **kwargs):
            self.token.write_text("settled account")
            return self.quota_result()

        # One switch during a lookup is answered by looking up the new login.
        with mock.patch.object(usage.subprocess, "run", side_effect=switch_once) as run:
            self.assertTrue(usage.usage_snapshot("agy", no_cache=True)["fresh"])
        self.assertEqual(run.call_count, 2)

        def logout(*args, **kwargs):
            if not self.token.exists():
                return subprocess.CompletedProcess([], 1, "", "Sign in first.")
            self.token.unlink()
            return self.quota_result()

        with mock.patch.object(usage.subprocess, "run", side_effect=logout):
            snapshot = usage.usage_snapshot("agy", no_cache=True)
        self.assertFalse(snapshot["fresh"])
        self.assertIn("Sign in", snapshot["error"])
        self.assertEqual(snapshot["windows"], [])
        with mock.patch.object(usage.subprocess, "run", side_effect=AssertionError("redraw queried provider")):
            self.assertEqual(usage.usage_snapshot("agy", allow_refresh=False)["windows"], [])
        self.assertEqual(len(list(self.cache.iterdir())), 1)

    def test_a_rejected_file_login_withdraws_its_quota_from_redraws(self):
        """The token file can stay behind after its login was revoked, so its name proves nothing."""
        with mock.patch.object(subprocess, "run", return_value=self.quota_result()):
            self.assertTrue(usage.usage_snapshot("agy")["fresh"])
        rejected = subprocess.CompletedProcess([], 1, "", "Sign in first.")
        with mock.patch.object(subprocess, "run", return_value=rejected):
            self.assertIn("Sign in", usage.usage_snapshot("agy", no_cache=True)["error"])
        self.assertEqual(usage.usage_snapshot("agy", _cache_only=True)["windows"], [])

    def native_account(self, name):
        return subprocess.CompletedProcess([], 0, f"Signed in as {name}@example.invalid (Google OAuth).\n".encode(), b"")

    def test_native_store_without_token_files_feeds_redraws_from_the_last_verified_lookup(self):
        """A keyring login left the status line without quota forever. Only a redraw may skip the login check."""
        self.token.unlink()
        first, second = self.native_account("first"), self.native_account("second")
        failure = subprocess.CompletedProcess([], 1, "", "backend failed")

        def redraw():
            with mock.patch.object(usage.subprocess, "run", side_effect=AssertionError("redraw queried provider")):
                return usage.usage_snapshot("agy", _cache_only=True)["windows"]

        self.assertEqual(redraw(), [])
        for _ in range(2):
            with mock.patch.object(usage.subprocess, "run", side_effect=[first, self.quota_result(), first]) as run:
                self.assertEqual(usage.usage_snapshot("agy")["source"], "live")
                self.assertEqual([call.args[0][1] for call in run.call_args_list], ["login", "usage", "login"])
        self.assertEqual(redraw()[0]["remaining"], 50)
        cache, = self.cache.iterdir()
        self.assertNotIn("first@", cache.read_text())
        with mock.patch.object(usage.subprocess, "run", side_effect=AssertionError("reserve check queried provider")):
            self.assertEqual(usage.usage_snapshot("agy", allow_refresh=False)["windows"], [])
        with mock.patch.object(usage.subprocess, "run", side_effect=[first, failure]):
            self.assertEqual(usage.usage_snapshot("agy")["windows"][0]["remaining"], 50)
        self.assertEqual(redraw()[0]["remaining"], 50)

        # Another account's quota is withdrawn even when its replacement cannot be read.
        with mock.patch.object(usage.subprocess, "run", side_effect=[second, failure]):
            self.assertEqual(usage.usage_snapshot("agy")["windows"], [])
        self.assertEqual(redraw(), [])

        with mock.patch.object(usage.subprocess, "run", side_effect=[second, self.quota_result(), second]):
            self.assertTrue(usage.usage_snapshot("agy")["fresh"])
        logout = subprocess.CompletedProcess([], 1, b"Sign in first.", b"")
        with mock.patch.object(usage.subprocess, "run", side_effect=[logout]):
            self.assertIn("Sign in", usage.usage_snapshot("agy")["error"])
        self.assertEqual(redraw(), [])

    def test_keyring_quota_requires_verification_and_is_withdrawn_on_a_login_change(self):
        """Only redraws may trust the last login, and only until a lookup detects a switch or logout."""
        self.token.unlink()
        first, second = self.native_account("first"), self.native_account("second")
        signed_out = subprocess.CompletedProcess([], 1, "", "Sign in first.")
        switching = [first, self.quota_result(), second, second, self.quota_result(), first]
        for event, responses in (("switch", switching), ("logout", [first, signed_out])):
            with self.subTest(event=event):
                with mock.patch.object(subprocess, "run", side_effect=[first, self.quota_result(), first]):
                    self.assertTrue(usage.usage_snapshot("agy")["fresh"])
                with mock.patch.object(agy, "executable", return_value=None):
                    self.assertEqual(usage.usage_snapshot("agy")["windows"], [])
                self.assertTrue(usage.usage_snapshot("agy", _cache_only=True)["windows"])
                with mock.patch.object(subprocess, "run", side_effect=responses):
                    rejected = usage.usage_snapshot("agy", _background=True)
                self.assertFalse(rejected["fresh"])
                self.assertEqual(rejected["windows"], [])
                self.assertEqual(usage.usage_snapshot("agy", _cache_only=True)["windows"], [])

    def test_a_failed_login_check_keeps_the_keyring_quota_for_redraws(self):
        """A timeout is not a logout. Dropping the quota would bring back dashes after one slow check."""
        self.token.unlink()
        first, timeout = self.native_account("first"), subprocess.TimeoutExpired("agy", 5)
        killed, missing = (subprocess.CompletedProcess([], code, b"", b"") for code in (-9, 127))
        for responses in ([timeout], [killed], [missing], [first, self.quota_result(), timeout]):
            with self.subTest(responses=responses):
                with mock.patch.object(subprocess, "run", side_effect=[first, self.quota_result(), first]):
                    self.assertTrue(usage.usage_snapshot("agy", no_cache=True)["fresh"])
                with mock.patch.object(subprocess, "run", side_effect=responses):
                    failed = usage.usage_snapshot("agy", _background=True)
                self.assertFalse(failed["fresh"])
                self.assertIn("Cannot check the Antigravity login", failed["error"])
                self.assertTrue(usage.usage_snapshot("agy", _cache_only=True)["windows"])

    def test_redraw_requests_a_background_lookup_at_most_every_five_minutes(self):
        """Each lookup starts the Antigravity CLI, so redraws show the cache between spaced refreshes."""
        with (mock.patch.object(usage.time, "time", return_value=1000),
              mock.patch.object(usage.subprocess, "run", return_value=self.quota_result())):
            usage.usage_snapshot("agy")
        with mock.patch.object(usage.subprocess, "run", side_effect=AssertionError("redraw queried provider")):
            for now, refresh, text in ((1061, False, "50/— · 8m/—"), (1299, False, "50/— · 5m/—"),
                                       (1300, True, "50/— · 5m/—"), (1601, True, "")):
                with self.subTest(now=now), mock.patch.object(usage.time, "time", return_value=now):
                    snapshot = usage.usage_snapshot("agy", _cache_only=True)
                    self.assertEqual("refresh_cache" in snapshot, refresh)
                    self.assertEqual(usage.format_snapshot(snapshot),
                                     f"Gemini {text}" if text else usage.PLACEHOLDER_USAGE)
        with (mock.patch.object(usage.time, "time", return_value=1300),
              mock.patch.object(usage.subprocess, "run", return_value=self.quota_result()) as run):
            self.assertEqual(usage.usage_snapshot("agy", _background=True)["source"], "live")
            run.assert_called_once()

    def test_live_usage_probes_require_a_grant_for_inherited_provider_keys_in_boxes(self):
        """OAuth quota probes preserve credential grants and avoid inheriting a Gemini backend."""
        self.token.unlink()
        key, token, gemini = "ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "GEMINI_API_KEY"
        inherited = {key: "parent-key", token: "parent-token", gemini: "parent-gemini",
                     agy.API_URL_ENV: "https://wrong.example"}
        account = subprocess.CompletedProcess([], 0, b"Signed in as agy@example.invalid (Google OAuth).\n", b"")
        for case, bundled, forward, rendered, saved, overrides, expected in (
            ("isolated by default", True, [], (), {}, {}, {}),
            ("saved forwarding", True, [key, gemini], (), {}, {}, {key: "parent-key"}),
            ("rendered forwarding", True, [], (token, gemini), {}, {}, {token: "parent-token"}),
            ("explicit assignments", True, [], (), {key: "saved-key", token: "saved-token", gemini: "saved-gemini"},
             {"AGENT_BOX_ENV_GEMINI_API_KEY": "override-gemini"},
             {key: "saved-key", token: "saved-token"}),
            ("native host", False, [], (), {}, {}, {key: "parent-key", token: "parent-token"}),
        ):
            config = Config()
            config._agy_state_mounted = True
            config._env_forward = rendered
            config.box.env.forward = forward
            config.box.env.set = saved
            with (self.subTest(case=case),
                  mock.patch.dict(os.environ, inherited | overrides),
                  mock.patch.object(runtime, "runtime_config_base", return_value=config),
                  mock.patch.object(agy, "in_managed_workspace", return_value=bundled),
                  mock.patch.object(agy, "state_mounted", return_value=True),
                  mock.patch.object(usage.subprocess, "run", side_effect=[account, self.quota_result(), account]) as run):
                self.assertEqual(usage.usage_snapshot("agy", no_cache=True)["source"], "live")
                self.assertEqual([call.args[0][1:] for call in run.call_args_list],
                                 [["login", "--status"], ["usage", "--json"], ["login", "--status"]])
                for call in run.call_args_list:
                    env = call.kwargs["env"]
                    self.assertEqual({name: env[name] for name in inherited.keys() & env.keys()}, expected)
                self.assertEqual({name: os.environ[name] for name in inherited}, inherited)

    def test_subscription_usage_rejects_api_key_billing_without_running_agy(self):
        """A usable Gemini key does not give access to an Antigravity subscription quota."""
        settings = paths.agy_settings_path()
        settings.parent.mkdir(parents=True, exist_ok=True)
        settings.write_text('{"modelProvider": "gemini"}')
        with (mock.patch.dict(os.environ, {"GEMINI_API_KEY": "fixture"}),
              mock.patch.object(usage.subprocess, "run", side_effect=AssertionError("queried provider"))):
            self.assertIn("API-key billing has no Antigravity subscription quota", usage.usage_snapshot("agy")["error"])

    def test_box_subscription_billing_uses_only_the_forwarded_gemini_key(self):
        """Explicit Gemini billing without a granted key cannot use cached or live OAuth quota."""
        settings = paths.agy_settings_path()
        config = Config()
        config._agy_state_mounted = True
        with (mock.patch.dict(os.environ, {"GEMINI_API_KEY": "fixture"}),
              mock.patch.object(runtime, "runtime_config_base", return_value=config),
              mock.patch.object(agy, "in_managed_workspace", return_value=True),
              mock.patch.object(agy, "state_mounted", return_value=True),
              mock.patch.object(usage.subprocess, "run", return_value=self.quota_result()) as run):
            self.assertEqual(usage.usage_snapshot("agy")["source"], "live")
            self.assertNotIn("GEMINI_API_KEY", run.call_args.kwargs["env"])
            self.assertEqual(usage.usage_snapshot("agy", allow_refresh=False)["source"], "cache")
            settings.write_text('{"modelProvider": "gemini"}')
            for allow_refresh in (True, False):
                snapshot = usage.usage_snapshot("agy", allow_refresh=allow_refresh)
                self.assertEqual(snapshot["windows"], [])
                self.assertIn("requires GEMINI_API_KEY", snapshot["error"])
            config._env_forward = ("GEMINI_API_KEY",)
            self.assertIn("API-key billing", usage.usage_snapshot("agy")["error"])
            run.assert_called_once()

    def test_named_connection_cannot_supply_the_native_usage_key(self):
        """The key on a named session cannot satisfy the built-in Gemini billing selection."""
        paths.agy_settings_path().write_text('{"modelProvider": "gemini"}')
        config = agy_config()

        def builtin_snapshot(environment, provider, no_cache, allow_refresh):
            self.assertNotIn(external_launch.BASELINE_ENV, environment)
            with mock.patch.dict(os.environ, environment, clear=True):
                return usage.usage_snapshot(provider, no_cache, allow_refresh=allow_refresh)

        with (mock.patch.object(usage, "_builtin_snapshot", side_effect=builtin_snapshot) as read_original,
              mock.patch.object(usage.subprocess, "run", side_effect=AssertionError("queried provider"))):
            for original, error in (
                ({}, "requires GEMINI_API_KEY"),
                ({agy.API_KEY_ENV: "built-in-key"}, "has no Antigravity subscription quota"),
            ):
                with self.subTest(native_key_present=agy.API_KEY_ENV in original):
                    _, named_env = external_launch.prepare(["agy"], "lab", "agy", config, self.root, original)
                    self.assertEqual(named_env[agy.API_KEY_ENV], config.agents.external_apis["lab"].api_key)
                    with mock.patch.dict(os.environ, named_env, clear=True):
                        self.assertIn(error, usage.usage_snapshot("agy")["error"])
                    self.assertEqual(read_original.call_args.args[0], original)

    def test_box_usage_preserves_explicit_gemini_assignments_across_session_snapshots(self):
        """Native API-key billing must remain visible to usage after the launch overlay is discarded."""
        gemini, forwarded = "GEMINI_API_KEY", "ANTHROPIC_AUTH_TOKEN"
        paths.agy_settings_path().write_text('{"modelProvider": "gemini"}')
        saved = Config()
        saved.box.env.forward = [forwarded]
        saved.box.env.set = {gemini: "fixture-saved-key", "ANTHROPIC_API_KEY": "fixture-anthropic-key",
                             "UNRELATED_FIXTURE_SECRET": "fixture-private-value"}
        config_module.save_config(saved)
        binding = self.root / ".agent-box.json"
        project_config.save(binding, {"box": {"persistent_cache": True}})
        workspace = runtime.workspace_runtime_state(Workspace(self.root, self.root))
        with (mock.patch.object(project_config, "project_path", return_value=binding),
              mock.patch.object(personal_config, "current", return_value=({}, [])),
              mock.patch.object(runtime, "POLICY_RUNTIME_DIR", self.root / "policy"),
              mock.patch.object(agy, "state_mounted", return_value=True),
              mock.patch.object(usage.subprocess, "run", side_effect=AssertionError("queried provider"))):
            for prefix, flags, expected in (
                ({}, [], "fixture-saved-key"),
                ({f"AGENT_BOX_ENV_{gemini}": "fixture-overlay-key"}, [], "fixture-overlay-key"),
                ({f"AGENT_BOX_ENV_{gemini}": "fixture-overlay-key"},
                 ["--env", f"{gemini}=fixture-flag-key"], "fixture-flag-key"),
            ):
                with self.subTest(key_source=expected), mock.patch.dict(os.environ, {forwarded: "fixture-forwarded", **prefix}):
                    options, _ = launch_options.parse(flags)
                    config = runtime.launch_config(options)
                    self.assertTrue(config.box.persistent_cache)
                    self.assertFalse(config._project_base.box.persistent_cache)
                    config._agy_state_mounted = True
                    assignments, inherited = runtime.invocation_env(config, "agy")
                    child_env = {}
                    for item in assignments:
                        name, separator, value = item.partition("=")
                        child_env[name] = value if separator else inherited[name]
                    self.assertEqual(child_env[gemini], expected)
                    snapshot = runtime.session_runtime(config, runtime_state=workspace)
                    with (mock.patch.dict(os.environ, child_env, clear=True),
                          mock.patch.object(runtime, "inside_box", return_value=True),
                          mock.patch.object(runtime, "KEEPER_PATH", runtime.PACKAGE_ROOT / "keeper.sh")):
                        os.environ["AGENT_BOX_RUNTIME_CONFIG"] = str(snapshot)
                        nested = runtime.session_runtime(runtime.launch_config(), container=False)
                        for path in (snapshot, nested):
                            os.environ["AGENT_BOX_RUNTIME_CONFIG"] = str(path)
                            with contextlib.redirect_stdout(io.StringIO()) as out:
                                cli.usage_command(["agy", "--json"])
                            self.assertEqual(json.loads(out.getvalue())["error"],
                                             "agy: API-key billing has no Antigravity subscription quota")
                            contents = path.read_text()
                            rendered = json.loads(contents)
                            self.assertNotIn("env", rendered["box"])
                            self.assertCountEqual(rendered["env_forward"], [forwarded, *saved.box.env.set])
                            for value in (*saved.box.env.set.values(), expected, "fixture-forwarded"):
                                self.assertNotIn(value, contents)
                            loaded = runtime.runtime_config_base()
                            self.assertEqual(loaded.box.env.forward, [])
                            self.assertEqual(loaded.box.env.set, {})

    def test_live_usage_and_recovery_status_select_the_same_executable_as_launch(self):
        """A child PATH overlay cannot choose the CLI that supplies quota or OAuth identity."""
        self.token.unlink()
        host_bin, overlay_bin = self.root / "host-bin", self.root / "overlay-bin"
        for directory in (host_bin, overlay_bin):
            directory.mkdir()
            (directory / "agy").touch(mode=0o700)
        config = Config()
        config.box.env.set["PATH"] = str(overlay_bin)
        config._agy_state_mounted = True
        keeper = self.root / "keeper"
        keeper.touch()
        account = subprocess.CompletedProcess([], 0, b"Signed in as agy@example.invalid (Google OAuth).\n", b"")
        for bundled, executable in ((False, str(host_bin / "agy")), (True, agy.BINARY)):
            with (self.subTest(bundled=bundled),
                  mock.patch.dict(os.environ, {"PATH": str(host_bin)}),
                  mock.patch.object(runtime, "runtime_config_base", return_value=config),
                  mock.patch.object(runtime, "inside_box", return_value=bundled),
                  mock.patch.object(runtime, "KEEPER_PATH", keeper),
                  mock.patch.object(agy, "state_mounted", return_value=True),
                  mock.patch.object(agy, "executable", wraps=self.resolver) as resolve,
                  mock.patch.object(usage.subprocess, "run", side_effect=[
                      account, self.quota_result(), account, account,
                  ]) as run):
                self.assertFalse(usage.usage_snapshot("agy", allow_refresh=False)["fresh"])
                resolve.assert_not_called()
                run.assert_not_called()
                self.assertTrue(usage.usage_snapshot("agy")["fresh"])
                self.assertTrue(herdr.agy_native_account(paths.CONTAINER_AGY_ROOT, config.box.env.set, {}))
                self.assertEqual([call.args[0] for call in run.call_args_list], [
                    [executable, "login", "--status"], [executable, "usage", "--json"],
                    [executable, "login", "--status"], [executable, "login", "--status"],
                ])
                for call in run.call_args_list[:3]:
                    self.assertEqual(call.kwargs["env"]["PATH"], str(host_bin))
        with (mock.patch.dict(os.environ, {"PATH": str(overlay_bin)}),
              mock.patch.object(usage.subprocess, "run", return_value=account) as run):
            environment = os.environ | {herdr.AGY_EXECUTABLE_ENV: str(host_bin / "agy")}
            self.assertTrue(herdr.agy_native_account(paths.CONTAINER_AGY_ROOT, environment, {}))
            self.assertEqual(run.call_args.args[0], [str(host_bin / "agy"), "login", "--status"])

    def test_usage_resolves_proxy_only_for_live_queries(self):
        """The live lookup uses the saved proxy or a shell's rendered proxy handoff."""
        config = Config()
        config.agents.proxy.enabled = True
        config.agents.proxy.url = "http://proxy.invalid:3128"
        config.agents.proxy.username = "fixture"
        config.agents.proxy.password = "secret"
        handoff = self.root / "proxy.json"
        handoff.write_text(json.dumps(config.agents.proxy.environment()))
        for boxed in (False, True):
            config.agents.proxy.enabled = not boxed
            env = {"HOME": "/ignored", **({AGENT_PROXY_FILE: str(handoff)} if boxed else {})}
            with (self.subTest(boxed=boxed),
                  mock.patch.object(runtime, "runtime_config_base", return_value=config),
                  mock.patch.dict(os.environ, env),
                  mock.patch.object(usage.subprocess, "run", return_value=self.quota_result()) as run):
                self.assertFalse(usage.usage_snapshot("agy", no_cache=True, allow_refresh=False)["fresh"])
                run.assert_not_called()
                data = usage.usage_snapshot("agy", no_cache=True)
                self.assertEqual(data["source"], "live")
                self.assertNotIn("secret", json.dumps(data))
                self.assertEqual(run.call_args.kwargs["env"]["HOME"], str(paths.HOST_HOME))
                self.assertEqual(run.call_args.kwargs["env"]["HTTPS_PROXY"], "http://fixture:secret@proxy.invalid:3128")

    def test_quota_and_oauth_status_share_allowed_transport(self):
        """Quota and both identity reads use the same trust roots and winning proxy settings."""
        self.token.unlink()
        config = Config()
        config.box.env.set = {"SSL_CERT_FILE": "saved.pem", "NODE_EXTRA_CA_CERTS": "trust/node.pem",
                              "HTTPS_PROXY": "http://saved.example:3128", "FIXTURE_SECRET": "unrelated"}
        config.agents.proxy.enabled = True
        config.agents.proxy.url = "http://agent.example:3128"
        overrides = {"AGENT_BOX_ENV_SSL_CERT_FILE": "prefix.pem", "AGENT_BOX_ENV_HTTPS_PROXY": "http://prefix.example",
                     "AGENT_BOX_ENV_ALL_PROXY": "socks5://tunnel.example:1080", "AGENT_BOX_ENV_HOME": "/wrong"}
        account = subprocess.CompletedProcess([], 0, b"Signed in as agy@example.invalid (Google OAuth).\n", b"")
        with (mock.patch.dict(os.environ, overrides),
              mock.patch.object(runtime, "runtime_config_base", return_value=config),
              mock.patch.object(usage.subprocess, "run", side_effect=[account, self.quota_result(), account]) as run):
            self.assertTrue(usage.usage_snapshot("agy", no_cache=True)["fresh"])
            self.assertEqual([call.args[0][1] for call in run.call_args_list], ["login", "usage", "login"])
            for call in run.call_args_list:
                child = call.kwargs["env"]
                self.assertEqual(child["SSL_CERT_FILE"], str(Path.cwd() / "prefix.pem"))
                self.assertEqual(child["NODE_EXTRA_CA_CERTS"], str(Path.cwd() / "trust/node.pem"))
                self.assertEqual(child["HTTPS_PROXY"], "http://agent.example:3128")
                self.assertEqual(child["ALL_PROXY"], "socks5://tunnel.example:1080")
                self.assertEqual(child["HOME"], str(paths.HOST_HOME))
                self.assertEqual(child["AGY_CLI_DISABLE_AUTO_UPDATE"], "1")
                self.assertTrue(({"FIXTURE_SECRET"} | overrides.keys()).isdisjoint(child))
            self.assertNotIn("SSL_CERT_FILE", os.environ)
