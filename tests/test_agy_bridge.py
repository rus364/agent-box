"""A shared Antigravity MCP registry leaves each browser grant with its provider process."""

import contextlib
import fcntl
import io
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

from agent_box import agy_bridge, agy_settings, atomicio, browser, cli, herdr, paths, personal_browser, remote_control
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
import json, os, sys
assert not {"GEMINI_API_KEY", "GOOGLE_GEMINI_BASE_URL", "AGENT_BOX_API_BASELINE"} & os.environ.keys()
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
                                   env={"PATH": os.defpath, "PYTHONDONTWRITEBYTECODE": "1",
                                        "GEMINI_API_KEY": "fixture-key", "GOOGLE_GEMINI_BASE_URL": "https://fixture.invalid",
                                        "AGENT_BOX_API_BASELINE": "/fixture-baseline.json"})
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

    def test_observer_allows_busy_browser_cleanup_with_one_deadline_for_all_workers(self):
        """A slow opener and Podman removal can finish while stuck siblings share one grace period."""
        workers = [mock.Mock(**{"poll.return_value": None}) for _ in range(3)]
        busy, stuck, sibling = workers
        server, peer = mock.Mock(), mock.MagicMock()
        server.accept.return_value = peer, None
        peer.makefile.return_value.__enter__.return_value.readline.return_value = (self.personal + "\n").encode()
        life, pid = 4, 999
        elapsed = 0
        cleanup_time = personal_browser.OPENER_SHUTDOWN_TIMEOUT + browser.CONTAINER_REMOVE_TIMEOUT

        def finish_cleanup(*, timeout=None):
            nonlocal elapsed
            if timeout is not None:
                for worker in workers:
                    worker.terminate.assert_called_once_with()
                self.assertGreaterEqual(timeout, cleanup_time)
                elapsed += cleanup_time

        def still_running(*, timeout=None):
            nonlocal elapsed
            if timeout is not None:
                elapsed += timeout
                raise subprocess.TimeoutExpired("fixture", timeout)

        busy.wait.side_effect = finish_cleanup
        stuck.wait.side_effect = sibling.wait.side_effect = still_running
        with (mock.patch.object(agy_bridge.os, "getppid", return_value=pid),
              mock.patch.object(agy_bridge.browser_client, "peer_pid"),
              mock.patch.object(agy_bridge.browser_client, "parent_pid", return_value=pid),
              mock.patch.object(agy_bridge.select, "select", side_effect=[([server], [], [])] * 3 + [([life], [], [])]),
              mock.patch.object(agy_bridge.time, "monotonic", side_effect=lambda: elapsed),
              mock.patch.object(agy_bridge.subprocess, "Popen", side_effect=workers)):
            agy_bridge._serve(pid, life, server, {self.personal: ["fixture"]})

        self.assertEqual(elapsed, browser.SHUTDOWN_TIMEOUT)
        busy.kill.assert_not_called()
        stuck.kill.assert_called_once_with()
        sibling.kill.assert_called_once_with()
        self.assertEqual(sibling.wait.call_args_list, [mock.call(timeout=0), mock.call()])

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
            while os.path.lexists(pending) and time.monotonic() < deadline:
                time.sleep(0.025)
        self.assertFalse(os.path.lexists(pending))
        self.assertEqual(json.loads(self.registry.read_text()), {"mcpServers": {}})
        self.assertEqual(self.registry.stat().st_mode, mode)

    def test_retire_empty_registry_without_rewriting_placeholder(self):
        """Native truncation leaves nothing to remove except the abandoned receipt."""
        self.registry.parent.mkdir()
        (self.registry.parent / agy_bridge.LOCK).touch()
        agy_bridge.reconcile_servers(self.root, (self.isolated,), False)
        self.registry.write_bytes(b"")
        pending = agy_bridge.pending_registration(self.registry)
        before = self.registry.stat()
        self.assertEqual(agy_bridge.cleanup(self.root), [])
        self.assertFalse(os.path.lexists(pending))
        self.assertEqual(self.registry.read_bytes(), b"")
        self.assertEqual(self.registry.stat().st_ctime_ns, before.st_ctime_ns)

    @contextlib.contextmanager
    def _save_during_publication(self):
        write = agy_settings.write_shared_text
        edited = False

        def save(path, *args, **kwargs):
            nonlocal edited
            if not edited:
                edited = True
                path.write_text(json.dumps({**json.loads(path.read_bytes()), "editor": True}))
            write(path, *args, **kwargs)

        with (mock.patch.object(agy_settings, "write_shared_text", save), mock.patch("time.sleep") as pause,
              contextlib.redirect_stderr(io.StringIO()) as warnings):
            yield pause
        self.assertIn(str(self.registry), warnings.getvalue())
        self.assertNotIn("/proc/self/fd/", warnings.getvalue())

    def test_browser_registration_merges_a_save_before_publication(self):
        """An editor changing unrelated settings must not cost this launch its browser."""
        self.registry.parent.mkdir()
        self.registry.write_text("{}")
        with (mock.patch.object(agy_bridge, "_start_observer"), self._save_during_publication(),
              agy_bridge._registration(self.root, {self.isolated: ["fixture"]})):
            data = json.loads(self.registry.read_bytes())
            self.assertTrue(data["editor"])
            self.assertIn(self.isolated, data["mcpServers"])
        self.assertEqual(json.loads(self.registry.read_bytes()), {"editor": True, "mcpServers": {}})

    def test_a_save_right_after_the_exchange_does_not_block_this_or_later_launches(self):
        """A file without exact copies of the proposed entries leaves nothing to compare by hand."""
        self.registry.parent.mkdir()
        self.registry.write_text("{}")
        exchange = atomicio._rename_shared_file
        own = {self.personal: {"command": "mine"}}
        edits = [json.dumps({"editor": True, "mcpServers": own})]

        def save(source, target, **kwargs):
            exchange(source, target, **kwargs)
            if edits and Path(target).name == self.registry.name:
                copy = self.registry.with_suffix(".editor")
                copy.write_text(edits.pop())
                copy.replace(self.registry)

        with (mock.patch.object(atomicio, "_rename_shared_file", save), mock.patch("time.sleep"),
              contextlib.redirect_stderr(io.StringIO()), mock.patch.object(agy_bridge, "_start_observer"),
              agy_bridge._registration(self.root, {self.isolated: ["fixture"], self.personal: ["fixture"]})):
            self.assertFalse(edits)
            data = json.loads(self.registry.read_bytes())
            self.assertTrue(data["editor"])
            self.assertIn(self.isolated, data["mcpServers"])
        self.assertEqual(json.loads(self.registry.read_bytes()), {"editor": True, "mcpServers": own})
        self.assertFalse(agy_bridge.pending_registration(self.registry).exists())

    def test_a_save_after_a_client_refresh_keeps_the_refreshed_entry_ours(self):
        """An update replaces last release's entry. The editor's save must not leave the new one behind for good."""
        self.registry.parent.mkdir()
        (self.registry.parent / agy_bridge.LOCK).touch()
        refreshed = agy_bridge.server_entry(self.isolated)
        python, *args = agy_bridge.client_command("--agy-client", self.isolated, source="# previous release")
        previous = {"command": python, "args": args, "disabled": False}
        self.registry.write_text(json.dumps({"editor": True, "mcpServers": {self.isolated: refreshed}}))
        agy_bridge.pending_registration(self.registry).write_text(json.dumps(
            {"added": {self.isolated: previous},
             "pending": {"before": "0", "after": "1", "added": {self.isolated: refreshed}}}))
        self.assertEqual(agy_bridge.cleanup(self.root), [])
        self.assertEqual(json.loads(self.registry.read_bytes()), {"editor": True, "mcpServers": {}})
        self.assertFalse(agy_bridge.pending_registration(self.registry).exists())

    def test_editor_winning_exclusive_creation_keeps_its_identical_browser(self):
        """An editor's identical first save must never count as our successful publication."""
        write = agy_settings.write_shared_text

        def save(path, rendered, *args, **kwargs):
            path.write_text(rendered)
            write(path, rendered, *args, **kwargs)

        with (mock.patch.object(agy_settings, "write_shared_text", save), mock.patch("time.sleep"),
              mock.patch.object(agy_bridge, "_start_observer"),
              agy_bridge._registration(self.root, {self.isolated: ["fixture"]})):
            original = self.registry.read_bytes()
        self.assertEqual(self.registry.read_bytes(), original)
        self.assertFalse(agy_bridge.pending_registration(self.registry).exists())

    def test_failed_exec_retires_the_browser_even_during_a_save(self):
        """A launch that returns before exec must clean up without waiting for another session."""
        with contextlib.ExitStack() as launch:
            launch.enter_context(mock.patch.object(agy_bridge, "_start_observer"))
            launch.enter_context(agy_bridge._registration(self.root, {self.isolated: ["fixture"]}))
            with self._save_during_publication():
                launch.close()
        self.assertEqual(json.loads(self.registry.read_bytes()), {"editor": True, "mcpServers": {}})
        self.assertFalse(agy_bridge.pending_registration(self.registry).exists())

    def test_cleanup_retry_preserves_a_sibling_that_joined_during_the_wait(self):
        """A cleanup wait must release the directory and recheck which session is last."""
        browsers = {self.isolated: ["fixture"]}
        self.enterContext(mock.patch.object(agy_bridge, "_start_observer"))
        with contextlib.ExitStack() as first, contextlib.ExitStack() as sibling:
            first.enter_context(agy_bridge._registration(self.root, browsers))

            def join(_delay):
                folder = os.open(self.registry.parent, os.O_RDONLY | os.O_DIRECTORY)
                try:
                    fcntl.flock(folder, fcntl.LOCK_EX | fcntl.LOCK_NB)
                finally:
                    os.close(folder)
                sibling.enter_context(agy_bridge._registration(self.root, browsers))

            with self._save_during_publication() as pause:
                pause.side_effect = join
                first.close()
            self.assertIn(self.isolated, json.loads(self.registry.read_bytes())["mcpServers"])
        self.assertEqual(json.loads(self.registry.read_bytes()), {"editor": True, "mcpServers": {}})

    def test_last_observer_retires_the_browser_even_during_a_save(self):
        """A detached session may have no further launch to finish a contested retirement."""
        self.registry.parent.mkdir()
        agy_bridge.reconcile_servers(self.root, (self.isolated,), False)
        folder = os.open(self.registry.parent, os.O_RDONLY | os.O_DIRECTORY)
        lock = os.open(agy_bridge.LOCK, os.O_RDONLY | os.O_CREAT, 0o600, dir_fd=folder)
        request = {"pid": os.getppid(), "folder": folder, "lock": lock, "browsers": {}}
        with (mock.patch.object(sys, "stdin", io.StringIO(json.dumps(request))),
              mock.patch.object(agy_bridge.socket, "socket"), mock.patch.object(agy_bridge, "_serve"),
              self._save_during_publication()):
            agy_bridge.watch()
        self.assertEqual(json.loads(self.registry.read_bytes()), {"editor": True, "mcpServers": {}})
        self.assertFalse(agy_bridge.pending_registration(self.registry).exists())

    def test_next_launch_names_a_registry_edit_left_by_an_observer(self):
        """A detached observer has no terminal on which to show the preserved copy."""
        self.registry.parent.mkdir()
        saved = Path(tempfile.mkdtemp(prefix=".agent-box-edit-", dir=self.registry.parent)) / self.registry.name
        saved.write_text("editor's copy")
        with (mock.patch.object(agy_bridge, "_start_observer"), contextlib.redirect_stderr(io.StringIO()) as warnings,
              agy_bridge._registration(self.root, {self.isolated: ["fixture"]})):
            self.assertIn(str(saved.parent), warnings.getvalue())
        self.assertEqual(saved.read_text(), "editor's copy")

    def test_redirected_profile_with_mcp_receipt_reports_cleanup_until_restored(self):
        """Unowned registries are left alone and recorded registrations survive a directory redirect."""
        self.registry.parent.mkdir()
        (self.registry.parent / agy_bridge.LOCK).touch()
        user_entries = {"mcpServers": {"mine": {"command": "/mine"}}}
        self.registry.write_text(json.dumps(user_entries))
        marker = agy_bridge.pending_registration(self.registry)
        for directory in (self.root, self.registry.parent):
            with self.subTest(directory=directory):
                moved = directory.rename(directory.with_name(directory.name + "-moved"))
                directory.symlink_to(moved, target_is_directory=True)
                try:
                    self.assertEqual(agy_bridge.cleanup(self.root), [])
                    self.assertEqual(json.loads(self.registry.read_text()), user_entries)
                finally:
                    directory.unlink()
                    moved.rename(directory)

                agy_bridge.reconcile_servers(self.root, (self.isolated,), False)
                original = self.registry.read_bytes(), marker.read_bytes()
                moved = directory.rename(moved)
                directory.symlink_to(moved, target_is_directory=True)
                try:
                    errors = agy_bridge.cleanup(self.root)
                    self.assertEqual(len(errors), 1)
                    self.assertIn("browser cleanup pending", errors[0])
                    self.assertIn(str(marker), errors[0])
                    self.assertEqual((self.registry.read_bytes(), marker.read_bytes()), original)
                    self.assertEqual(directory.readlink(), moved)
                finally:
                    directory.unlink()
                    moved.rename(directory)

                self.assertEqual(agy_bridge.cleanup(self.root), [])
                self.assertEqual(json.loads(self.registry.read_text()), user_entries)
                self.assertFalse(marker.exists())

    def test_registration_and_retirement_preserve_malformed_nonempty_registry(self):
        """A broken user edit blocks registration and keeps its cleanup receipt for a retry."""
        self.registry.parent.mkdir()
        (self.registry.parent / agy_bridge.LOCK).touch()
        agy_bridge.reconcile_servers(self.root, (self.isolated,), False)
        pending = agy_bridge.pending_registration(self.registry)
        receipt = pending.read_bytes()
        for contents in (b" \n", b"{"):
            with self.subTest(contents=contents):
                self.registry.write_bytes(contents)
                with self.assertRaisesRegex(AgentBoxError, self.registry.name):
                    agy_bridge.reconcile_servers(self.root, (self.isolated,), False)
                self.assertIn(f"preserved {self.registry}", agy_bridge.cleanup(self.root)[0])
                self.assertEqual(self.registry.read_bytes(), contents)
                self.assertEqual(pending.read_bytes(), receipt)

    def test_cleanup_leaves_conflicting_and_edited_entries(self):
        """An occupied name or an extra key belongs to the user, including after uninstall."""
        directory = self.registry.parent
        directory.mkdir()
        (directory / agy_bridge.LOCK).touch()
        owned = agy_bridge.server_entry(self.personal)
        self.registry.write_text(json.dumps({"mcpServers": {self.isolated: {"command": "/mine"}}}))
        report = agy_bridge.reconcile_servers(self.root, (self.isolated, self.personal), False)
        self.assertIn("preserved existing " + self.isolated, report[0])
        self.assertTrue(agy_bridge.matches_server(owned, self.personal))
        with mock.patch("agent_box.config.effective_config", return_value=Config()):
            _, _, errors = agy_settings.check_profile(self.root)
        self.assertTrue(any(self.isolated in error for error in errors))
        self.assertFalse(any(self.personal in error for error in errors))
        data = json.loads(self.registry.read_text())
        data["mcpServers"][self.personal]["disabled"] = True
        self.registry.write_text(json.dumps(data))
        self.assertEqual(agy_bridge.cleanup(self.root), [])
        self.assertEqual(json.loads(self.registry.read_text()), data)
        self.assertFalse(os.path.lexists(agy_bridge.pending_registration(self.registry)))

    def test_identical_preexisting_browser_survives_overlapping_sessions(self):
        """A working, user-owned client does not become launcher-owned when a sibling registers."""
        self.registry.parent.mkdir()
        existing = {self.personal: agy_bridge.server_entry(self.personal), "other": {"command": "/mine"}}
        self.registry.write_text(json.dumps({"mcpServers": existing, "custom": True}))
        personal = self._provider(self.personal)
        pending = agy_bridge.pending_registration(self.registry)
        self.assertFalse(os.path.lexists(pending))
        isolated = self._provider(self.isolated)
        try:
            self.assertEqual(self._tools(personal, self.personal), [self.personal])
            self.assertEqual(self._tools(isolated, self.isolated), [self.isolated])
            self.assertEqual(json.loads(pending.read_text())["added"],
                             {self.isolated: agy_bridge.server_entry(self.isolated)})
            self._finish(isolated)
            self.assertEqual(agy_bridge.cleanup(self.root), [])
            self.assertEqual(self._tools(personal, self.personal), [self.personal])
        finally:
            self._finish(personal)
        deadline = time.monotonic() + 5
        while os.path.lexists(pending) and time.monotonic() < deadline:
            time.sleep(0.025)
        self.assertFalse(os.path.lexists(pending))
        self.assertEqual(json.loads(self.registry.read_text()), {"mcpServers": existing, "custom": True})

    def test_unowned_browser_with_valid_digest_still_requires_a_compatible_client(self):
        """Checks and registration diagnose stale commands without executing or replacing them."""
        self.registry.parent.mkdir()
        for override, expected in (({"interpreter": str(self.root / "missing-python")}, "Python interpreter"),
                                   ({"interpreter": "/proc/self/exe"}, "Python interpreter"),
                                   ({"source": "# edited"}, "embedded client differs")):
            with self.subTest(override=override):
                python, *args = agy_bridge.client_command("--agy-client", self.isolated, **override)
                self.registry.write_text(json.dumps({"mcpServers": {
                    self.isolated: {"command": python, "args": args, "disabled": False},
                }}))
                before = self.registry.read_bytes()
                with (mock.patch("agent_box.config.effective_config", return_value=Config()),
                      mock.patch.object(agy_bridge, "_start_observer"),
                      mock.patch.object(subprocess, "Popen", side_effect=AssertionError("executed a stored command"))):
                    with contextlib.redirect_stderr(io.StringIO()) as error, self.assertRaises(SystemExit) as exit_code:
                        cli.config_command(["check", "agy"])
                    self.assertEqual(exit_code.exception.code, 1)
                    self.assertIn(expected, error.getvalue())
                    self.assertIn(str(self.registry), error.getvalue())
                    with agy_bridge._registration(self.root, {self.isolated: ["fixture"]}) as report:
                        self.assertIn(expected, report[0])
                        self.assertIn(str(self.registry), report[0])
                self.assertEqual(self.registry.read_bytes(), before)
                self.assertFalse(agy_bridge.pending_registration(self.registry).exists())

    def test_cleanup_retires_a_recorded_client_after_its_interpreter_disappears(self):
        """Install changes cannot strand an unchanged owned definition in the shared profile."""
        self.registry.parent.mkdir()
        (self.registry.parent / agy_bridge.LOCK).touch()
        interpreter = self.root / "old-python"
        interpreter.symlink_to(sys.executable)
        with mock.patch.object(sys, "executable", str(interpreter)):
            agy_bridge.reconcile_servers(self.root, (self.isolated,), False)
        interpreter.unlink()
        self.assertTrue(agy_bridge.pending_registration(self.registry).is_file())
        self.assertEqual(agy_bridge.cleanup(self.root), [])
        self.assertFalse(agy_bridge.pending_registration(self.registry).exists())
        self.assertEqual(json.loads(self.registry.read_bytes()), {"mcpServers": {}})

    def test_interrupted_mcp_exchange_resolves_whether_publication_happened(self):
        """Both sides of registry publication retain identical preexisting definitions."""
        self.registry.parent.mkdir()
        (self.registry.parent / agy_bridge.LOCK).touch()
        initial = {"mcpServers": {self.personal: agy_bridge.server_entry(self.personal)}, "custom": 1}
        self.registry.write_text(json.dumps(initial))
        marker = agy_bridge.pending_registration(self.registry)
        write = agy_settings.write_shared_text
        for published in (False, True):
            with self.subTest(published=published):
                before = self.registry.read_bytes()

                def interrupted(*args, **kwargs):
                    if published:
                        write(*args, **kwargs)
                    raise KeyboardInterrupt

                with (mock.patch.object(agy_settings, "write_shared_text", side_effect=interrupted),
                      self.assertRaises(KeyboardInterrupt)):
                    agy_bridge.reconcile_servers(self.root, (self.isolated, self.personal), False)
                self.assertIn("pending", json.loads(marker.read_text()))
                self.assertEqual(agy_bridge.recovery_registry(self.root), initial)
                before_check = (self.registry.read_bytes(), marker.read_bytes())
                with mock.patch("agent_box.config.effective_config", return_value=Config()):
                    self.assertEqual(agy_settings.check_profile(self.root)[2], [])
                self.assertEqual((self.registry.read_bytes(), marker.read_bytes()), before_check)
                self.assertEqual(agy_bridge.cleanup(self.root), [])
                self.assertFalse(os.path.lexists(marker))
                self.assertEqual(json.loads(self.registry.read_text()), initial)
                if not published:
                    self.assertEqual(self.registry.read_bytes(), before)

    def test_cleanup_preserves_an_edited_command_that_still_matches_client_format(self):
        """An edited client definition survives even if it still looks like an agent-box command."""
        self.registry.parent.mkdir()
        (self.registry.parent / agy_bridge.LOCK).touch()
        python, *args = agy_bridge.client_command("--agy-client", self.isolated, source="# edited")
        edited = {"command": python, "args": args, "disabled": False}
        self.assertTrue(agy_bridge.matches_server(edited, self.isolated))
        numeric_flag = {**agy_bridge.server_entry(self.isolated), "disabled": 0}
        for entry in (edited, numeric_flag):
            with self.subTest(entry_type=type(entry["disabled"])):
                agy_bridge.reconcile_servers(self.root, (self.isolated,), False)
                self.assertTrue(agy_bridge.pending_registration(self.registry).is_file())
                data = {"mcpServers": {self.isolated: entry}}
                self.registry.write_text(json.dumps(data))
                self.assertEqual(agy_bridge.recovery_registry(self.root), data)
                self.assertEqual(agy_bridge.cleanup(self.root), [])
                self.assertEqual(self.registry.read_text(), json.dumps(data))
                self.registry.unlink()

    def test_intervening_edit_leaves_interrupted_ownership_unsettled(self):
        """An identical server added after interruption must not be attributed to the launcher."""
        self.registry.parent.mkdir()
        (self.registry.parent / agy_bridge.LOCK).touch()
        with (mock.patch.object(agy_settings, "write_shared_text", side_effect=KeyboardInterrupt),
              self.assertRaises(KeyboardInterrupt)):
            agy_bridge.reconcile_servers(self.root, (self.isolated,), False)
        marker = agy_bridge.pending_registration(self.registry)
        receipt = marker.read_bytes()
        contents = json.dumps({"mcpServers": {self.isolated: agy_bridge.server_entry(self.isolated)},
                               "custom": "intervening edit"})
        self.registry.write_text(contents)
        with (mock.patch("agent_box.config.effective_config", return_value=Config()),
              contextlib.redirect_stderr(io.StringIO()) as err,
              self.assertRaises(SystemExit) as exit_code):
            cli.config_command(["check", "agy"])
        self.assertEqual(exit_code.exception.code, 1)
        self.assertIn("Interrupted Antigravity update", err.getvalue())
        self.assertIn(str(marker), err.getvalue())
        self.assertEqual(self.registry.read_text(), contents)
        self.assertEqual(marker.read_bytes(), receipt)
        self.assertIn("Interrupted Antigravity update", agy_bridge.cleanup(self.root)[0])
        self.assertEqual(self.registry.read_text(), contents)
        self.assertEqual(marker.read_bytes(), receipt)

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
