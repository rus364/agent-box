"""Exercise status-line refreshes with disposable caches."""
import json
import os
import select
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import suppress
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock

from agent_box import agy, paths, runtime, statusline, usage, usage_process, usage_refresh
from agent_box.config import Config, save_config
from agent_box.external_launch import BASELINE_ENV
from run_suite import isolated_environment


class UsageRefreshTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.env = {**isolated_environment(self.root), "NO_COLOR": "1"}
        self.launcher = [sys.executable, "-B", "-I", "-S", str(paths.HOST_LAUNCHER)]
        # Launch from a workspace that could shadow module-based entry points.
        (self.root / "agent_box.py").write_text("raise RuntimeError('workspace module imported')\n")

    def configure(self, *, enabled=(), **commands):
        config = Config(usage={
            "enabled": list(enabled),
            "commands": {f"command:{key}": {"name": key.title(), "command": command, "enabled": True}
                         for key, command in commands.items()},
        })
        save_config(config, self.root / "config/config.json")

    def cli(self, *args, payload=None, pass_fds=(), timeout=30):
        input_text = json.dumps({"cwd": str(self.root), **(payload or {})}) if args == ("statusline",) else ""
        result = subprocess.run(
            [*self.launcher, *args], cwd=self.root, env=self.env, input=input_text,
            capture_output=True, check=True, text=True, timeout=timeout, pass_fds=pass_fds,
        )
        self.assertEqual(result.stderr, "")
        return result.stdout.strip()

    def wait_until(self, check, *, seconds=6):
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline:
            if result := check():
                return result
            time.sleep(0.05)
        self.fail("Background refresh did not reach the expected state")

    def redraw_until(self, check, before=lambda: None):
        """Redraw like a status line: a loaded machine can miss the built-in cache read and need another."""
        def redraw():
            before()
            with suppress(subprocess.TimeoutExpired):
                return check(self.cli("statusline", timeout=30))

        self.wait_until(redraw, seconds=60)

    def script_cache(self, name):
        digest = usage._command_key(f"command:{name}")
        return self.root / "cache/agent-box/usage-commands" / f"{digest}.json"

    def test_concurrent_callbacks_close_pipes_and_reuse_independent_script_results(self):
        """A late script gets its full allowance without holding back a fast or failed neighbor."""
        self.configure(
            slow="echo run >> slow.log; sleep 2; while [ ! -e slow.release ]; do sleep 0.05; done; printf delayed",
            fast="echo run >> fast.log; printf ready",
            failed="echo run >> failed.log; exit 1",
        )
        reader, writer = os.pipe()
        try:
            with ThreadPoolExecutor(max_workers=5) as pool:
                first = pool.submit(self.cli, "statusline", pass_fds=(writer,))
                callbacks = [pool.submit(self.cli, "statusline") for _ in range(4)]
                line = first.result(timeout=30)
                os.close(writer)
                writer = None
                self.assertEqual(select.select([reader], [], [], 0)[0], [reader])
                self.assertEqual(os.read(reader, 1), b"")
                lines = [line, *(call.result(timeout=30) for call in callbacks)]
            self.assertTrue(all("Slow —" in line for line in lines), lines)
            self.assertTrue(any("Fast —" in line for line in lines), lines)

            self.wait_until(lambda: self.script_cache("fast").exists() and self.script_cache("failed").exists())
            self.assertFalse(self.script_cache("slow").exists())
            line = self.cli("statusline")
            self.assertIn("Fast ready", line)
            self.assertIn("Failed —", line)
            self.assertIn("Slow —", line)

            (self.root / "slow.release").touch()
            self.wait_until(self.script_cache("slow").exists)
            self.assertIn("Slow delayed", self.cli("statusline"))
            self.assertIn("Fast ready", self.cli("usage", "all"))
            for name in ("fast", "failed", "slow"):
                self.assertEqual((self.root / f"{name}.log").read_text(), "run\n")
        finally:
            os.close(reader)
            if writer is not None:
                os.close(writer)

    def test_named_environment_refresh_uses_original_provider_and_publishes_later(self):
        """A pending quota call leaves a script visible and uses the built-in connection's transport."""
        started = threading.Event()
        release = threading.Event()
        requests, waiting = [], []

        class Quota(BaseHTTPRequestHandler):
            def do_GET(self):
                requests.append((self.path, self.headers.get("Authorization")))
                waiting.append(self.connection)
                started.set()
                # A deadline here would fail the refresh whenever the commands below are slow.
                release.wait()
                payload = {"rate_limit": {"primary_window": {
                    "used_percent": 28, "limit_window_seconds": 18000, "reset_at": time.time() + 600,
                }}}
                data = json.dumps(payload).encode()
                with suppress(ConnectionError):  # A client that gave up retries with a new request.
                    self.send_response(200)
                    self.send_header("Content-Length", str(len(data)))
                    self.end_headers()
                    self.wfile.write(data)

            def log_message(self, *args):
                pass

        server = self.enterContext(ThreadingHTTPServer(("127.0.0.1", 0), Quota))
        thread = threading.Thread(target=server.serve_forever, args=(0.01,), daemon=True)
        thread.start()
        self.addCleanup(server.shutdown)
        self.addCleanup(release.set)
        url = f"http://127.0.0.1:{server.server_port}"
        config = Config(usage={"enabled": ["codex"], "commands": {
            "command:fast": {"name": "Fast", "command": "printf ready", "enabled": True},
        }})
        config.box.env.set = {"SSL_CERT_FILE": "fixture.pem"}
        save_config(config, self.root / "config/config.json")
        original = Path(self.env["CODEX_AUTH_PATH"])
        original.parent.mkdir()
        original.write_text('{"tokens":{"access_token":"fixture"}}')
        baseline = self.root / "baseline.json"
        baseline.write_text(json.dumps({
            "CODEX_AUTH_PATH": str(original), "CODEX_USAGE_URL": url + "/builtin",
        }))
        self.env.update({
            BASELINE_ENV: str(baseline), "CODEX_AUTH_PATH": str(self.root / "named-auth.json"),
            "CODEX_USAGE_URL": url + "/named", "no_proxy": "127.0.0.1",
            "http_proxy": url, "https_proxy": url,
        })

        expected = ("/builtin", "Bearer fixture")

        cold = self.cli("statusline", timeout=60)
        self.assertIn(usage.PLACEHOLDER_USAGE, cold)
        self.redraw_until(lambda _: started.is_set())
        self.wait_until(self.script_cache("fast").exists, seconds=30)
        cache = self.root / "cache/codex/usage.json"
        lease = paths.usage_refresh_lock(cache)

        def retry_now():
            # If slow commands outlasted the client, a later redraw retries; skip its delay.
            if not cache.exists() and lease.exists():
                os.utime(lease, (0, 0))

        def retry_script():
            # A command that timed out under load stays cached as failed for a minute.
            with suppress(FileNotFoundError):
                if json.loads(self.script_cache("fast").read_text())["values"] is None:
                    self.script_cache("fast").unlink()

        call = []

        def pending(line):
            # The client closes a request it gave up on. The call has to be open before the redraw and after it.
            if select.select(call, [], [], 0)[0]:
                retry_now()
                return False
            self.assertIn(usage.PLACEHOLDER_USAGE, line)
            if "Fast ready" in line:
                return True
            retry_script()
            return False

        self.redraw_until(pending, before=lambda: call.__setitem__(slice(None), waiting[-1:]))
        self.assertEqual(set(requests), {expected})

        release.set()

        def published(line):
            retry_now()
            return "72/—" in line

        self.redraw_until(published)
        self.assertEqual(set(requests), {expected})
        refreshes = len(requests)

        def live():
            with suppress(subprocess.CalledProcessError):
                return json.loads(self.cli("usage", "codex", "--json", "--no-cache", timeout=60))

        observed = self.wait_until(live, seconds=60)
        self.assertEqual(observed["source"], "live")
        self.assertEqual(observed["windows"][0]["remaining"], 72)
        self.assertGreater(len(requests), refreshes)
        self.assertEqual(set(requests), {expected})

    def test_antigravity_refresh_checks_both_pool_switches_and_the_leased_login(self):
        """Either pool needs the shared quota, but a queued lookup must respect opt-out and account changes."""
        layout = usage.Layout({})
        quota = {"gemini-5h": {"remaining_fraction": 0.5, "reset_in_seconds": 3600},
                 "3p-5h": {"remaining_fraction": 0.25, "reset_in_seconds": 3600}}
        result = subprocess.CompletedProcess([], 0, json.dumps({"quota": quota}), "")
        with (
            mock.patch.dict(os.environ, self.env, clear=True),
            mock.patch.object(paths, "CONTAINER_AGY_ROOT", self.root / "profile"),
            mock.patch.object(paths, "AGY_USAGE_CACHE_DIR", self.root / "cache"),
            mock.patch.object(usage, "configured_usage_layout", return_value=layout),
            mock.patch.object(runtime, "runtime_config_base", return_value=Config()),
            mock.patch.object(agy, "in_managed_workspace", return_value=False),
            mock.patch.object(agy, "executable", return_value="/fixture/agy"),
            mock.patch.object(usage_process, "run", return_value=result) as run,
            mock.patch.object(time, "time", return_value=10_000) as clock,
        ):
            token = paths.agy_oauth_paths()[0]
            token.parent.mkdir(parents=True)
            token.write_text("first login")
            cache = Path(usage.usage_snapshot("agy", _cache_only=True)["refresh_cache"])
            self.assertTrue(usage_refresh._refresh("agy", cache, None))
            run.assert_not_called()

            for pools in (["agy"], ["agy-third-party"], ["agy", "agy-third-party"]):
                with self.subTest(enabled=pools):
                    layout.builtins = pools
                    self.assertTrue(usage_refresh._refresh("agy", cache, None))
                    current = usage.usage_snapshot("agy", _cache_only=True)
                    self.assertTrue(current["fresh"])
                    self.assertEqual(current["observed_at"], clock.return_value)
                    self.assertCountEqual([w["remaining"] for w in current["windows"]], [50, 25])
                    self.assertTrue(usage_refresh._refresh("agy", cache, None))
                    run.assert_called_once()
                    self.assertEqual(run.call_args.args[0], ["/fixture/agy", "usage", "--json"])
                    run.reset_mock()
                    clock.return_value += 300

            run.return_value = subprocess.CompletedProcess([], 1, "", "offline")
            self.assertFalse(usage_refresh._refresh("agy", cache, None))
            run.assert_called_once()
            self.assertEqual(usage.usage_snapshot("agy", _cache_only=True)["windows"], current["windows"])

            token.write_text("second login")
            run.reset_mock()
            self.assertTrue(usage_refresh._refresh("agy", cache, None))
            run.assert_not_called()
            self.assertEqual(usage.usage_snapshot("agy", _cache_only=True)["windows"], [])

    def test_antigravity_retries_a_failed_launch_after_a_minute(self):
        """Starting a CLI on every retry warrants a longer cooldown than an HTTP request."""
        for source, delay in (("agy", 60), ("codex", 15)):
            cache = self.root / f"{source}.json"
            with (self.subTest(source=source),
                  mock.patch.object(subprocess, "Popen", side_effect=OSError("cannot spawn")) as launch):
                usage_refresh.start(source, cache)
                launch.assert_called_once()
                failed = paths.usage_refresh_lock(cache).stat().st_mtime
                with mock.patch.object(time, "time", return_value=failed + delay - 1) as clock:
                    usage_refresh.start(source, cache)
                    launch.assert_called_once()
                    clock.return_value = failed + delay
                    usage_refresh.start(source, cache)
                    self.assertEqual(launch.call_count, 2)

    def test_native_claude_publication_runs_during_http_401_cooldown(self):
        """A failed passive lookup must leave native quota free to update the cache."""
        self.configure(enabled=("claude",))
        started = threading.Event()
        release = threading.Event()
        requests = []

        class Quota(BaseHTTPRequestHandler):
            def do_GET(self):
                requests.append((self.command, self.path, self.headers.get("Authorization")))
                started.set()
                # A slow callback must still exercise the 401 path, even when it takes several seconds.
                release.wait()
                self.send_error(401)

            def do_POST(self):
                requests.append((self.command, self.path, self.headers.get("Authorization")))
                self.send_error(405)

            def log_message(self, *args):
                pass

        server = self.enterContext(ThreadingHTTPServer(("127.0.0.1", 0), Quota))
        thread = threading.Thread(target=server.serve_forever, args=(0.01,), daemon=True)
        thread.start()
        self.addCleanup(server.shutdown)
        self.addCleanup(release.set)
        self.env["CLAUDE_CODE_CUSTOM_OAUTH_URL"] = f"http://127.0.0.1:{server.server_port}"
        auth = Path(self.env["CLAUDE_CREDENTIALS_PATH"])
        auth.parent.mkdir()
        credentials = '{"claudeAiOauth":{"accessToken":"fixture","refreshToken":"fixture","expiresAt":1}}'
        auth.write_text(credentials)

        cache = self.root / "cache/claude-code/rate-limits.json"
        http_lease = paths.usage_refresh_lock(cache)
        self.assertIn(usage.PLACEHOLDER_USAGE, self.cli("statusline"))
        self.assertTrue(started.wait(timeout=5))
        queued = http_lease.stat().st_mtime_ns
        release.set()
        self.wait_until(lambda: http_lease.stat().st_mtime_ns > queued)
        self.assertGreater(http_lease.stat().st_size, 0)

        native = {"rate_limits": {"five_hour": {"used_percentage": 25, "resets_at": time.time() + 600}}}
        self.assertIn("75/—", self.cli("statusline", payload=native))
        self.wait_until(cache.exists)
        self.assertEqual(json.loads(cache.read_text()), native)
        self.assertIn("75/—", self.cli("statusline"))
        self.assertGreater(http_lease.stat().st_size, 0)
        self.assertEqual(requests, [("GET", "/api/oauth/usage", "Bearer fixture")])
        self.assertEqual(auth.read_text(), credentials)

    def test_native_claude_quota_renders_and_publishes_without_memfd_create(self):
        """A Python build missing memfd_create must still display and publish a partial native quota."""
        self.configure(enabled=("claude",))
        *python, launcher = self.launcher
        self.launcher = [
            *python, "-c",
            "import os, runpy, sys\n"
            "if hasattr(os, 'memfd_create'):\n"
            "    del os.memfd_create\n"
            "runpy.run_path(sys.argv.pop(1), run_name='__main__')",
            launcher,
        ]
        native = {"rate_limits": {"five_hour": {"used_percentage": 21, "resets_at": time.time() + 600}}}
        cache = self.root / "cache/claude-code/rate-limits.json"

        self.assertIn("79/—", self.cli("statusline", payload=native))
        self.wait_until(cache.exists)
        self.assertEqual(json.loads(cache.read_text()), native)
        self.assertIn("79/—", self.cli("statusline"))

    def test_native_claude_quota_renders_after_an_unexpected_launch_error(self):
        """A failed refresh launch must preserve the quota already available to the redraw."""
        now = 1_800_000_000
        cache = self.root / "cache/claude-code/rate-limits.json"
        payload = json.dumps({
            "cwd": str(self.root),
            "rate_limits": {"five_hour": {"used_percentage": 21, "resets_at": now + 3600}},
        })
        with (
            mock.patch.dict(os.environ, self.env, clear=True),
            mock.patch.object(statusline, "git_branch", return_value=""),
            mock.patch.object(usage, "CLAUDE_USAGE_CACHE", cache),
            mock.patch.object(usage, "configured_usage_layout", return_value=usage.Layout({"enabled": ["claude"]})),
            mock.patch.object(usage.time, "time", return_value=now),
            mock.patch.object(usage_refresh.subprocess, "Popen", side_effect=AttributeError("cannot spawn")) as launch,
        ):
            line = statusline.render(payload, now="09:41")
        launch.assert_called_once()
        self.assertTrue(line.endswith(" │ 79/— · 1h0m/—"), line)

    def test_native_claude_quota_renders_with_the_cache_directory_locked(self):
        """Publishing native quota must not wait on an atomic cache writer's lock."""
        import fcntl

        self.configure(enabled=("claude",))
        cache_dir = self.root / "cache/claude-code"
        cache_dir.mkdir(parents=True)
        quota = {"five_hour": {"used_percentage": 25, "resets_at": time.time() + 600}}
        directory = os.open(cache_dir, os.O_RDONLY | os.O_DIRECTORY)
        try:
            fcntl.flock(directory, fcntl.LOCK_EX)
            self.assertIn("75/—", self.cli("statusline", payload={"rate_limits": quota}))
            self.assertFalse((cache_dir / "rate-limits.json").exists())
        finally:
            os.close(directory)
        self.wait_until((cache_dir / "rate-limits.json").exists)
        self.assertIn("75/—", self.cli("statusline"))

    def test_native_claude_replaces_the_whole_cache(self):
        """Later redraws must see only the newly published windows, even if an older sibling was fresh."""
        self.configure(enabled=("claude",))
        cache = self.root / "cache/claude-code/rate-limits.json"
        cache.parent.mkdir(parents=True)
        now = time.time()
        rates = {
            "five_hour": {"used_percentage": 25, "resets_at": now + 600},
            "seven_day_sonnet": {"used_percentage": 50, "resets_at": now + 3600},
        }
        cache.write_text(json.dumps({"seven_day": {"utilization": 40, "resets_at": now + 3600}}))

        self.assertIn("75/—", self.cli("statusline", payload={"rate_limits": rates}))
        self.wait_until(lambda: json.loads(cache.read_text()) == {"rate_limits": rates})
        self.assertIn("75/—", self.cli("statusline"))

    def test_delayed_native_claude_publication_preserves_a_newer_observation(self):
        """An observation cached during publication must survive the pending replacement."""
        now = time.time()
        observed_at = now - 10
        cache = self.root / "rate-limits.json"
        rival = self.root / "competing.json"
        short = {"used_percentage": 25, "resets_at": now + 600}
        native = {"rate_limits": {"five_hour": short}}
        competing = {"rate_limits": {"five_hour": {**short, "used_percentage": 15}}}
        rival.write_text(json.dumps(competing))
        os.utime(rival, (observed_at + 1, observed_at + 1))
        fsync = os.fsync

        def publish_competing_cache(fd):
            fsync(fd)
            os.replace(rival, cache)

        with (
            tempfile.TemporaryFile(mode="w+") as payload,
            mock.patch.object(usage, "CLAUDE_USAGE_CACHE", cache),
            mock.patch.object(usage, "configured_usage_layout", return_value=usage.Layout({"enabled": ["claude"]})),
            mock.patch.object(os, "fsync", side_effect=publish_competing_cache),
        ):
            json.dump({"data": native, "observed_at": observed_at}, payload)
            payload.seek(0)
            self.assertFalse(usage_refresh._refresh("claude-payload", cache, os.dup(payload.fileno())))
        self.assertEqual(json.loads(cache.read_text()), competing)
