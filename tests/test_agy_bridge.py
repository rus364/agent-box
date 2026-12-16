"""A shared Antigravity MCP registry leaves each browser grant with its provider process."""

import json
import os
from pathlib import Path
import select
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

from agent_box import agy_bridge, agy_settings, herdr, paths, remote_control
from agent_box.config import Config
from agent_box.errors import AgentBoxError


PROVIDER = """
import json, subprocess, sys
from pathlib import Path

print("ready", flush=True)
for name in map(str.strip, sys.stdin):
    entry = json.loads(Path(sys.argv[1]).read_text())["mcpServers"][name]
    result = subprocess.run([entry["command"], *entry["args"]], input=(
        '{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2024-11-05"}}\\n'
        '{"jsonrpc":"2.0","id":2,"method":"tools/list"}\\n'), text=True, capture_output=True, timeout=5)
    print(json.dumps([result.returncode, result.stdout, result.stderr]), flush=True)
"""
BROWSER = """
import json, sys
for line in sys.stdin:
    print(json.dumps({"id": json.loads(line)["id"], "result": {"tools": [{"name": sys.argv[1]}]}}), flush=True)
"""


class AgyBridgeTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.registry = paths.agy_mcp_path(self.root)
        self.enterContext(mock.patch.object(paths, "CONTAINER_AGY_ROOT", self.root))
        self.isolated, self.personal = agy_bridge.server_names()

    def _provider(self, name=None):
        launch = [sys.executable, "-B", "-c", PROVIDER, str(self.registry)]
        if name:
            options = {"browsers": {name: [sys.executable, "-IB", "-c", BROWSER, name]}}
            code = ("import sys; from pathlib import Path; from agent_box import agy_bridge, paths; "
                    "paths.CONTAINER_AGY_ROOT = Path(sys.argv[1]); agy_bridge.start(sys.argv[2], sys.argv[3:])")
            launch = [sys.executable, "-B", "-c", code, str(self.root), json.dumps(options), *launch]
        process = subprocess.Popen(launch, cwd=paths.PACKAGE_ROOT.parent, text=True,
                                   stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                   env={"PATH": os.defpath, "PYTHONDONTWRITEBYTECODE": "1"})
        self.addCleanup(self._finish, process)
        self.assertEqual(self._read(process).strip(), "ready")
        return process

    @staticmethod
    def _finish(process):
        if not process.stdin.closed:
            process.stdin.close()
        try:
            process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()
        process.stdout.close()
        process.stderr.close()

    def _read(self, process):
        self.assertTrue(select.select([process.stdout], [], [], 8)[0], "provider did not reply")
        return process.stdout.readline()

    def _tools(self, process, name):
        process.stdin.write(name + "\n")
        process.stdin.flush()
        code, stdout, stderr = json.loads(self._read(process))
        self.assertEqual(code, 0, stderr)
        return [tool["name"] for tool in json.loads(stdout.splitlines()[1])["result"]["tools"]]

    def test_concurrent_providers_get_their_own_grants_until_last_exit(self):
        """Sibling access remains empty even while both servers are visible in the shared registry."""
        self.registry.parent.mkdir()
        self.registry.touch()
        self.registry.chmod(0o640)
        mode = self.registry.stat().st_mode
        isolated = self._provider(self.isolated)
        personal = self._provider(self.personal)
        disabled = self._provider()
        try:
            for process, grant in ((isolated, self.isolated), (personal, self.personal), (disabled, None)):
                for name in (self.isolated, self.personal):
                    self.assertEqual(self._tools(process, name), [name] if grant == name else [])
            self._finish(isolated)
            self.assertEqual(agy_bridge.cleanup(self.root), [])
            self.assertEqual(self._tools(personal, self.personal), [self.personal])
        finally:
            # Stop the last observer while its disposable profile is still available.
            self._finish(personal)
            pending = agy_bridge.pending_registration(self.registry)
            deadline = time.monotonic() + 5
            while pending.is_symlink() and time.monotonic() < deadline:
                time.sleep(0.025)
        self.assertFalse(pending.is_symlink())
        self.assertEqual(json.loads(self.registry.read_text()), {"mcpServers": {}})
        self.assertEqual(self.registry.stat().st_mode, mode)

    def test_retire_empty_registry_without_rewriting_placeholder(self):
        """Native truncation leaves nothing to remove except the abandoned receipt."""
        self.registry.parent.mkdir()
        (self.registry.parent / agy_bridge.LOCK).touch()
        self.registry.touch()
        pending = agy_bridge.pending_registration(self.registry)
        pending.symlink_to(self.registry.name)
        before = self.registry.stat()
        self.assertEqual(agy_bridge.cleanup(self.root), [])
        self.assertFalse(pending.is_symlink())
        self.assertEqual(self.registry.read_bytes(), b"")
        self.assertEqual(self.registry.stat().st_ctime_ns, before.st_ctime_ns)

    def test_registration_and_retirement_preserve_malformed_nonempty_registry(self):
        """A broken user edit blocks registration and keeps its cleanup receipt for a retry."""
        self.registry.parent.mkdir()
        (self.registry.parent / agy_bridge.LOCK).touch()
        pending = agy_bridge.pending_registration(self.registry)
        pending.symlink_to(self.registry.name)
        for contents in (b" \n", b"{"):
            with self.subTest(contents=contents):
                self.registry.write_bytes(contents)
                with self.assertRaisesRegex(AgentBoxError, self.registry.name):
                    agy_bridge.reconcile_servers(self.root, (self.isolated,), False)
                self.assertIn(f"preserved {self.registry}", agy_bridge.cleanup(self.root)[0])
                self.assertEqual(self.registry.read_bytes(), contents)
                self.assertTrue(pending.is_symlink())

    def test_cleanup_leaves_conflicting_and_edited_entries(self):
        """An occupied name or an extra key belongs to the user, including after uninstall."""
        directory = self.registry.parent
        directory.mkdir()
        (directory / agy_bridge.LOCK).touch()
        owned = agy_bridge.server_entry(self.personal)
        self.registry.write_text(json.dumps({"mcpServers": {self.isolated: {"command": "/mine"}}}))
        report = agy_bridge.reconcile_servers(self.root, (self.isolated, self.personal), False)
        self.assertIn("preserved existing " + self.isolated, report[0])
        self.assertTrue(agy_bridge.owned_server(owned, self.personal))
        with mock.patch("agent_box.config.effective_config", return_value=Config()):
            _, warnings = agy_settings.check_profile(self.root)
        self.assertTrue(any(self.isolated in warning for warning in warnings))
        self.assertFalse(any(self.personal in warning for warning in warnings))
        data = json.loads(self.registry.read_text())
        data["mcpServers"][self.personal]["disabled"] = True
        self.registry.write_text(json.dumps(data))
        self.assertEqual(agy_bridge.cleanup(self.root), [])
        self.assertEqual(json.loads(self.registry.read_text()), data)
        self.assertFalse(agy_bridge.pending_registration(self.registry).is_symlink())

    def test_no_grant_or_info_does_not_wrap_provider(self):
        """Native management commands work before a profile or registry exists."""
        for argv, grants in ((["agy"], {}), (["agy", "--help"], {self.isolated: ["/fixture"]})):
            self.assertIs(agy_bridge.command(argv, grants), argv)
        self.assertFalse(self.registry.exists())

    def test_remote_control_checks_and_execs_under_the_same_herdr_pid(self):
        """Remote Control preflight targets agy while its observer and Herdr hook retain their common parent."""
        command = agy_bridge.command(["/fixture/agy", "--", "prompt"], {self.isolated: ["/fixture/browser"]})
        prefix, _ = agy_bridge.split_command(command)
        expected = [*prefix, "/fixture/agy", "--remote-control", "--", "prompt"]
        with (mock.patch.dict(os.environ, {herdr.ROOT_PID_ENV: str(os.getpid())}, clear=True),
              mock.patch.object(remote_control.agy, "api_key_billing", return_value=False),
              mock.patch.object(remote_control, "agy_preflight") as probe,
              mock.patch.object(remote_control.host_k3s, "register_provider") as register,
              mock.patch.object(remote_control.os, "execvp", side_effect=SystemExit(0)) as execute,
              mock.patch("agent_box.clipboard.TerminalProxy") as proxy):
            with self.assertRaises(SystemExit):
                remote_control._run_agy(command, automatic_remote=True)
        probe.assert_called_once_with("/fixture/agy")
        register.assert_called_once_with(expected)
        execute.assert_called_once_with(expected[0], expected)
        proxy.assert_not_called()
