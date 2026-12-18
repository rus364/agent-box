"""Exercise the native callback through the package CLI with disposable caches."""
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

from agent_box import paths, usage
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
