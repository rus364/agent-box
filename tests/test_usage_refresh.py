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
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock

from agent_box import paths, usage, usage_refresh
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

    def cli(self, *args, payload=None, pass_fds=()):
        input_text = json.dumps({"cwd": str(self.root), **(payload or {})}) if args == ("statusline",) else ""
        result = subprocess.run(
            [*self.launcher, *args], cwd=self.root, env=self.env, input=input_text,
            capture_output=True, check=True, text=True, timeout=5, pass_fds=pass_fds,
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

    def script_cache(self, name):
        digest = usage._command_key(f"command:{name}")
        return self.root / "cache/agent-box/usage-commands" / f"{digest}.json"

    def test_concurrent_callbacks_close_pipes_and_reuse_independent_script_results(self):
        """A late script gets its full allowance without holding back a fast or failed neighbor."""
        self.configure(
            slow="echo run >> slow.log; sleep 4; while [ ! -e slow.release ]; do sleep 0.05; done; printf delayed",
            fast="echo run >> fast.log; printf ready",
            failed="echo run >> failed.log; exit 1",
        )
        reader, writer = os.pipe()
        try:
            with ThreadPoolExecutor(max_workers=5) as pool:
                first = pool.submit(self.cli, "statusline", pass_fds=(writer,))
                callbacks = [pool.submit(self.cli, "statusline") for _ in range(4)]
                line = first.result(timeout=5)
                os.close(writer)
                writer = None
                self.assertEqual(select.select([reader], [], [], 0)[0], [reader])
                self.assertEqual(os.read(reader, 1), b"")
                lines = [line, *(call.result(timeout=5) for call in callbacks)]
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
        """A stalled quota call leaves a script visible and uses the built-in connection's transport."""
        started = threading.Event()
        release = threading.Event()
        requests = []

        class Quota(BaseHTTPRequestHandler):
            def do_GET(self):
                requests.append((self.path, self.headers.get("Authorization")))
                started.set()
                if not release.wait(timeout=8):
                    self.send_error(504)
                    return
                payload = {"rate_limit": {"primary_window": {
                    "used_percent": 28, "limit_window_seconds": 18000, "reset_at": time.time() + 600,
                }}}
                data = json.dumps(payload).encode()
                self.send_response(200)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def log_message(self, *args):
                pass

        server = self.enterContext(ThreadingHTTPServer(("127.0.0.1", 0), Quota))
        thread = threading.Thread(target=server.serve_forever, daemon=True)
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

        cold = self.cli("statusline")
        self.assertIn(usage.PLACEHOLDER_USAGE, cold)
        self.assertIn("Fast —", cold)
        self.assertTrue(started.wait(timeout=5))
        self.wait_until(self.script_cache("fast").exists)
        pending = self.cli("statusline")
        self.assertIn(usage.PLACEHOLDER_USAGE, pending)
        self.assertIn("Fast ready", pending)
        self.assertEqual(requests, [("/builtin", "Bearer fixture")])

        release.set()
        cache = self.root / "cache/codex/usage.json"
        self.wait_until(cache.exists)
        self.assertIn("72/—", self.cli("statusline"))
        self.assertEqual(requests, [("/builtin", "Bearer fixture")])

        observed = json.loads(self.cli("usage", "codex", "--json", "--no-cache"))
        self.assertEqual(observed["source"], "live")
        self.assertEqual(observed["windows"][0]["remaining"], 72)
        self.assertEqual(requests, [("/builtin", "Bearer fixture")] * 2)

    def test_omitted_native_claude_window_shares_a_passive_refresh_and_backs_off(self):
        """A partial redraw coalesces requests and keeps its sibling through incomplete replies."""
        config = Config(usage={"enabled": ["claude"]})
        config.box.env.set = {"SSL_CERT_FILE": "fixture.pem"}
        save_config(config, self.root / "config/config.json")
        now = time.time()
        short = {"used_percentage": 25, "resets_at": now + 600}
        partial = {"rate_limits": {"five_hour": short}}
        expired = {"rate_limits": {**partial["rate_limits"], "seven_day": {"resets_at": now - 1}}}
        incomplete = {"five_hour": {"utilization": 15, "resets_at": now + 600}}
        weekly = {"seven_day": {"utilization": 40, "resets_at": now + 86400}}
        started = threading.Event()
        release = threading.Event()
        requests = []

        class Quota(BaseHTTPRequestHandler):
            def do_GET(self):
                requests.append((self.path, self.headers.get("Authorization")))
                response = incomplete if len(requests) == 1 else weekly
                started.set()
                if not release.wait(timeout=10):
                    self.send_error(504)
                    return
                data = json.dumps(response).encode()
                self.send_response(200)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def do_POST(self):
                requests.append((self.path, "POST"))
                self.send_error(405)

            def log_message(self, *args):
                pass

        server = self.enterContext(ThreadingHTTPServer(("127.0.0.1", 0), Quota))
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(server.shutdown)
        self.addCleanup(release.set)
        url = f"http://127.0.0.1:{server.server_port}"
        original = Path(self.env["CLAUDE_CREDENTIALS_PATH"])
        original.parent.mkdir()
        credentials = '{"claudeAiOauth":{"accessToken":"fixture","refreshToken":"fixture","expiresAt":1}}'
        original.write_text(credentials)
        baseline = self.root / "baseline.json"
        baseline.write_text(json.dumps({
            "CLAUDE_CREDENTIALS_PATH": str(original), "CLAUDE_CODE_CUSTOM_OAUTH_URL": url + "/builtin",
        }))
        self.env.update({
            BASELINE_ENV: str(baseline), "CLAUDE_CREDENTIALS_PATH": str(self.root / "named.json"),
            "CLAUDE_CODE_CUSTOM_OAUTH_URL": url + "/named", "no_proxy": "127.0.0.1",
        })

        cache = self.root / "cache/claude-code/rate-limits.json"
        lease = paths.usage_refresh_lock(cache)
        expected_request = ("/builtin/api/oauth/usage", "Bearer fixture")
        self.assertIn("75/—", self.cli("statusline", payload=partial))
        self.assertTrue(started.wait(timeout=5))
        queued = lease.stat().st_mtime_ns
        newer_partial = {"rate_limits": {"five_hour": {**short, "used_percentage": 10}}}
        with ThreadPoolExecutor(max_workers=3) as pool:
            callbacks = [pool.submit(self.cli, "statusline", payload=payload)
                         for payload in (partial, expired, newer_partial)]
            for callback, expected in zip(callbacks, ("75/—", "75/—", "90/—")):
                self.assertIn(expected, callback.result(timeout=5))
        self.assertEqual(json.loads(cache.read_text()), partial)
        self.assertEqual(requests, [expected_request])

        release.set()
        self.wait_until(lambda: lease.stat().st_mtime_ns > queued)
        self.assertGreater(lease.stat().st_size, 0)
        self.assertEqual(json.loads(cache.read_text()), partial)
        for payload in (partial, expired, None):
            self.assertIn("75/—", self.cli("statusline", payload=payload))
        self.assertEqual(requests, [expected_request])

        retry_at = time.time() - usage_refresh._RETRY_SECONDS - 1
        os.utime(lease, (retry_at, retry_at))
        self.cli("statusline", payload=partial)
        self.wait_until(lambda: lease.stat().st_size == 0)
        observed = cache.stat().st_mtime_ns
        self.assertIn("75/60", self.cli("statusline", payload=expired))
        self.assertIn("90/60", self.cli("statusline", payload=newer_partial))
        self.assertIn("75/60", self.cli("statusline"))
        self.assertEqual(cache.stat().st_mtime_ns, observed)
        self.assertEqual(requests, [expected_request] * 2)
        self.assertEqual(original.read_text(), credentials)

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

    def test_native_claude_replaces_a_stale_weekly_cache(self):
        """Later redraws can reuse a fresh short window after the weekly observation goes stale."""
        self.configure(enabled=("claude",))
        cache = self.root / "cache/claude-code/rate-limits.json"
        cache.parent.mkdir(parents=True)
        now = time.time()
        rates = {
            "five_hour": {"used_percentage": 25, "resets_at": now + 600},
            "seven_day_sonnet": {"used_percentage": 50, "resets_at": now + 3600},
        }
        cache.write_text(json.dumps({"seven_day": {"utilization": 40, "resets_at": now + 3600}}))
        os.utime(cache, (now - 70, now - 70))

        self.assertIn("75/—", self.cli("statusline", payload={"rate_limits": rates}))
        self.wait_until(lambda: json.loads(cache.read_text()) == {"rate_limits": rates})
        self.assertIn("75/—", self.cli("statusline"))

    def test_native_claude_publication_rechecks_a_competing_cache(self):
        """A pending write preserves newer observations and recent sibling windows at replacement time."""
        now = time.time()
        queued_at = now - 10
        cache = self.root / "rate-limits.json"
        rival = self.root / "competing.json"
        short = {"used_percentage": 25, "resets_at": now + 600}
        newer = {**short, "used_percentage": 15}
        week = {"used_percentage": 40, "resets_at": now + 3600}
        layout = usage.Layout({"enabled": ["claude"]})
        fsync = os.fsync

        def publish_competing_cache(fd):
            fsync(fd)
            os.replace(rival, cache)

        for label, cached, observed, publishes in (
            ("newer observation", {"five_hour": newer}, queued_at + 1, False),
            ("recent sibling", {"five_hour": newer, "seven_day": week}, queued_at - 1, False),
            ("recent model sibling", {"five_hour": newer, "seven_day_sonnet": week}, queued_at - 1, False),
            ("stale sibling", {"five_hour": newer, "seven_day": week}, now - 61, True),
        ):
            with self.subTest(label=label), tempfile.TemporaryFile(mode="w+") as payload:
                cache.unlink(missing_ok=True)
                competing = {"rate_limits": cached}
                rival.write_text(json.dumps(competing))
                # The competing writer may have staged its cache before this redraw.
                os.utime(rival, (observed, observed))
                native = {"rate_limits": {"five_hour": short}}
                json.dump(native, payload)
                payload.seek(0)
                with (
                    mock.patch.dict(os.environ, {"CLAUDE_USAGE_CACHE_TTL": "60"}),
                    mock.patch.object(usage.time, "time", return_value=now),
                    mock.patch.object(usage, "CLAUDE_USAGE_CACHE", cache),
                    mock.patch.object(usage, "configured_usage_layout", return_value=layout),
                    mock.patch.object(os, "fsync", side_effect=publish_competing_cache),
                ):
                    published = usage_refresh._refresh(
                        "claude-payload", cache, os.dup(payload.fileno()), queued_at=queued_at,
                    )
                self.assertEqual(published, publishes)
                self.assertEqual(json.loads(cache.read_text()), native if publishes else competing)
