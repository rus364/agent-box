"""MiniMax subscription observations must follow the selected native login."""
import base64
import contextlib
import hashlib
import io
import json
import os
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from agent_box import cli, herdr, mcode_account, mcode_bridge, paths, usage, usage_process, usage_refresh
from agent_box.usage_config import Layout
from agent_box.errors import SharedFileConflict
from run_suite import isolated_environment


class MiniMaxUsageTests(unittest.TestCase):
    def setUp(self):
        stack = self.enterContext(contextlib.ExitStack())
        self.root = Path(stack.enter_context(tempfile.TemporaryDirectory()))
        stack.enter_context(mock.patch("agent_box.runtime.inside_box", return_value=False))
        self.cache = self.root / "cache"
        stack.enter_context(mock.patch.object(usage, "XDG_CACHE_HOME", self.cache))
        stack.enter_context(mock.patch.object(paths, "HOST_HOME", self.root))
        stack.enter_context(mock.patch.object(paths, "MCODE_PROFILES_HOME", self.root))
        stack.enter_context(mock.patch.dict(os.environ, {"HOME": str(self.root), "MINIMAX_PROFILE": "work"}, clear=True))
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
        record = dict(fields, schemaVersion=1, accessToken="private", refreshToken="fixture-refresh",
                      loginEpoch=epoch, tokenType="Bearer")
        (auth / "auth-state.json").write_text(json.dumps(state))
        path = auth / "auth.json"
        path.write_text(json.dumps({"schemaVersion": 1, "records": {key: record}}))
        path.chmod(0o600)
        return path

    def expired(self):
        directory = self.root / ".minimax-work"
        path = self.login(directory)
        for file in (path, path.with_name("auth-state.json")):
            data = json.loads(file.read_text())
            record = next(iter(data["records"].values())) if file == path else data
            record["expiresAtMs"] = self.now - 1
            file.write_text(json.dumps(data))
        return directory

    def test_a_stopped_command_reaps_a_parallel_login_renewal(self):
        """A renewal left running after Ctrl-C or a shell timeout could still replace the account's credentials."""
        from agent_box.config import Config, save_config
        from agent_box.external_launch import BASELINE_ENV

        env = isolated_environment(self.root)
        env["MINIMAX_DATA_DIR"] = str(self.expired())
        save_config(Config(usage={"enabled": ["codex", "mcode"]}), self.root / "config/config.json")
        baseline = self.root / "baseline.json"
        baseline.write_text("{}")
        executable = self.root / "bin/mcode"
        executable.parent.mkdir()
        executable.write_text(f"""#!{sys.executable}
import os, signal, time
from pathlib import Path
Path(__file__).with_suffix(".pid").write_text(str(os.getpid()))
os.kill(int(os.environ["USAGE_TEST_PID"]), int(os.environ["USAGE_TEST_SIGNAL"]))
time.sleep(30)
""")
        executable.chmod(0o700)
        # The isolated snapshot starts a fresh interpreter. Both launches
        # must select the fixture on PATH even inside a managed workspace.
        launcher = self.root / paths.HOST_LAUNCHER.name
        launcher.write_text(f"""
import os, signal, sys
from pathlib import Path
sys.path.insert(0, {str(paths.PACKAGE_ROOT.parent)!r})
import agent_box
from agent_box import cli, paths, runtime
agent_box.__path__.insert(0, os.getcwd())
runtime.inside_box = lambda: False
paths.HOST_HOME = Path.cwd()
signal.signal(signal.SIGINT, signal.default_int_handler)
signal.signal(signal.SIGTERM, signal.SIG_DFL)
os.environ.setdefault("USAGE_TEST_PID", str(os.getpid()))
cli.main()
""")
        record = executable.with_suffix(".pid")
        named = {BASELINE_ENV: str(baseline)}
        for args, extra, stop in ((["all", "--json"], {}, signal.SIGINT), (["all", "--json"], named, signal.SIGINT),
                                  (["all", "--json"], named, signal.SIGTERM), (["--panel"], named, signal.SIGTERM)):
            with self.subTest(args=args, environment=extra, signal=stop):
                record.unlink(missing_ok=True)
                try:
                    result = subprocess.run([sys.executable, launcher, "usage", *args], cwd=self.root,
                                            env=env | extra | {"USAGE_TEST_SIGNAL": str(int(stop))},
                                            capture_output=True, timeout=10)
                    self.assertEqual(result.returncode, 128 + stop, result.stderr)
                    with self.assertRaises(ProcessLookupError):
                        os.kill(int(record.read_text()), 0)
                except BaseException:
                    if record.exists():
                        with contextlib.suppress(ProcessLookupError):
                            os.kill(int(record.read_text()), signal.SIGKILL)
                    raise

    def test_explicit_usage_renews_the_selected_profile_before_fetching_quota(self):
        """A native refresh can replace the login, so only the revalidated token may reach the quota service."""
        for args in (["mcode"], ["mcode", "--json", "--no-cache"], [], ["all", "--json"]):
            directory = self.expired()
            for cached in self.cache.rglob("*.json"):
                cached.unlink()

            def renew(command, *, env, **kwargs):
                self.assertEqual(command, ["mcode", "provider", "list", "--json"])
                self.assertEqual(env["MINIMAX_DATA_DIR"], str(directory))
                self.assertEqual(env["MAVIS_REGION"], "en")
                self.assertNotIn("MINIMAX_PROFILE", env)
                self.assertEqual(kwargs["stdin"], subprocess.DEVNULL)
                self.assertEqual(kwargs["stdout"], subprocess.DEVNULL)
                self.assertEqual(kwargs["stderr"], subprocess.DEVNULL)
                path = self.login(directory)
                path.write_text(path.read_text().replace("private", "renewed"))
                return subprocess.CompletedProcess(command, 0)

            self.http.reset_mock()
            with (self.subTest(args=args), contextlib.redirect_stdout(io.StringIO()) as output,
                  mock.patch.object(usage, "configured_usage_layout", return_value=Layout({"enabled": ["mcode"]})),
                  mock.patch.object(usage_process, "run", side_effect=renew) as run):
                cli.usage_command(args)
                run.assert_called_once()
                self.assertNotIn("renewed", output.getvalue())
                if not args:
                    self.assertIn(f"\x1b[{usage.MCODE_COLOR}m20/72", output.getvalue())
                self.http.assert_called_once()
                self.assertEqual(self.http.call_args.kwargs["headers"]["Authorization"], "Bearer renewed")

    def test_named_session_renewal_and_quota_use_builtin_account_and_transport(self):
        """Explicit renewal and the quota read must use the same proxy and trust roots."""
        from agent_box import runtime
        from agent_box.config import Config
        from agent_box.external_launch import BASELINE_ENV

        directory = self.expired()
        baseline = self.root / "baseline.json"
        baseline.write_text(json.dumps({"MINIMAX_PROFILE": "work"}))
        config = Config()
        config.agents.proxy.enabled = True
        config.agents.proxy.url = "http://agent.example:3128"
        config.box.env.set = {"SSL_CERT_FILE": "trust/ca.pem"}
        renewed = []

        def assert_transport(env):
            self.assertEqual(env["HTTPS_PROXY"], config.agents.proxy.url)
            self.assertEqual(env["SSL_CERT_FILE"], str(Path.cwd() / "trust/ca.pem"))
            self.assertNotIn(BASELINE_ENV, env)
            self.assertNotIn("MINIMAX_API_KEY", env)

        def run(command, *, env, input=None, **kwargs):
            if input is None:
                assert_transport(env)
                self.assertEqual(env["MINIMAX_DATA_DIR"], str(directory))
                renewed.append(command)
                self.login(directory)
                return subprocess.CompletedProcess(command, 0)
            with mock.patch.dict(os.environ, env, clear=True):
                result = usage.usage_snapshot(**json.loads(input))
            return subprocess.CompletedProcess(command, 0, json.dumps(result))

        def quota(*args, **kwargs):
            assert_transport(os.environ)
            return {"model_remains": [self.row]}

        with (mock.patch.dict(os.environ, {BASELINE_ENV: str(baseline), "MINIMAX_PROFILE": "named",
                                          "MINIMAX_API_KEY": "named-fixture"}),
              mock.patch.object(runtime, "runtime_config_base", return_value=config),
              mock.patch.object(usage_process, "run", side_effect=run),
              mock.patch.object(self.http, "side_effect", quota),
              contextlib.redirect_stdout(io.StringIO()) as output):
            cli.usage_command(["mcode", "--no-cache", "--json"])
            self.assertEqual(json.loads(output.getvalue())["source"], "live")
        self.assertEqual(renewed, [["mcode", "provider", "list", "--json"]])
        self.http.assert_called_once()

    def test_only_an_expired_consistent_login_can_start_native_renewal(self):
        """Redraws, reserve checks and signed-out profiles must never start an interactive sign-in."""
        directory = self.expired()
        with (mock.patch.object(usage_process, "run") as run,
              mock.patch.object(usage, "configured_usage_layout", return_value=Layout({"enabled": ["mcode"]}))):
            usage.usage_segments({})
            self.assertFalse(usage.usage_snapshot("mcode", no_cache=True)["fresh"])
            self.login(directory, status="signed_out")
            self.assertFalse(usage.usage_snapshot("mcode", allow_refresh=True)["fresh"])
            self.login(directory, expiresAtMs=self.now - 1)
            self.assertFalse(usage.usage_snapshot("mcode", allow_refresh=True)["fresh"])
            run.assert_not_called()
        self.http.assert_not_called()

    def test_unsuccessful_renewal_or_account_switch_never_reports_a_new_quota(self):
        """A successful provider listing alone does not prove the expired account recovered."""
        def switched(command, **kwargs):
            self.login(self.root / ".minimax-work", epoch="other")
            return subprocess.CompletedProcess(command, 0)

        for effect in (None, FileNotFoundError(), subprocess.TimeoutExpired("mcode", 10), switched):
            self.expired()
            with self.subTest(effect=effect), mock.patch.object(usage_process, "run", side_effect=effect) as run:
                result = usage.usage_snapshot("mcode", allow_refresh=True)
                self.assertFalse(result["fresh"])
                self.assertTrue(result["error"])
                run.assert_called_once()
        self.http.assert_not_called()

    def test_sparse_desktop_path_and_timeout_have_distinct_renewal_guidance(self):
        """The panel has no warm quota cache and does not share the login shell's installer PATH."""
        for failure, advice in ((FileNotFoundError(), "desktop launcher's PATH"),
                                (subprocess.TimeoutExpired("mcode", 10), "at least 15 seconds")):
            with (self.subTest(failure=failure), mock.patch.dict(os.environ, {"PATH": "/usr/bin:/bin"}),
                  mock.patch.object(usage_process, "run", side_effect=failure) as run):
                self.expired()
                result = usage.usage_snapshot("mcode", no_cache=True, allow_refresh=True)
                self.assertFalse(result["fresh"])
                self.assertIn(advice, result["error"])
                self.assertEqual(run.call_args.kwargs["timeout"], 10)
        with (mock.patch.object(usage_process, "run", side_effect=FileNotFoundError()),
              contextlib.redirect_stdout(io.StringIO()) as stdout, contextlib.redirect_stderr(io.StringIO()) as stderr):
            cli.usage_command(["mcode"])
        self.assertEqual(stdout.getvalue().strip(), usage.PLACEHOLDER_USAGE)
        self.assertIn("desktop launcher's PATH", stderr.getvalue())
        self.http.assert_not_called()

    def test_panel_preserves_other_quotas_on_cold_minimax_renewal_failure(self):
        """A sparse launcher PATH or renewal timeout needs actionable stderr and a usable panel."""
        from agent_box import statusline
        from agent_box.config import Config

        blocks = Layout({"enabled": ["codex", "mcode"]})
        launcher_path = str(self.root / "bin")
        self.expired()
        with (mock.patch.dict(os.environ, {"PATH": launcher_path, "NO_COLOR": "1"}),
              mock.patch("agent_box.runtime.runtime_config_base", return_value=Config()),
              mock.patch.object(usage, "configured_usage_layout", return_value=blocks),
              mock.patch.object(usage, "codex_usage", return_value="Codex fixture"),
              mock.patch.object(statusline, "format_prompt", return_value="prompt")):
            for failure, advice in ((FileNotFoundError(), "desktop launcher's PATH"),
                                    (subprocess.TimeoutExpired("mcode", 10), "at least 15 seconds")):
                with (self.subTest(failure=failure), mock.patch.object(usage_process, "run", side_effect=failure) as run,
                      contextlib.redirect_stdout(io.StringIO()) as out, contextlib.redirect_stderr(io.StringIO()) as err):
                    cli.usage_command(["--panel"])
                    self.assertEqual(out.getvalue().strip(), f"Codex fixture │ {usage.PLACEHOLDER_USAGE}")
                    self.assertIn(advice, err.getvalue())
                    self.assertEqual(run.call_args.kwargs["env"]["PATH"], launcher_path)
                    self.assertEqual(run.call_args.kwargs["timeout"], 10)
                    run.reset_mock()
                    with (mock.patch("agent_box.usage_refresh.start") as refresh,
                          mock.patch.object(usage, "XDG_CACHE_HOME", self.root / "cold-cache")):
                        empty = usage.PLACEHOLDER_USAGE
                        self.assertEqual(statusline.render("{}"), f"prompt │ {empty} │ {empty}")
                        self.assertEqual([call.args[0] for call in refresh.call_args_list], ["codex"])
                    run.assert_not_called()
        self.http.assert_not_called()
        self.assertFalse(self.cache.exists())

    def test_redraw_shows_cached_limits_of_an_expired_login_without_asking_for_a_refresh(self):
        """Access tokens expire during a pause, but the weekly limit does not. Redraws may not renew either."""
        from agent_box.config import Config

        with (mock.patch("agent_box.runtime.runtime_config_base", return_value=Config()),
              mock.patch.object(usage_process, "run", side_effect=AssertionError("started mcode"))):
            self.assertTrue(usage.usage_snapshot("mcode")["fresh"])
            self.expired()
            with mock.patch.object(usage.time, "time", return_value=self.now / 1000 + 3700):
                snapshot = usage.usage_snapshot("mcode", _cache_only=True)
                self.assertNotIn("refresh_cache", snapshot)
                self.assertTrue(usage.format_snapshot(snapshot).startswith("~—/72 · "))
                self.assertEqual(usage.usage_snapshot("mcode", no_cache=True)["windows"], [])
            self.login(self.root / ".minimax-work", epoch="second")
            self.assertEqual(usage.usage_snapshot("mcode", _cache_only=True)["windows"], [])

    def test_panel_allows_minimax_renewal_slower_than_custom_timeout(self):
        """A cold panel read must give native renewal more than the custom command's five seconds."""
        from agent_box.config import Config

        directory = self.expired()
        elapsed = 6

        def renew(command, *, timeout, **kwargs):
            if timeout < elapsed:
                raise subprocess.TimeoutExpired(command, timeout)
            self.assertEqual(command, ["mcode", "provider", "list", "--json"])
            self.login(directory)
            return subprocess.CompletedProcess(command, 0)

        blocks = Layout({"enabled": ["codex", "mcode"]})
        with (mock.patch.dict(os.environ, {"NO_COLOR": "1"}),
              mock.patch("agent_box.runtime.runtime_config_base", return_value=Config()),
              mock.patch.object(usage, "configured_usage_layout", return_value=blocks),
              mock.patch.object(usage, "codex_usage", return_value="Codex fixture"),
              mock.patch.object(usage_process, "run", side_effect=renew) as run,
              contextlib.redirect_stdout(io.StringIO()) as out, contextlib.redirect_stderr(io.StringIO()) as err):
            cli.usage_command(["--panel"])
            self.assertTrue(out.getvalue().startswith("Codex fixture │ 20/72 · "))
            self.assertEqual(err.getvalue(), "")
            run.assert_called_once()
        self.http.assert_called_once()

    def test_active_native_api_key_cannot_consume_a_stale_subscription_reserve(self):
        """A valid OAuth login can remain on disk while key billing is active."""
        (self.root / ".minimax-work/config.yaml").write_text(
            'minimaxModelSource: minimax_api_key\nminimax_api:\n  apiKey: fixture\n')
        result = usage.usage_snapshot("mcode")
        self.assertEqual(result["windows"], [])
        self.assertIn("API-key", result["error"])
        self.http.assert_not_called()

    def test_usage_selects_the_same_saved_account_as_host_launch(self):
        """Misreporting quota from a sibling login can redirect a workflow to the wrong account."""
        from agent_box.config import Config
        config = Config()
        config.box.env.set = {"MINIMAX_DATA_DIR": str(self.root / "configured")}
        self.login(self.root / "configured", region="cn")
        with mock.patch("agent_box.runtime.runtime_config_base", return_value=config):
            self.assertTrue(usage.usage_snapshot("mcode")["fresh"])
        self.assertTrue(self.http.call_args.args[0].startswith("https://www.minimaxi.com/"))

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

    def test_atomic_cache_replacement_cannot_rejuvenate_an_expired_observation(self):
        """A concurrent refresh must not pair old windows with a replacement file's timestamp."""
        usage.usage_snapshot("mcode")
        cache, = self.cache.rglob("*.json")
        os.utime(cache, (1, 1))
        load = json.load

        def replace_after_read(stream):
            data = load(stream)
            if Path(stream.name) == cache:
                usage.atomic_write_json(cache, data, 0o600)
            return data

        self.http.side_effect = OSError("offline")
        with mock.patch.object(json, "load", side_effect=replace_after_read):
            report = usage.usage_snapshot("mcode")
        self.assertFalse(report["fresh"])
        self.assertEqual(report["observed_at"], 1)

    def test_one_expired_window_cannot_hide_the_other_reserve_from_routing(self):
        """Routing must retain a low active window even if a subsequent refresh fails."""
        from agent_box import routing
        from agent_box.config import WorkflowConfig, model_entry
        policy = WorkflowConfig()
        policy.scout.models = [model_entry(dict(provider="mcode", model="minimax/MiniMax-M4")),
                               model_entry(dict(provider="codex", model="fallback"))]
        for expired, display in (("end_time", "—/1"), ("weekly_end_time", "1/—")):
            with self.subTest(expired=expired):
                self.http.return_value = {"model_remains": [{**self.row, expired: self.now - 1,
                    "current_weekly_remaining_percent": 1, "current_interval_remaining_percent": 1}]}
                live = usage.usage_snapshot("mcode", no_cache=True)
                self.assertEqual([w["remaining"] for w in live["windows"]], [1])
                with mock.patch.object(usage, "http_json", side_effect=OSError("offline")) as request:
                    cached = usage.usage_snapshot("mcode")
                    request.assert_called_once()
                self.assertFalse(cached["fresh"])
                for snapshot in (live, cached):
                    selected = routing.select(policy, "scout", None, {"mcode": snapshot})
                    self.assertEqual(selected["provider"], "codex")
                    self.assertTrue(usage.format_snapshot(snapshot).startswith(display))

    def test_either_reset_invalidates_a_recent_cache_and_failed_refresh_stays_stale(self):
        """The five-hour and weekly windows can reset independently before the cache TTL."""
        for field, stale_display in (("end_time", "—/72"), ("weekly_end_time", "20/—")):
            with self.subTest(field=field), mock.patch.object(time, "time") as clock:
                clock.return_value = self.now / 1000
                self.http.reset_mock()
                self.http.return_value = {"model_remains": [{**self.row, field: self.now + 10000}]}
                initial = usage.usage_snapshot("mcode", no_cache=True)
                clock.return_value += 9
                self.assertEqual(usage.usage_snapshot("mcode")["source"], "cache")
                self.http.assert_called_once()
                clock.return_value = (self.now + 10000) / 1000
                cache, = self.cache.rglob("*.json")
                with mock.patch.object(usage_refresh, "start") as refresh:
                    partial = usage._statusline_snapshot("mcode")
                self.assertFalse(partial.get("fresh", False))
                self.assertEqual(len(partial["windows"]), 1)
                self.assertTrue(usage.format_snapshot(partial).startswith(stale_display))
                refresh.assert_called_once_with("mcode", cache, environment=None)
                self.http.assert_called_once()

                for failure in (OSError("offline"), RecursionError(), None):
                    self.http.side_effect = failure
                    if failure is None:
                        self.http.return_value = {"model_remains": [{**self.row, "end_time": self.now,
                                                                     "weekly_end_time": self.now}]}
                    stale = usage.usage_snapshot("mcode")
                    self.assertFalse(stale["fresh"])
                    self.assertEqual(stale["source"], "cache")
                    self.assertEqual(stale["windows"], initial["windows"])
                    self.assertTrue(usage.format_snapshot(stale).startswith(stale_display))
                self.http.return_value = {"model_remains": [{**self.row, "current_interval_usage_count": 20,
                                                            "current_weekly_remaining_percent": 98}]}
                with contextlib.redirect_stdout(io.StringIO()) as output:
                    cli.usage_command(["mcode", "--json"])
                renewed = json.loads(output.getvalue())
                self.assertTrue(renewed["fresh"])
                self.assertEqual(renewed["source"], "live")
                self.assertTrue(usage.format_snapshot(renewed).startswith("100/98"))
                self.assertEqual(usage.usage_snapshot("mcode")["source"], "cache")
                self.assertEqual(self.http.call_count, 5)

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

    def test_excessive_login_nesting_preserves_machine_readable_usage(self):
        """A damaged account must leave automation with an unavailable report and no HTTP request."""
        root = self.root / ".minimax-work"
        for relative in ("auth/prod/en/mcode-public/auth.json", "preferences/mcode-region.json"):
            self.login(root)
            (root / relative).write_text("[" * 100000 + "]" * 100000)
            with self.subTest(path=relative), contextlib.redirect_stdout(io.StringIO()) as output:
                cli.usage_command(["mcode", "--json"])
                self.assertFalse(json.loads(output.getvalue())["fresh"])
        self.http.assert_not_called()

    def test_unsupported_or_inconsistent_login_never_sends_a_token(self):
        """A refresh race, logout or moved account must not fall through to a different record."""
        for changes in (dict(generation=2), dict(status="signed_out"), dict(storeKind="keychain"),
                        dict(expiresAtMs=0), dict(buildEnv="test"), dict(schemaVersion=3)):
            with self.subTest(changes=changes):
                self.login(self.root / ".minimax-work", **changes)
                self.assertFalse(usage.usage_snapshot("mcode")["fresh"])
        path = self.login(self.root / ".minimax-work")
        credentials = json.loads(path.read_text())
        del next(iter(credentials["records"].values()))["refreshToken"]
        path.write_text(json.dumps(credentials))
        self.assertFalse(usage.usage_snapshot("mcode")["fresh"])
        self.login(self.root / ".minimax-work")
        (self.root / ".minimax-work").rename(self.root / ".minimax-other")
        os.environ["MINIMAX_PROFILE"] = "other"
        self.assertFalse(usage.usage_snapshot("mcode")["fresh"])
        self.http.assert_not_called()

    def test_pending_refresh_may_finish_after_a_stable_pair_of_reads(self):
        """MiniMax persists refreshing before committing the new credentials and authenticated state."""
        directory = self.root / ".minimax-work"
        session = "mvs_" + "c" * 32
        with mock.patch.object(mcode_account, "session_model", return_value="minimax/model"):
            original = herdr.confirmed_identity("mcode", session, self.root)
            path = self.login(directory)
            updated = json.loads(path.read_bytes())
            next(iter(updated["records"].values()))["generation"] = 2
            path.write_text(json.dumps(updated))
            self.assertIsNone(herdr.confirmed_identity("mcode", session, self.root))
            self.login(directory, status="refreshing", generation=2)
            self.assertIsNone(herdr.confirmed_identity("mcode", session, self.root))
            self.assertFalse(usage.usage_snapshot("mcode")["fresh"])
            self.http.assert_not_called()
            self.login(directory)
            self.assertEqual(herdr.confirmed_identity("mcode", session, self.root), original)

    def test_refresh_between_account_reads_can_confirm_the_next_root_event(self):
        """Two stable reads may span a refresh even when neither file changed while open."""
        directory = self.root / ".minimax-work"
        session = "mvs_" + "a" * 32
        read = mcode_account._document

        def refresh(path):
            doc = read(path)
            if path.name == "auth-state.json" and doc["generation"] == 1:
                self.now += 1000
                self.login(directory)
            return doc

        with (mock.patch.object(mcode_account, "_document", side_effect=refresh),
              mock.patch.object(mcode_account, "session_model", return_value="minimax/model")):
            self.assertIsNone(herdr.confirmed_identity("mcode", session, self.root))
        with mock.patch.object(mcode_account, "session_model", return_value="minimax/model"):
            self.assertTrue(herdr.confirmed_identity("mcode", session, self.root).startswith(session.encode()))
            self.login(directory, generation=2)
            self.assertEqual(herdr.confirmed_identity("mcode", session, self.root), b"!")

    def test_unverified_native_home_cannot_select_a_login(self):
        """A redirected home must not cause a request using the passwd account's credentials."""
        os.environ["HOME"] = "/wrong"
        self.assertFalse(usage.usage_snapshot("mcode")["fresh"])
        self.http.assert_not_called()

    def test_box_uses_only_the_mounted_profile(self):
        """A missing mount cannot select a native host login in a home workspace."""
        with mock.patch("agent_box.runtime.inside_box", return_value=True), \
                mock.patch("agent_box.runtime.KEEPER_PATH", Path(__file__)), \
                mock.patch("agent_box.mcode.profile_mounted", return_value=False) as mounted, \
                mock.patch.object(paths, "MCODE_PROFILES_HOME", self.root / "box"):
            self.assertFalse(usage.usage_snapshot("mcode")["fresh"])
            self.http.assert_not_called()
            mounted.return_value = True
            self.login(self.root / "box/.minimax-work", region="cn")
            self.assertTrue(usage.usage_snapshot("mcode")["fresh"])
            self.assertTrue(self.http.call_args.args[0].startswith("https://www.minimaxi.com/"))

    def test_cold_policy_requires_the_same_root_conversation_and_native_account(self):
        """Even an exact session ID cannot authorize a different user, worktree, model or policy."""
        import sqlite3
        directory = self.root / ".minimax-work"
        store = directory / "v2/sqlite/runtime-state.sqlite"
        store.parent.mkdir(parents=True)
        session = "mvs_" + "a" * 32
        db = self.enterContext(contextlib.closing(sqlite3.connect(store)))
        db.execute("CREATE TABLE local_runtime_sessions "
                   "(session_id, workspace_dir, parent_session_id, archived, session_kind, extra_data_json)")
        db.execute("INSERT INTO local_runtime_sessions VALUES (?, ?, NULL, 0, 'conversation', ?)",
                   (session, str(self.root), json.dumps({"effectiveModel": "minimax/model"})))
        db.commit()

        def binding():
            return mcode_account.recovery_policy(self.root, os.environ, session)

        original = binding()
        self.assertIsNotNone(original)
        with mcode_bridge.registrations(directory, {"agent_box_browser"}, herdr.EVENTS):
            self.assertEqual(binding(), original)
            self.assertEqual(herdr.confirmed_identity("mcode", session, self.root),
                             herdr.identity_bytes(session, original))
        self.assertEqual(binding(), original)
        self.assertIsNone(mcode_account.recovery_policy(self.root / "different", os.environ, session))
        self.assertIsNone(mcode_account.recovery_policy(self.root, os.environ, "mvs_" + "b" * 32))
        with mock.patch.dict(os.environ, MCODE_PROVIDER_API_KEY="external"):
            self.assertIsNone(binding())
        self.login(directory, epoch="different")
        self.assertNotEqual(binding(), original)
        self.login(directory)
        (directory / "permission.json").write_text('{"version":2,"ask":[]}')
        self.assertNotEqual(binding(), original)
        for query in ("parent_session_id='nested'", "parent_session_id=NULL, archived=1",
                      "archived=0, extra_data_json='{\"effectiveModel\":\"custom_provider:mock/test\"}'"):
            db.execute("UPDATE local_runtime_sessions SET " + query)
            db.commit()
            self.assertIsNone(binding())

    def test_recovery_checks_the_selected_billing_source_and_hashes_the_whole_file(self):
        """The stored model ID is shared by Token Plan and API key sessions."""
        session = "mvs_" + "a" * 32
        config = self.root / ".minimax-work/config.yaml"
        policies = set()
        with mock.patch.object(mcode_account, "session_model", return_value="minimax/model"):
            for text in ("minimaxModelSource: token_plan\n# Use minimax_api_key for API billing",
                         "minimaxModelSource: token_plan\n# Edited",
                         "---\n'minimaxModelSource': 'token_plan' # minimax_api_key\n...",
                         "minimax_api:\n  apiKey: unused\n  note: minimax_api_key",
                         '{"minimaxModelSource":"token_plan","note":"minimax_api_key"}'):
                config.write_text(text)
                binding = mcode_account.recovery_policy(self.root, os.environ, session)
                self.assertIsNotNone(binding, text)
                self.assertNotIn(binding, policies)
                policies.add(binding)
            for text in ("minimaxModelSource: minimax_api_key", r'"minimaxModelSource": "minimax_api_\u006bey"',
                         '{"minimaxModelSource":"minimax_api_key"}', "minimaxModelSource: *alias",
                         "minimaxModelSource: token_plan\nminimaxModelSource: minimax_api_key",
                         "defaults: &default\n  minimaxModelSource: minimax_api_key\n<<: *default"):
                config.write_text(text)
                self.assertIsNone(mcode_account.recovery_policy(self.root, os.environ, session), text)

    def test_api_billing_recovery_binds_the_key_without_a_subscription(self):
        """A shared model ID cannot prove which key will pay for a resumed conversation."""
        config = self.root / ".minimax-work/config.yaml"
        session = "mvs_" + "b" * 32
        (config.parent / "auth").rename(self.root / "unused")
        env = dict(os.environ, TEST_KEY="fixture")
        with mock.patch.object(mcode_account, "session_model", return_value="minimax/model"):
            for text in ('minimaxModelSource: minimax_api_key\nminimax_api:\n  apiKey: "${TEST_KEY}"',
                         'minimaxModelSource: minimax_api_key\nminimax_api: {apiKey: "${TEST_KEY}"}',
                         'minimaxModelSource: minimax_api_key\nminimax_api: # billing\n  apiKey: "${TEST_KEY}"',
                         '{"minimaxModelSource":"minimax_api_key","minimax_api":{"apiKey":"${TEST_KEY}"}}'):
                config.write_text(text)
                for identity in (None, session):
                    with self.subTest(config=text, identity=identity):
                        def policy(environment):
                            return mcode_account.recovery_policy(self.root, environment, identity)
                        binding = policy(env)
                        self.assertIsNotNone(binding)
                        self.assertEqual(binding, policy(env))
                        self.assertIsNone(policy(os.environ))
                        self.assertNotEqual(binding, policy(dict(env, TEST_KEY="changed")))
                        prefs = config.parent / "preferences/mcode-region.json"
                        prefs.write_text('{"version":1,"regions":{"prod":"cn"}}')
                        self.assertNotEqual(binding, policy(env))
                        prefs.write_text('{"version":1,"regions":{"prod":"en"}}')
                        self.assertNotIn("fixture", binding)

    def test_live_quota_decoder_failure_keeps_the_json_contract(self):
        """A malformed response must not stop automation on a cold cache."""
        self.http.side_effect = RecursionError()
        with contextlib.redirect_stdout(io.StringIO()) as output:
            cli.usage_command(["mcode", "--json"])
        self.assertEqual(json.loads(output.getvalue())["source"], "unavailable")

    def test_replacement_checks_the_original_binding_in_the_new_pane(self):
        """A replacement can reach its pane after another account takes over the profile."""
        session = "mvs_" + "a" * 32
        directory = self.root / ".minimax-work"
        argv = ["mcode", "--profile", "work", "--session", session]
        with (contextlib.chdir(self.root),
              mock.patch.object(mcode_account, "session_model", return_value="minimax/model"),
              mock.patch.object(mcode_bridge, "start_observer"), mock.patch.object(os, "execvp") as launch):
            binding = mcode_account.recovery_policy(self.root, os.environ, session)
            self.assertIsNotNone(binding)
            token = herdr._replacing.set({"session": session, "binding_policy": binding})
            try:
                command = mcode_bridge.command(argv, {}, desktop=True)
            finally:
                herdr._replacing.reset(token)
            options = command[command.index("_mcode-start") + 1]
            mcode_bridge.start(options, argv)
            launch.assert_called_once_with("mcode", argv)
            launch.reset_mock()
            self.login(directory, epoch="another-user")
            with self.assertRaisesRegex(SystemExit, "account or settings changed"):
                mcode_bridge.start(options, argv)
            launch.assert_not_called()

    def test_core_copy_and_live_host_sibling_use_the_same_profile_entries(self):
        """Core restart must ignore the sibling's registration but detect a real command edit."""
        from agent_box import runtime_bundle
        key = "1" * 32
        directory = self.root / ".minimax-work"
        with (mock.patch.object(paths, "HOST_PRIVATE_STATE_ROOT", self.root / "private"),
              mock.patch.dict(os.environ, {herdr.RUN_ENV: "mcode/" + key})):
            package = runtime_bundle.prepare(paths.PACKAGE_ROOT, paths.host_private_state() / "launcher")
            launch = herdr.isolated_box_launcher({"Mounts": []}, package, search=os.defpath)
            herdr.private_root().mkdir(parents=True)
            (herdr.private_root() / key).write_text(json.dumps({"resume_launcher": launch}))
            with mcode_bridge.registrations(directory, {"agent_box_browser"}, herdr.EVENTS):
                hooks = directory / "hooks.json"
                self.assertNotIn(str(package / "__main__.py"), hooks.read_text())
                with mock.patch.dict(os.environ, {herdr.RUN_ENV: ""}), mcode_bridge.registrations(
                        directory, {"agent_box_browser"}, herdr.EVENTS) as notices:
                    self.assertFalse(notices)
                    self.assertEqual(len(json.loads(hooks.read_bytes())["hooks"]["SessionStart"]), 1)
                with (mock.patch.object(paths, "PACKAGE_ROOT", package),
                      mock.patch.object(paths, "HOST_LAUNCHER", package / "__main__.py")):
                    for filename in ("hooks.json", "mcp.json"):
                        self.assertEqual(mcode_account.user_settings(directory, filename), {})
                    doc = json.loads(hooks.read_bytes())
                    doc["hooks"]["SessionStart"][0]["hooks"][0]["timeout"] = 5
                    hooks.write_text(json.dumps(doc))
                    self.assertTrue(mcode_account.user_settings(directory, "hooks.json"))

    def test_transient_hook_conflict_only_allows_the_same_root_to_retry(self):
        """An interrupted read may delay confirmation but never change the admitted conversation."""
        session = "mvs_" + "a" * 32
        other = "mvs_" + "b" * 32
        marker = ["mcode", "1" * 32]
        (self.root / marker[1]).write_text(json.dumps({"cwd": str(self.root)}))
        with (mock.patch.object(herdr, "private_root", return_value=self.root),
              mock.patch.object(mcode_account, "session_model", return_value="minimax/model")):
            path = herdr.identity_path(*marker)
            for followup in (session, other):
                path.write_bytes(b"")
                with mock.patch.object(mcode_account, "user_settings", side_effect=SharedFileConflict("raced")):
                    herdr.save_conversation(marker, session)
                self.assertEqual(herdr.read_binding(*marker), (None, None, None))
                herdr.save_conversation(marker, followup)
                herdr.save_conversation(marker, session)
                self.assertEqual(herdr.read_binding(*marker)[0], session if followup == session else None)
            path.write_bytes(b"")
            with mock.patch.object(mcode_account, "session_model", return_value=None):
                herdr.save_conversation(marker, session)
            herdr.save_conversation(marker, session)
            self.assertEqual(herdr.read_binding(*marker), (None, None, None))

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
        self.assertEqual(usage.usage_snapshot("mcode")["source"], "cache")
