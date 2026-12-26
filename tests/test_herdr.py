"""Herdr Desktop owns the PTY and shares its program registry with the user."""
import json
import os
import socket
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from agent_box import atomicio, herdr, paths, remote_control, runtime
from agent_box.config import Config
from agent_box.sessions import DESKTOP_RECOVERY_AGENTS
from agent_box.errors import AgentBoxError


class HerdrTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.enterContext(mock.patch.dict(os.environ, {"HERDR_APP_HOME": tmp.name}, clear=True))
        self.enterContext(mock.patch.object(runtime.host_podman, "mount_inspector", return_value="podman"))
        self.enterContext(mock.patch.object(runtime.runtime_bundle, "system_bootstrap", return_value=True))
        self.actual_container_listing = runtime.managed_container_names
        self.enterContext(mock.patch.object(runtime, "managed_container_names", return_value=[]))
        self.enterContext(mock.patch.object(runtime, "HOST_SESSIONS_ROOT", self.root / "host-sessions"))
        self.enterContext(mock.patch.object(runtime, "CONFIG_ROOT", self.root / "config"))
        self.enterContext(mock.patch.object(paths, "HOST_PRIVATE_STATE_ROOT", self.root / "private"))
        self.path = paths.herdr_programs()

    def register_scope(self, record, key):
        scope = herdr.recovery_scope(record, key)
        scope.parent.mkdir(parents=True, exist_ok=True)
        scope.touch()
        self.addCleanup(scope.unlink, missing_ok=True)
        return scope

    def test_menu_preserves_native_and_edited_entries_across_apply_and_disable(self):
        """A customized item becomes user-owned even when an older copy carries our marker."""
        original = {"programs": {"codex": {"icon": "mine.svg"}, "agent-box-claude-host": {"name": "Mine"}},
                    "shells": ["custom"]}
        self.path.write_text(json.dumps(original))
        self.assertIn("conflicting", " ".join(herdr.reconcile(True)))
        data = json.loads(self.path.read_text())
        self.assertEqual(data["programs"]["agent-box-codex-host"]["run"],
                         ["agent-box", "--host", "codex"])
        self.assertEqual(data["programs"]["agent-box-claude-host-2"]["run"], ["agent-box", "--host", "claude"])
        self.assertEqual(data["programs"]["agent-box-claude-box"]["run"], ["agent-box", "claude"])
        for agent in DESKTOP_RECOVERY_AGENTS:
            for mode, flags in (("host", ["--host"]), ("box", [])):
                if agent == "claude" and mode == "host":
                    continue  # The existing user entry forces a suffixed key above.
                entry = data["programs"][f"agent-box-{agent}-{mode}"]
                self.assertEqual(entry["run"], ["agent-box", *flags, agent])
        self.assertEqual(data["programs"]["agent-box-mcode-box"]["icon"], "icons/agent.svg")
        self.assertEqual(data["programs"]["agent-box-agy-box"]["icon"], "icons/antigravity.svg")
        data["programs"]["agent-box-codex-box"]["icon"] = "custom.svg"
        data["programs"]["agent-box-mcode-host"]["icon"] = "my-mcode.svg"
        data["programs"]["agent-box-codex-host"]["agent-box-owned"] = 1
        self.path.write_text(json.dumps(data))
        before = self.path.stat().st_ino
        herdr.reconcile(True)
        self.assertEqual(self.path.stat().st_ino, before)
        herdr.reconcile(False)
        original["programs"]["agent-box-codex-box"] = data["programs"]["agent-box-codex-box"]
        original["programs"]["agent-box-mcode-host"] = data["programs"]["agent-box-mcode-host"]
        original["programs"]["agent-box-codex-host"] = data["programs"]["agent-box-codex-host"]
        self.assertEqual(json.loads(self.path.read_text()), original)

    def test_registry_save_during_staging_preserves_the_editors_version(self):
        """An editor creating or replacing the registry during fsync keeps its last save."""
        edit = b'{"programs":{"personal":{"icon":"new.svg"}}}'
        write = atomicio.atomic_write_json

        def editor(staged, data, mode):
            write(staged, data, mode)
            incoming = self.root / "editor-save"
            incoming.write_bytes(edit)
            os.replace(incoming, self.path)

        for present in (False, True):
            if present:
                self.path.write_bytes(b"{}")
            with mock.patch.object(atomicio, "atomic_write_json", side_effect=editor):
                with self.assertRaisesRegex(AgentBoxError, "changed during apply"):
                    herdr.reconcile(True)
            self.assertEqual(self.path.read_bytes(), edit)
            self.assertEqual(list(self.root.iterdir()), [self.path])
            self.path.unlink()

    def test_moving_the_registry_between_lookup_and_open_does_not_recreate_it(self):
        """An editor that moves the existing registry must not get a newly generated menu in its place."""
        original = b'{"programs":{"mine":{"icon":"custom.svg"}}}\n'
        self.path.write_bytes(original)
        saved = self.root / "moved-programs.json"
        open_file = os.open

        def move_before_open(path, *args, **kwargs):
            if path == self.path:
                path.rename(saved)
            return open_file(path, *args, **kwargs)

        with (mock.patch.object(atomicio.os, "open", side_effect=move_before_open),
              self.assertRaisesRegex(AgentBoxError, "changed during apply")):
            herdr.reconcile(True)
        self.assertFalse(self.path.exists())
        self.assertEqual(saved.read_bytes(), original)

    def test_registry_damage_and_symlinks_never_replace_user_data(self):
        """A duplicate key cannot safely survive a parsed JSON edit."""
        for raw in ('{"custom":1e400}', '{"custom":1e-400}', '{"custom":1.000000000000000000001}', '{"custom":NaN}', '{"custom":Infinity}', '{"custom":-Infinity}', '{', '[]', '{"programs":[]}', '{"programs":{},"programs":{}}'):
            with self.subTest(raw=raw):
                self.path.write_text(raw)
                with self.assertRaises(AgentBoxError):
                    herdr.reconcile(True)
                herdr.reconcile(False)
                self.assertEqual(self.path.read_text(), raw)
        self.path.write_text('{"agent-box-owned":')
        self.assertIn(str(self.path), " ".join(herdr.reconcile(False)))
        self.path.write_text("{")
        self.assertIn(str(self.path), " ".join(herdr.reconcile(False, removing=True)))
        self.path.rename(self.root / "shared")
        self.path.symlink_to(self.root / "shared")
        with self.assertRaises(AgentBoxError):
            herdr.reconcile(True)
        self.assertTrue(self.path.is_symlink())

    def test_only_top_level_core_terminals_enable_automatic_integration(self):
        """Ghostty, providers' children and stale terminal variables are common outside Desktop."""
        self.assertTrue(Config().host.herdr_desktop)
        self.assertEqual(herdr.reconcile(False), [])
        self.assertFalse(self.path.exists())
        os.environ["TERM_PROGRAM"] = "ghostty"
        self.assertFalse(herdr.terminal(True))
        endpoint = self.root / "core.sock"
        os.environ.update(HC_TERMINAL_ID="t1", HC_TERMINAL_SOCKET=str(endpoint))
        self.assertFalse(herdr.terminal(True))
        with socket.socket(socket.AF_UNIX) as server:
            server.bind(str(endpoint))
            self.assertTrue(herdr.terminal(True))
            self.assertFalse(herdr.terminal(False))
            for key in ("AGENT_BOX_RUNTIME_CONFIG", "CLAUDECODE", "CODEX_THREAD_ID",
                        "ANTIGRAVITY_CONVERSATION_ID", "__MAVIS_MCODE_TOOLS_BROKER_ENDPOINT", "TMUX"):
                with mock.patch.dict(os.environ, {key: "nested"}):
                    self.assertFalse(herdr.terminal(True))

    def test_first_desktop_launch_registers_once_and_respects_disable(self):
        """Typing the usual command is sufficient, and other terminals never claim first use."""
        from agent_box import upgrades
        config = Config()
        claude, codex = self.root / "claude", self.root / "codex"
        self.enterContext(mock.patch.object(runtime, "CLAUDE_HOME", claude))
        self.enterContext(mock.patch.object(runtime, "CODEX_HOME", codex))
        self.enterContext(mock.patch.object(paths, "STATE_ROOT", self.root))
        self.enterContext(mock.patch.object(upgrades, "PACKAGE_APPLY_LOCK", self.root / "apply.lock"))
        self.enterContext(mock.patch.object(runtime, "load_config", return_value=config))
        self.enterContext(mock.patch.object(runtime, "inside_box", return_value=False))
        self.enterContext(mock.patch.object(runtime, "interactive_terminal", return_value=True))
        runtime.apply_desktop_settings(config)
        self.assertFalse(self.path.exists())
        self.assertFalse((codex / "hooks.json").exists())
        self.assertNotIn(herdr.HOOK, (claude / "settings.json").read_text())
        self.assertFalse(runtime.desktop_launch(config, "codex", []))
        self.enterContext(mock.patch.object(herdr, "terminal", side_effect=lambda enabled, **_: enabled))
        with mock.patch.object(herdr, "terminal_created", return_value=None):
            self.assertFalse(runtime.desktop_launch(config, "codex", []))
        with (mock.patch.object(herdr, "terminal_created", return_value=None),
              mock.patch.object(herdr, "recovering", return_value=True),
              self.assertRaisesRegex(AgentBoxError, "retry the original recovery")):
            runtime.desktop_launch(config, "codex", ["resume", "thread"])
        self.enterContext(mock.patch.object(herdr, "terminal_created", return_value=123))
        self.assertEqual(runtime.desktop_launch(config, "mcode", []), 123)
        self.assertIn("agent-box-mcode-box", json.loads(self.path.read_bytes())["programs"])
        self.assertTrue(runtime.desktop_launch(config, "codex", []))
        settings = (self.path, codex / "hooks.json", claude / "settings.json")
        inodes = [path.stat().st_ino for path in settings]
        self.assertTrue(runtime.desktop_launch(config, "claude", []))
        self.assertEqual(inodes, [path.stat().st_ino for path in settings])
        self.assertIn(herdr.HOOK, str(json.loads(settings[-1].read_bytes())))
        config.host.herdr_desktop = False
        runtime.apply_desktop_settings(config)
        self.assertFalse(runtime.desktop_launch(config, "codex", []))
        self.assertNotIn(herdr.HOOK, str(json.loads(settings[-1].read_bytes())))
        self.assertFalse(herdr.activation_marker(codex, claude).exists())

    def test_desktop_fallback_warns_for_unavailable_core_without_claiming_another_terminal(self):
        """A missing Core response needs a recovery hint. Inherited coordinates in a different PTY are ordinary."""
        config = Config()
        self.enterContext(mock.patch.object(runtime, "inside_box", return_value=False))
        self.enterContext(mock.patch.object(runtime, "interactive_terminal", return_value=True))
        endpoint = self.root / "core.sock"
        self.enterContext(mock.patch.dict(os.environ, {"HC_TERMINAL_ID": "t1", "HC_TERMINAL_SOCKET": str(endpoint)}))
        owns = self.enterContext(mock.patch.object(herdr, "owns_terminal", return_value=False))
        info = self.enterContext(mock.patch.object(herdr, "terminal_info"))
        warn = self.enterContext(mock.patch.object(runtime, "warn"))
        owns.return_value = True
        self.assertFalse(runtime.desktop_launch(config, "claude", []))
        warn.assert_called_once()
        info.assert_not_called()
        warn.reset_mock()
        with mock.patch.dict(os.environ, {"TMUX": "nested"}):
            self.assertFalse(runtime.desktop_launch(config, "claude", []))
            warn.assert_not_called()
        with socket.socket(socket.AF_UNIX) as server:
            server.bind(str(endpoint))
            for reply in ({}, {"state": "live", "pid": 42}):
                info.return_value = reply
                self.assertFalse(runtime.desktop_launch(config, "claude", []))
                warn.assert_called_once()
                self.assertIn("attach with the same launcher", warn.call_args.args[0])
                warn.reset_mock()
            info.return_value = {"state": "live", "pid": 42, "created_ms": 123}
            owns.return_value = False
            self.assertFalse(runtime.desktop_launch(config, "claude", []))
            warn.assert_not_called()

    def test_optional_registration_preserves_shared_json_that_cannot_be_rewritten(self):
        """Unsafe nesting in any shared file leaves a verified terminal usable and setup retryable."""
        from agent_box import upgrades
        from agent_box.errors import HerdrApplyError
        config = Config()
        claude, codex = self.root / "claude", self.root / "codex"
        self.enterContext(mock.patch.object(runtime, "CLAUDE_HOME", claude))
        self.enterContext(mock.patch.object(runtime, "CODEX_HOME", codex))
        self.enterContext(mock.patch.object(paths, "STATE_ROOT", self.root / "state"))
        self.enterContext(mock.patch.object(upgrades, "PACKAGE_APPLY_LOCK", self.root / "apply.lock"))
        self.enterContext(mock.patch.object(runtime, "load_config", return_value=config))
        self.enterContext(mock.patch.object(runtime, "inside_box", return_value=False))
        self.enterContext(mock.patch.object(runtime, "interactive_terminal", return_value=True))
        self.enterContext(mock.patch.object(herdr, "terminal", return_value=True))
        self.enterContext(mock.patch.object(herdr, "terminal_created", return_value=123))
        warning = self.enterContext(mock.patch.object(runtime, "warn"))
        marker = herdr.activation_marker(codex, claude)
        deep = b'{"custom":' + b"[" * 256 + b"0" + b"]" * 256 + b"}"
        cases = ((self.path, deep), (codex / "hooks.json", deep), (claude / "settings.json", deep),
                 (self.path, b'{"custom":0e-' + b"9" * 100 + b"}"))
        for path, raw in cases:
            with self.subTest(path=path.name, numeric=b"0e-" in raw):
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(raw)
                inode = path.stat().st_ino
                with herdr.publisher_environment():
                    self.assertEqual(runtime.desktop_launch(config, "codex", []), 123)
                    self.assertTrue(herdr.registration_deferred())
                self.assertIn(str(path), warning.call_args.args[0])
                self.assertIn("config apply", warning.call_args.args[0])
                warning.reset_mock()
                with self.assertRaisesRegex(HerdrApplyError, "config apply"):
                    runtime.apply_desktop_settings(config)
                self.assertEqual((path.read_bytes(), path.stat().st_ino), (raw, inode))
                self.assertTrue(herdr.registration_state(marker)["pending"])
                path.write_bytes(b"{}")
        runtime.apply_desktop_settings(config)
        self.assertTrue(herdr.profile_ready(marker, codex, claude))

    def test_first_launch_can_continue_when_the_registration_marker_cannot_be_created(self):
        """Losing permission before first-use bookkeeping must defer setup before writing the menu or hooks."""
        from agent_box import upgrades
        config = Config()
        claude, codex = self.root / "claude", self.root / "codex"
        with (mock.patch.object(runtime, "CLAUDE_HOME", claude),
              mock.patch.object(runtime, "CODEX_HOME", codex),
              mock.patch.object(paths, "STATE_ROOT", self.root / "state"),
              mock.patch.object(upgrades, "PACKAGE_APPLY_LOCK", self.root / "apply.lock"),
              mock.patch.object(runtime, "load_config", return_value=config),
              mock.patch.object(runtime, "inside_box", return_value=False),
              mock.patch.object(runtime, "interactive_terminal", return_value=True),
              mock.patch.object(herdr, "terminal", return_value=True),
              mock.patch.object(herdr, "terminal_created", return_value=123),
              mock.patch.object(runtime, "atomic_write_json", side_effect=PermissionError("fixture denied")),
              mock.patch.object(runtime, "warn") as warning,
              herdr.publisher_environment()):
            self.assertEqual(runtime.desktop_launch(config, "codex", []), 123)
            self.assertTrue(herdr.registration_deferred())
        self.assertIn("fixture denied", warning.call_args.args[0])
        self.assertFalse(self.path.exists())
        self.assertFalse(codex.exists())
        self.assertFalse(claude.exists())

    def test_new_box_launch_retries_without_a_receipt_but_recovery_never_changes_modes(self):
        """Only a fresh launch may fall back after a pre-admission storage failure."""
        from agent_box.errors import HerdrStateUnavailable
        from agent_box.launch_options import LaunchOptions
        options = LaunchOptions()
        denied = HerdrStateUnavailable("fixture recovery directory is read-only")
        with (mock.patch.object(runtime, "_runtime_main", side_effect=[denied, SystemExit(0)]) as launch,
              mock.patch.object(runtime, "warn") as warn, self.assertRaises(SystemExit) as exit_status):
            runtime.runtime_main(["codex"], runtime.PACKAGE_ROOT, options)
        self.assertEqual(exit_status.exception.code, 0)
        self.assertEqual(launch.call_count, 2)
        self.assertEqual(launch.call_args.args, (["codex"], runtime.PACKAGE_ROOT, options))
        self.assertFalse(launch.call_args.kwargs["desktop_recovery"])
        warn.assert_called_once()
        with (mock.patch.object(runtime, "_runtime_main", side_effect=denied) as launch,
              mock.patch.object(herdr, "recovering", return_value=True), self.assertRaises(HerdrStateUnavailable)):
            runtime.runtime_main(["codex"], runtime.PACKAGE_ROOT, options)
        launch.assert_called_once()

    def test_failed_receipt_write_removes_the_unstarted_provider_identity(self):
        """A later retry must not see a partial identity after a full disk interrupts storage."""
        from errno import ENOSPC
        from agent_box.errors import HerdrStateUnavailable
        from agent_box.launch_options import LaunchOptions
        from agent_box.workspace import Workspace
        config = Config()
        key = "a" * 32
        with (mock.patch.object(paths, "STATE_ROOT", self.root),
              mock.patch.dict(os.environ, {"HC_TERMINAL_SOCKET": "/core/socket", "HC_TERMINAL_ID": "t1"}),
              mock.patch.object(runtime, "launch_config", return_value=config),
              mock.patch.object(herdr, "native_policy", return_value="fixture"),
              mock.patch.object(herdr, "atomic_write_json", side_effect=OSError(ENOSPC, "fixture full")),
              mock.patch.object(herdr, "observe") as observe):
            with self.assertRaisesRegex(HerdrStateUnavailable, "fixture full"):
                herdr.start_record(key, "codex", Workspace(self.root, self.root), config, LaunchOptions(host=True),
                                   [], "", created_ms=123)
            self.assertEqual(list(herdr.private_root().iterdir()), [])
        observe.assert_not_called()

    def test_interrupted_recovery_cannot_reserve_a_mount_without_a_receipt(self):
        """A crash before the receipt is published must leave unrelated projects launchable."""
        from agent_box.launch_options import LaunchOptions
        from agent_box.workspace import Workspace
        config = Config()
        tool = self.root / "provider"
        self.enterContext(mock.patch.dict(os.environ, HERDR_APP_HOME=str(self.root / "app")))
        with (mock.patch.object(paths, "STATE_ROOT", self.root),
              mock.patch.dict(os.environ, {"HC_TERMINAL_SOCKET": "/core/socket", "HC_TERMINAL_ID": "t1"}),
              mock.patch.object(runtime, "launch_config", return_value=config),
              mock.patch.object(herdr, "native_policy", return_value="fixture"),
              mock.patch.object(herdr, "protected_launchers", return_value=(None, None, [str(tool)])),
              mock.patch.object(herdr, "atomic_write_json", side_effect=KeyboardInterrupt),
              self.assertRaises(KeyboardInterrupt)):
            herdr.start_record("a" * 32, "codex", Workspace(self.root, self.root), config,
                               LaunchOptions(host=True), [], "", created_ms=123)
        self.assertEqual(list(herdr.all_recovery_scopes()), [])
        runtime.protect_mounts({"/tool": (tool, False)})

    def test_a_scope_collision_preserves_the_old_reservation_and_discards_the_new_receipt(self):
        """A retry must neither overwrite a reservation nor supply it with a different launch policy."""
        from agent_box.launch_options import LaunchOptions
        from agent_box.workspace import Workspace
        config = Config()
        workspace = Workspace(self.root, self.root)
        key = "b" * 32
        with (mock.patch.object(paths, "STATE_ROOT", self.root),
              mock.patch.dict(os.environ, {"HC_TERMINAL_SOCKET": "/core/socket", "HC_TERMINAL_ID": "t1"}),
              mock.patch.object(runtime, "launch_config", return_value=config),
              mock.patch.object(herdr, "native_policy", return_value="fixture")):
            scope = herdr.recovery_scope(dict(host=True, agent="codex", workspace=runtime.workspace_identity(workspace)), key)
            publish = atomicio._rename_shared_file

            def concurrent_write(staged, target, *, exchange):
                if target == scope:
                    self.assertEqual(herdr.read_receipt(herdr.private_root() / key)["agent"], "codex")
                    scope.write_text('["/previous"]')
                publish(staged, target, exchange=exchange)

            with (mock.patch.object(atomicio, "_rename_shared_file", side_effect=concurrent_write),
                  self.assertRaises(herdr.HerdrStateUnavailable)):
                herdr.start_record(key, "codex", workspace, config, LaunchOptions(host=True), [], "", created_ms=123)
            self.assertEqual(scope.read_text(), '["/previous"]')
            self.assertEqual(list(herdr.private_root().iterdir()), [])

    def test_live_container_with_a_broad_mount_blocks_first_recovery_write(self):
        """Creating a receipt must not expose it through an already admitted box or browser mount."""
        from agent_box import browser
        from agent_box.errors import HerdrStateUnavailable
        from agent_box.launch_options import LaunchOptions
        from agent_box.workspace import Workspace
        self.enterContext(mock.patch.object(paths, "STATE_ROOT", self.root / "state"))
        self.enterContext(mock.patch.object(runtime, "STATE_ROOT", self.root / "state"))
        self.enterContext(mock.patch.object(runtime.shutil, "which", return_value="/bin/podman"))
        self.enterContext(mock.patch.dict(os.environ, {"HC_TERMINAL_SOCKET": "/core/socket", "HC_TERMINAL_ID": "t1"}))
        settings = Config()
        self.enterContext(mock.patch.object(runtime, "launch_config", return_value=settings))
        self.enterContext(mock.patch.object(herdr, "native_policy", return_value="verified"))
        self.enterContext(mock.patch.object(herdr, "observe"))
        self.enterContext(mock.patch.object(herdr, "publish_initial"))
        box = {"Mounts": [{"Destination": "/share", "Type": "volume", "Source": str(self.root)}]}
        self.enterContext(mock.patch("subprocess.run", return_value=subprocess.CompletedProcess([], 0, json.dumps([box]))))
        for target in (runtime.WORKSPACE_CONTAINER_LABEL, browser.LABEL):
            with (self.subTest(target=target), mock.patch.object(runtime, "managed_container_names", side_effect=
                  lambda *, label, strict, timeout, executable, local: ["existing"] if label == target else []),
                  self.assertRaisesRegex(HerdrStateUnavailable, "existing.*overlaps private host state")):
                herdr.start_record("a" * 32, "codex", Workspace(self.root, self.root), settings,
                                   LaunchOptions(host=True), [], "", created_ms=123)
            self.assertFalse(herdr.private_root().exists())
            self.assertFalse(paths.herdr_scope_root().exists())
        herdr.start_record("a" * 32, "codex", Workspace(self.root, self.root), settings,
                           LaunchOptions(host=True), [], "", created_ms=123)
        self.assertTrue((herdr.private_root() / ("a" * 32)).is_file())

    def test_another_state_profile_cannot_mount_the_first_profiles_recovery_state(self):
        """Per-profile recovery files share a single user-wide mount boundary and lock."""
        self.enterContext(mock.patch.dict(os.environ, {"HERDR_APP_HOME": str(self.root / "app")}))
        with mock.patch.object(paths, "STATE_ROOT", self.root / "first"):
            receipt_dir = herdr.private_root()
            receipt_dir.mkdir(parents=True)
            scope = self.register_scope({"agent": "codex", "workspace": "1" * 16, "host": True}, "a" * 32)
            lock = paths.mount_admission_lock_path()
        with mock.patch.object(paths, "STATE_ROOT", self.root / "second"):
            self.assertNotEqual(herdr.private_root(), receipt_dir)
            self.assertEqual(paths.mount_admission_lock_path(), lock)
            runtime.protect_mounts({"/project": (self.root / "ordinary-project", False)})
            for directory in (receipt_dir, scope.parent, paths.HOST_PRIVATE_STATE_ROOT.parent, paths.HOST_LOCK_ROOT):
                with self.subTest(directory=directory), self.assertRaisesRegex(AgentBoxError, "private host state"):
                    runtime.protect_mounts({"/project": (directory, False)})

    def test_podman_scan_timeout_releases_mount_admission_for_ordinary_launches(self):
        """The host fallback can start if Podman cannot verify an isolated recovery directory in time."""
        from agent_box.errors import HerdrStateUnavailable
        from agent_box.launch_options import LaunchOptions
        from agent_box.workspace import Workspace
        options = LaunchOptions(host=True)
        config = Config()
        self.enterContext(mock.patch.object(runtime, "launch_config", return_value=config))
        self.enterContext(mock.patch.object(runtime.shutil, "which", return_value="/bin/podman"))
        self.enterContext(mock.patch.dict(os.environ, {"HC_TERMINAL_SOCKET": "/core/socket", "HC_TERMINAL_ID": "t1"}))
        timeout = subprocess.TimeoutExpired("podman ps", 5)
        with (mock.patch.object(runtime, "managed_container_names", side_effect=timeout) as listing,
              self.assertRaisesRegex(HerdrStateUnavailable, "timed out checking existing container mounts")):
            herdr.start_record("a" * 32, "codex", Workspace(self.root, self.root), config, options, [],
                               "external", created_ms=123)
        self.assertLessEqual(listing.call_args.kwargs["timeout"], 5)
        self.assertFalse(herdr.private_root().exists())
        with runtime.mount_admission_lock(shared=False, timeout=0):
            pass

    def test_recovery_mount_inventory_always_uses_the_local_podman_engine(self):
        """A remote connection must not hide a writable mount on the machine launching Herdr."""
        self.enterContext(mock.patch.dict(os.environ, {"CONTAINER_HOST": "ssh://fixture.invalid",
                                                       "CONTAINER_CONNECTION": "remote-fixture"}))
        self.enterContext(mock.patch.object(runtime, "managed_container_names", self.actual_container_listing))
        inventory = [{
            "Mounts": [{"Type": "bind", "Source": str(paths.HOST_PRIVATE_STATE_ROOT.parent),
                        "Destination": "/project", "RW": True}],
        }]
        results = (subprocess.CompletedProcess([], 0, "local-box\n"),
                   subprocess.CompletedProcess([], 0, ""),
                   subprocess.CompletedProcess([], 0, json.dumps(inventory)))
        with (mock.patch.object(runtime.subprocess, "run", side_effect=results) as calls,
              self.assertRaisesRegex(AgentBoxError, "local-box: .*private host state")):
            with runtime.private_host_state():
                self.fail("a writable local mount passed admission")
        self.assertEqual([call.args[0][:3] for call in calls.call_args_list],
                         [["podman", "--remote=false", step] for step in ("ps", "ps", "container")])
        for call in calls.call_args_list:
            self.assertFalse({"CONTAINER_HOST", "CONTAINER_CONNECTION"}.intersection(call.kwargs["env"]))

    def test_a_running_box_with_the_earlier_minimax_mount_stays_attachable_and_blocks_nobody(self):
        """An upgrade must not strand a live session or stop tracked launches in other projects."""
        # The fixture's Desktop directory contains the default private root, unlike a real home.
        private = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(mock.patch.object(paths, "HOST_PRIVATE_STATE_ROOT", private))
        source = private / ("a" * 64) / "mcode" / ("b" * 16)
        source.mkdir(parents=True)
        box = {"Mounts": [{"Type": "bind", "Source": str(source),
                           "Destination": "/var/lib/agent-box/mcode", "RW": True}]}
        runtime.protect_container_mounts(box)
        inspected = subprocess.CompletedProcess([], 0, json.dumps([box]))
        with (mock.patch.object(runtime, "managed_container_names", side_effect=(["old-box"], [])),
              mock.patch.object(runtime.subprocess, "run", return_value=inspected),
              runtime.private_host_state() as mounts):
            self.assertEqual(mounts, box["Mounts"])

    def test_box_admission_protects_future_core_sockets_and_allows_sibling_projects(self):
        """A missing Core directory can appear under an already-admitted parent bind."""
        parent = self.root / "desktop runtime"
        project = parent / "project"
        project.mkdir(parents=True)
        with (mock.patch.object(paths, "HOST_RUNTIME_DIR", parent),
              mock.patch.dict(os.environ, {"HERDR_APP_HOME": str(self.root / "app")})):
            self.assertFalse((parent / "herdr-core").exists())
            for read_only in (True, False):
                with self.subTest(read_only=read_only), self.assertRaisesRegex(AgentBoxError, "private host state"):
                    runtime.protect_mounts({"/project": (parent, read_only)})
            runtime.protect_mounts({"/project": (project, False)})

    def test_box_admission_reserves_the_host_private_state_before_first_use(self):
        """A later host launch can create a handoff outside all newly admitted box mounts."""
        self.enterContext(mock.patch.dict(os.environ, {"HERDR_APP_HOME": str(self.root / "app")}))
        self.assertFalse(paths.HOST_PRIVATE_STATE_ROOT.exists())
        with self.assertRaisesRegex(AgentBoxError, "private host state"):
            runtime.protect_mounts({"/project": (paths.HOST_PRIVATE_STATE_ROOT.parent, False)})
        runtime.protect_mounts({"/project": (self.root / "separate-project", False)})

    def test_missing_podman_refuses_to_publish_a_recovery_scope(self):
        """A login shell without Podman cannot prove that another shell did not mount the state parent."""
        from agent_box.errors import HerdrStateUnavailable
        from agent_box.launch_options import LaunchOptions
        from agent_box.workspace import Workspace
        config = Config()
        with (mock.patch.object(runtime, "launch_config", return_value=config),
              mock.patch.object(runtime.host_podman, "mount_inspector", return_value=None),
              mock.patch.dict(os.environ, {"HC_TERMINAL_SOCKET": "/core/socket", "HC_TERMINAL_ID": "t1"}),
              self.assertRaisesRegex(HerdrStateUnavailable, "Podman is unavailable")):
            herdr.start_record("a" * 32, "codex", Workspace(self.root, self.root), config,
                               LaunchOptions(host=True), [], "external", created_ms=123)
        self.assertFalse(paths.HOST_PRIVATE_STATE_ROOT.exists())

    def test_missing_public_launcher_keeps_initial_sessions_available_for_attachment(self):
        """An absolute or module invocation can run even without an installed command on PATH."""
        from contextlib import redirect_stderr
        from io import StringIO
        from agent_box.launch_options import LaunchOptions
        from agent_box.workspace import Workspace
        key = "a" * 32
        with (mock.patch.dict(os.environ, {herdr.TOKEN: "b" * 32, "PATH": str(self.root)}),
              mock.patch("os.write") as write):
            for host in (True, False):
                output = StringIO()
                with redirect_stderr(output):
                    herdr.publish_initial(key, "codex", Workspace(self.root, self.root), LaunchOptions(host=host))
                args = f"{'--host ' if host else ''}attach codex-{key}"
                self.assertIn(f"the same launcher followed by {args}", output.getvalue())
            write.assert_not_called()

    def test_working_directory_with_raw_bytes_keeps_the_exact_live_receipt(self):
        """Core cannot represent the path in OSC. A manual client can still reattach by session name."""
        from contextlib import redirect_stderr
        from io import StringIO
        from agent_box.launch_options import LaunchOptions
        from agent_box.workspace import Workspace
        cwd = self.root / os.fsdecode(b"project-\xff")
        cwd.mkdir()
        workspace = Workspace(self.root, cwd)
        config = Config()
        key = "a" * 32
        self.enterContext(mock.patch.object(paths, "STATE_ROOT", self.root))
        self.enterContext(mock.patch.object(paths, "public_launcher", return_value=Path("/bin/agent-box")))
        self.enterContext(mock.patch.object(herdr, "observe"))
        self.enterContext(mock.patch.object(herdr, "native_policy", return_value="verified"))
        self.enterContext(mock.patch.object(runtime, "launch_config", return_value=config))
        self.enterContext(mock.patch.dict(os.environ, {herdr.TOKEN: "b" * 32, "HC_TERMINAL_ID": "t1",
                                                      "HC_TERMINAL_SOCKET": str(self.root / "core.sock")}))
        output = StringIO()
        with redirect_stderr(output), mock.patch("os.write") as write:
            herdr.start_record(key, "codex", workspace, config, LaunchOptions(host=True), [], "", created_ms=123)
            write.assert_not_called()
        receipt = json.loads((herdr.private_root() / key).read_bytes())
        self.assertEqual(os.fsencode(receipt["cwd"]), os.fsencode(cwd))
        self.assertEqual(receipt["created_ms"], 123)
        self.assertIn(f"agent-box --host attach codex-{key}", output.getvalue())

    def test_provider_without_public_launcher_skips_its_identity_hook(self):
        """A working TUI must not emit hook failures for an unavailable command."""
        from agent_box import herdr_pane
        for agent in ("codex", "claude"):
            with (mock.patch.dict(os.environ, {herdr.RUN_ENV: agent + "/" + "a" * 32, "PATH": str(self.root)}),
                  mock.patch.object(runtime, "inside_box", return_value=False),
                  mock.patch("os.execvp") as execute):
                herdr_pane.exec_provider([agent])
                self.assertNotIn(herdr.RUN_ENV, os.environ)
                execute.assert_called_once_with(agent, [agent])

    def test_minimax_host_pane_can_bind_with_only_the_absolute_hook_launcher(self):
        """The provider PATH can be narrower than the PATH used to publish recovery."""
        from agent_box import herdr_pane, mcode_bridge
        env = {herdr.RUN_ENV: "mcode/" + "a" * 32, "PATH": str(self.root)}
        with (mock.patch.dict(os.environ, env, clear=True),
              mock.patch.object(runtime, "inside_box", return_value=False),
              mock.patch("os.execvp") as execute):
            command = mcode_bridge.command(["/tools/mcode"], {}, desktop=True)
            herdr_pane.exec_provider(command)
            execute.assert_called_once_with(command[0], command)
            settings = json.loads(command[command.index("_mcode-start") + 1])
            self.assertEqual(mcode_bridge.session_events(settings, os.getpid()), herdr.EVENTS)

    def test_boxed_identity_hook_uses_the_collectors_interpreter(self):
        """A workspace Python or launcher on PATH must not break or intercept the private hook."""
        from agent_box import herdr_pane
        system_python = self.root / "system-python"
        system_python.write_text('#!/bin/sh\nprintf "%s\\n" "$@"\n')
        system_python.chmod(0o700)
        hook = herdr.HOOK.replace("/usr/bin/python3", str(system_python))
        for name in ("agent-box", "python3"):
            command = self.root / name
            command.write_text("#!/bin/sh\nexit 99\n")
            command.chmod(0o700)
        with (mock.patch.dict(os.environ, {herdr.RUN_ENV: "codex/" + "a" * 32, "PATH": str(self.root)}),
              mock.patch.object(runtime, "inside_box", return_value=True), mock.patch("os.execvp")):
            herdr_pane.exec_provider(["codex"])
            result = subprocess.check_output(["/bin/sh", "-c", hook], text=True)
            self.assertEqual(result.splitlines(), ["-I", "-S", str(paths.CONTAINER_LAUNCHER), "_herdr-identity"])

    def test_conflicting_desktop_refresh_leaves_registration_for_the_next_command(self):
        """A save detected during package refresh must survive the rest of the same launch."""
        from agent_box import upgrades
        settings = self.root / "settings.json"
        settings.write_text("{}")
        self.enterContext(mock.patch.object(runtime, "CLAUDE_HOME", self.root))
        self.enterContext(mock.patch.object(paths, "STATE_ROOT", self.root / "state"))
        self.enterContext(mock.patch.object(herdr, "terminal", return_value=True))
        self.enterContext(mock.patch.object(herdr, "terminal_created", return_value=123))
        self.enterContext(mock.patch.object(runtime, "inside_box", return_value=False))
        self.enterContext(mock.patch.object(runtime, "interactive_terminal", return_value=True))
        config = Config()
        original_exchange = atomicio._exchange_files
        def entering_exchange(staged, target):
            target.write_bytes(b'{"personal": true}')
            original_exchange(staged, target)
        with (mock.patch("agent_box.claude_settings.statusline_intent", return_value=True),
              mock.patch.object(atomicio, "_exchange_files", side_effect=entering_exchange),
              mock.patch.object(upgrades, "reconcile", side_effect=lambda: runtime.apply_desktop_settings(config)) as refresh,
              mock.patch.object(runtime, "load_config", side_effect=AssertionError("registration retried")),
              herdr.publisher_environment()):
            upgrades.before_launch()
            upgrades.before_launch()
            self.assertTrue(runtime.desktop_launch(config, "codex", []))
        refresh.assert_called_once_with()
        self.assertFalse(herdr.registration_deferred())
        self.assertEqual(settings.read_bytes(), b'{"personal": true}')
        self.assertFalse(self.path.exists())

    def test_prefirst_apply_in_an_ordinary_terminal_preserves_a_concurrent_save(self):
        """An ordinary settings refresh can write Claude status before a Desktop profile exists."""
        from agent_box.errors import HerdrApplyError
        settings = self.root / "claude/settings.json"
        settings.parent.mkdir()
        self.enterContext(mock.patch.object(runtime, "CLAUDE_HOME", settings.parent))
        self.enterContext(mock.patch.object(paths, "STATE_ROOT", self.root / "state"))
        self.enterContext(mock.patch.object(herdr, "terminal", return_value=False))
        changed = b'{"model":"concurrent edit"}'
        exchange = atomicio._exchange_files
        def save_before_exchange(staged, destination):
            destination.write_bytes(changed)
            exchange(staged, destination)
        settings.write_text("{}")
        with (mock.patch("agent_box.claude_settings.statusline_intent", return_value=True),
              mock.patch.object(atomicio, "_exchange_files", side_effect=save_before_exchange),
              self.assertRaisesRegex(HerdrApplyError, "changed during apply")):
            runtime.apply_desktop_settings(Config())
        self.assertEqual(settings.read_bytes(), changed)
        self.assertFalse(self.path.exists())

    def test_interrupted_exchange_retains_the_displaced_editor_save(self):
        """An interrupt after the exchange must leave the editor's file recoverable."""
        path = self.root / "shared.json"
        original = b"{}\n"
        changed = b'{"personal": true}\n'
        path.write_bytes(original)
        exchange = atomicio._exchange_files

        def interrupt(staged, destination):
            destination.write_bytes(changed)
            exchange(staged, destination)
            raise KeyboardInterrupt

        with (mock.patch.object(atomicio, "_exchange_files", side_effect=interrupt),
              self.assertRaises(KeyboardInterrupt)):
            atomicio.write_shared_json(path, {"owned": True}, original, path.stat())
        self.assertEqual(json.loads(path.read_bytes()), {"owned": True})
        saved, = self.root.glob(".agent-box-edit-*/shared.json")
        self.assertEqual(saved.read_bytes(), changed)

    def test_second_editor_save_keeps_the_live_name_during_conflict_rollback(self):
        """A newer save can arrive before the claim or while the live name is vacant."""
        first, latest = b'{"edit": 1}', b'{"edit": 2}'
        rename, shared_rename = os.rename, atomicio._rename_shared_file

        def save_latest():
            edit = self.path.with_name("editor-save.json")
            edit.write_bytes(latest)
            edit.replace(self.path)

        for timing in ("before-claim", "after-claim"):
            with self.subTest(timing=timing):
                self.path.write_bytes(b"{}")

                def claim(source, target):
                    if timing == "before-claim" and source == self.path:
                        save_latest()
                    return rename(source, target)

                def publish(source, target, *, exchange):
                    if target == self.path:
                        if exchange:
                            self.path.write_bytes(first)
                        elif timing == "after-claim":
                            save_latest()
                    return shared_rename(source, target, exchange=exchange)

                with (mock.patch.object(atomicio.os, "rename", side_effect=claim),
                      mock.patch.object(atomicio, "_rename_shared_file", side_effect=publish),
                      self.assertRaisesRegex(AgentBoxError, "changed during apply")):
                    herdr.reconcile(True)
                self.assertEqual(self.path.read_bytes(), latest)

    def test_disable_removes_shared_registrations_and_reactivation_rechecks_hooks(self):
        """Every registered App profile must be eligible for fresh setup after disable."""
        from agent_box import upgrades
        codex, claude = self.root / "codex", self.root / "claude"
        cfg = Config()
        self.enterContext(mock.patch.object(runtime, "interactive_terminal", return_value=True))
        for name, value in (("CODEX_HOME", codex), ("CLAUDE_HOME", claude)):
            self.enterContext(mock.patch.object(runtime, name, value))
        self.enterContext(mock.patch.object(paths, "STATE_ROOT", self.root / "state"))
        self.enterContext(mock.patch.object(upgrades, "PACKAGE_APPLY_LOCK", self.root / "lock"))
        self.enterContext(mock.patch.object(runtime, "load_config", return_value=cfg))
        self.enterContext(mock.patch.object(runtime, "inside_box", return_value=False))
        self.enterContext(mock.patch.object(herdr, "terminal", side_effect=lambda enabled, **_: bool(enabled)))
        self.enterContext(mock.patch.object(herdr, "terminal_created", return_value=123))
        self.assertTrue(runtime.desktop_launch(cfg, "codex", []))
        other = {"HERDR_APP_HOME": str(self.root / "other")}
        with mock.patch.dict(os.environ, other):
            self.assertTrue(runtime.desktop_launch(cfg, "claude", []))
        cfg.host.herdr_desktop = False
        runtime.apply_desktop_settings(cfg)
        cfg.host.herdr_desktop = True
        runtime.apply_desktop_settings(cfg)
        with mock.patch.dict(os.environ, other):
            marker = herdr.activation_marker(codex, claude)
            self.assertIsNone(herdr.registration_state(marker))
            self.assertFalse(herdr.profile_ready(marker, codex, claude))
            self.assertTrue(runtime.desktop_launch(cfg, "claude", []))
            self.assertTrue(herdr.profile_ready(marker, codex, claude))
            path = claude / "settings.json"
            target = path.with_suffix(".target")
            path.rename(target)
            path.symlink_to(target)
            with mock.patch.object(runtime, "apply_config", side_effect=AssertionError("reapplied ready profile")):
                self.assertTrue(runtime.desktop_launch(cfg, "claude", []))

    def test_unchanged_codex_symlink_skips_automatic_settings_writes_until_repair(self):
        """A preserved hook file needs a single warning and automatic recheck after replacement."""
        from agent_box import upgrades
        codex, claude = self.root / "codex", self.root / "claude"
        cfg = Config()
        self.enterContext(mock.patch.object(runtime, "CODEX_HOME", codex))
        self.enterContext(mock.patch.object(runtime, "CLAUDE_HOME", claude))
        self.enterContext(mock.patch.object(paths, "STATE_ROOT", self.root / "state"))
        self.enterContext(mock.patch.object(upgrades, "PACKAGE_APPLY_LOCK", self.root / "lock"))
        self.enterContext(mock.patch.object(runtime, "load_config", return_value=cfg))
        self.enterContext(mock.patch.object(runtime, "inside_box", return_value=False))
        self.enterContext(mock.patch.object(runtime, "interactive_terminal", return_value=True))
        self.enterContext(mock.patch.object(herdr, "terminal", return_value=True))
        self.enterContext(mock.patch.object(herdr, "terminal_created", return_value=123))
        warn = self.enterContext(mock.patch.object(runtime, "warn"))
        codex.mkdir()
        path, target = codex / "hooks.json", self.root / "user-hooks.json"
        target.write_text("{}\n")
        path.symlink_to(target)
        self.assertTrue(runtime.desktop_launch(cfg, "codex", []))
        marker = herdr.activation_marker(codex, claude)
        self.assertEqual(herdr.registration_state(marker)["codex_hooks"], herdr.blocked_hook_entry(path.lstat()))
        initial = marker.stat().st_ino
        warn.assert_called_once()
        for agent in ("codex", "claude"):
            self.assertTrue(runtime.desktop_launch(cfg, agent, []))
        warn.assert_called_once()
        self.assertEqual(marker.stat().st_ino, initial)
        report = "\n".join(runtime.apply_desktop_settings(cfg))
        self.assertIn(f"preserved non-regular hook file {path}", report)
        self.assertNotIn("could not install Codex notices", report)
        with mock.patch.object(cfg.host.notifications, "enabled", True):
            report = "\n".join(runtime.apply_desktop_settings(cfg))
        for detail in ("could not install Codex notices", "regular hooks.json", "agent-box config apply", "/hooks"):
            self.assertIn(detail, report)
        self.assertTrue(path.is_symlink())
        self.assertEqual(marker.stat().st_ino, initial)
        path.unlink()
        path.write_text("{}\n")
        self.assertTrue(runtime.desktop_launch(cfg, "codex", []))
        self.assertIsNone(herdr.registration_state(marker)["codex_hooks"])
        hooks = json.loads(path.read_bytes())["hooks"]
        self.assertEqual(hooks["SessionStart"][0]["hooks"][0]["command"], herdr.HOOK)
        self.assertEqual(target.read_text(), "{}\n")

    def test_unregistered_desktop_refresh_preserves_a_user_codex_link_and_reports_cleanup_errors(self):
        """A user link should not block refresh when regular owned hooks can still be removed."""
        from agent_box import claude_settings, codex_settings
        from agent_box.errors import HerdrApplyError

        cfg = Config()
        self.enterContext(mock.patch.object(paths, "STATE_ROOT", self.root / "state"))
        self.enterContext(mock.patch.object(runtime, "CODEX_HOME", self.root / "codex"))
        self.enterContext(mock.patch.object(runtime, "CLAUDE_HOME", self.root / "claude"))
        runtime.CODEX_HOME.mkdir()
        path, target = runtime.CODEX_HOME / "hooks.json", self.root / "user-hooks.json"
        target.write_text("{}\n")
        path.symlink_to(target)
        runtime.apply_desktop_settings(cfg)
        self.assertTrue(path.is_symlink())
        self.assertEqual(target.read_text(), "{}\n")
        with mock.patch.object(cfg.host.notifications, "enabled", True):
            with self.assertRaisesRegex(HerdrApplyError, "could not install Codex notices") as error:
                runtime.apply_desktop_settings(cfg)
        for detail in (str(path), "regular hooks.json", "agent-box config apply", "/hooks"):
            self.assertIn(detail, str(error.exception))
        self.assertTrue(path.is_symlink())
        self.assertEqual(target.read_text(), "{}\n")
        runtime.apply_desktop_settings(cfg)

        path.unlink()
        original = json.dumps({"hooks": {"Stop": [codex_settings.NOTIFY_HOOK]}})
        path.write_text(original)
        with mock.patch.object(claude_settings, "write_shared_json", side_effect=PermissionError("fixture denied write")):
            with self.assertRaisesRegex(HerdrApplyError, "fixture denied write"):
                runtime.apply_desktop_settings(cfg)
        self.assertEqual(path.read_text(), original)
        runtime.apply_desktop_settings(cfg)
        self.assertEqual(json.loads(path.read_text()), {})
        with mock.patch.object(cfg.host.notifications, "enabled", True):
            report = "\n".join(runtime.apply_desktop_settings(cfg))
        self.assertIn("review and trust the agent-box UserPromptSubmit and Stop hooks with /hooks", report)
        self.assertEqual(json.loads(path.read_text())["hooks"]["Stop"], [codex_settings.NOTIFY_HOOK])

    def test_disabling_registered_profile_reports_symlinks_and_keeps_cleanup_retryable(self):
        """Disabling preserves user links and retains ownership until a repair can be applied."""
        from agent_box.errors import HerdrApplyError
        cfg = Config()
        self.enterContext(mock.patch.object(paths, "STATE_ROOT", self.root / "state"))
        self.enterContext(mock.patch.object(runtime, "CODEX_HOME", self.root / "codex"))
        self.enterContext(mock.patch.object(runtime, "CLAUDE_HOME", self.root / "claude"))
        runtime.apply_desktop_settings(cfg, first_use=True)
        marker = herdr.activation_marker(runtime.CODEX_HOME, runtime.CLAUDE_HOME)
        files = (self.path, runtime.CODEX_HOME / "hooks.json")
        for path in files:
            target = path.with_suffix(".saved")
            path.rename(target)
            path.symlink_to(target)
        cfg.host.herdr_desktop = False
        with self.assertRaises(HerdrApplyError) as trouble:
            runtime.apply_desktop_settings(cfg)
        self.assertTrue(marker.exists())
        for path in files:
            self.assertIn(str(path), str(trouble.exception))
            self.assertTrue(path.is_symlink())
            path.unlink()
            path.with_suffix(".saved").rename(path)
        runtime.apply_desktop_settings(cfg)
        self.assertFalse(marker.exists())
        self.assertEqual(json.loads(self.path.read_bytes())["programs"], {})
        self.assertEqual(json.loads(files[1].read_bytes()), {})

    def test_linked_claude_settings_preserve_independent_desktop_registration(self):
        """A valid link can omit Claude recovery while Codex and the App are ready."""
        from agent_box.launch_options import LaunchOptions
        from agent_box.workspace import Workspace
        cfg = Config()
        codex, claude = self.root / "codex", self.root / "claude"
        self.enterContext(mock.patch.object(paths, "STATE_ROOT", self.root / "state"))
        self.enterContext(mock.patch.object(runtime, "CODEX_HOME", codex))
        self.enterContext(mock.patch.object(runtime, "CLAUDE_HOME", claude))
        claude.mkdir()
        settings, target = claude / "settings.json", self.root / "managed.json"
        original = b'{"model":"personal"}\n'
        target.write_bytes(original)
        settings.symlink_to(target)
        marker = herdr.activation_marker(codex, claude)
        self.assertIn(f"preserved linked {settings}", "\n".join(runtime.apply_desktop_settings(cfg)))
        self.assertFalse(marker.exists())
        self.assertFalse(self.path.exists())
        for first_use in (True, False):
            report = runtime.apply_desktop_settings(cfg, first_use=first_use)
            self.assertIn(f"preserved linked {settings}", "\n".join(report))
            self.assertEqual(len(json.loads(self.path.read_bytes())["programs"]), 2 * len(DESKTOP_RECOVERY_AGENTS))
            self.assertTrue(herdr.profile_ready(marker, codex, claude))
        installed = json.loads((codex / "hooks.json").read_bytes())["hooks"]
        self.assertEqual(installed["SessionStart"][0]["hooks"][0]["command"], herdr.HOOK)
        self.assertTrue(settings.is_symlink())
        self.assertEqual(target.read_bytes(), original)
        with (mock.patch.dict(os.environ, {"HC_TERMINAL_SOCKET": "/core/socket", "HC_TERMINAL_ID": "t2"}),
              mock.patch.object(runtime, "launch_config", return_value=cfg),
              mock.patch.object(herdr, "native_policy", return_value="f" * 64),
              mock.patch.object(herdr, "observe"), mock.patch.object(herdr, "publish", return_value=True)):
            for agent in ("claude", "codex"):
                key = {"claude": "c", "codex": "d"}[agent] * 32
                herdr.start_record(key, agent, Workspace(self.root, self.root), cfg, LaunchOptions(host=True),
                                   [], "", created_ms=123)
                self.assertEqual(herdr.read_receipt(herdr.private_root() / key)["cold"], agent == "codex")
        settings.unlink()
        settings.write_bytes(original)
        self.assertFalse(herdr.profile_ready(marker, codex, claude))
        runtime.apply_desktop_settings(cfg, first_use=True)
        self.assertTrue(herdr.profile_ready(marker, codex, claude))
        installed = json.loads(settings.read_bytes())["hooks"]
        self.assertEqual(installed["SessionStart"][0]["hooks"][0]["command"], herdr.HOOK)
        self.assertEqual(target.read_bytes(), original)

    def test_disabling_with_linked_claude_settings_still_cleans_menu_and_codex(self):
        """One user-owned symlink cannot block cleanup of the other valid profile files."""
        from agent_box.errors import HerdrApplyError
        cfg = Config()
        self.enterContext(mock.patch.object(paths, "STATE_ROOT", self.root / "state"))
        self.enterContext(mock.patch.object(runtime, "CODEX_HOME", self.root / "codex"))
        self.enterContext(mock.patch.object(runtime, "CLAUDE_HOME", self.root / "claude"))
        runtime.apply_desktop_settings(cfg, first_use=True)
        settings = runtime.CLAUDE_HOME / "settings.json"
        owned = settings.read_bytes()
        current = settings.with_suffix(".saved")
        settings.rename(current)
        settings.symlink_to(current)
        cfg.host.herdr_desktop = False
        marker = herdr.activation_marker(runtime.CODEX_HOME, runtime.CLAUDE_HOME)
        with self.assertRaisesRegex(HerdrApplyError, "preserved .*settings.json"):
            runtime.apply_desktop_settings(cfg)
        self.assertTrue(settings.is_symlink())
        self.assertEqual(current.read_bytes(), owned)
        self.assertTrue(marker.exists())
        self.assertEqual(json.loads(self.path.read_bytes())["programs"], {})
        self.assertEqual(json.loads((runtime.CODEX_HOME / "hooks.json").read_bytes()), {})
        settings.unlink()
        current.rename(settings)
        runtime.apply_desktop_settings(cfg)
        self.assertFalse(marker.exists())
        self.assertNotIn(herdr.HOOK, settings.read_text())

    def test_optional_marker_failure_leaves_ordinary_claude_settings_refresh_available(self):
        """A hidden profile cannot stop updates to ordinary host integrations or remove Desktop hooks."""
        from agent_box.errors import HerdrApplyError
        cfg = Config()
        self.enterContext(mock.patch.object(paths, "STATE_ROOT", self.root / "state"))
        self.enterContext(mock.patch.object(runtime, "CODEX_HOME", self.root / "codex"))
        self.enterContext(mock.patch.object(runtime, "CLAUDE_HOME", self.root / "claude"))
        runtime.apply_desktop_settings(cfg, first_use=True)
        paths_before = (self.path, runtime.CODEX_HOME / "hooks.json")
        contents = [path.read_bytes() for path in paths_before]
        cfg.agents.claude.statusline.enabled = True
        with (mock.patch.object(herdr, "registration_state", side_effect=HerdrApplyError("profile inaccessible")),
              self.assertRaisesRegex(HerdrApplyError, "profile inaccessible")):
            runtime.apply_desktop_settings(cfg)
        settings = json.loads((runtime.CLAUDE_HOME / "settings.json").read_bytes())
        self.assertEqual(settings["statusLine"]["command"], "agent-box statusline")
        self.assertEqual(settings["hooks"]["SessionStart"][0]["hooks"][0]["command"], herdr.HOOK)
        self.assertEqual([path.read_bytes() for path in paths_before], contents)

    def test_disable_stops_the_remaining_settings_writes_after_a_byte_identical_save(self):
        """An editor's replacement inode stays named even if all the saved bytes match."""
        from agent_box.errors import HerdrApplyError
        self.enterContext(mock.patch.object(paths, "STATE_ROOT", self.root / "state"))
        self.enterContext(mock.patch.object(runtime, "CODEX_HOME", self.root / "codex"))
        self.enterContext(mock.patch.object(runtime, "CLAUDE_HOME", self.root / "claude"))
        files = (runtime.CLAUDE_HOME / "settings.json", runtime.CODEX_HOME / "hooks.json", self.path)
        exchange = atomicio._exchange_files
        for index, conflict in enumerate(files):
            with self.subTest(file=conflict.name):
                cfg = Config()
                runtime.apply_desktop_settings(cfg, first_use=True)
                marker = herdr.activation_marker(runtime.CODEX_HOME, runtime.CLAUDE_HOME)
                remaining = (*files[index + 1:], marker)
                original = [(path.stat().st_ino, path.read_bytes()) for path in remaining]
                cfg.host.herdr_desktop = False
                editor_inode = None
                contents = conflict.read_bytes()

                def save_before_exchange(staged, destination):
                    nonlocal editor_inode
                    if destination == conflict and editor_inode is None:
                        previous = conflict.stat()
                        edit = conflict.with_name("editor-save.json")
                        edit.write_bytes(contents)
                        edit.chmod(previous.st_mode & 0o7777)
                        os.utime(edit, ns=(previous.st_atime_ns, previous.st_mtime_ns))
                        editor_inode = edit.stat().st_ino
                        edit.replace(conflict)
                    exchange(staged, destination)

                with (mock.patch.object(atomicio, "_exchange_files", side_effect=save_before_exchange),
                      self.assertRaisesRegex(HerdrApplyError, "changed during apply")):
                    runtime.apply_desktop_settings(cfg)
                self.assertEqual(conflict.read_bytes(), contents)
                self.assertEqual(conflict.stat().st_ino, editor_inode)
                self.assertEqual([(path.stat().st_ino, path.read_bytes()) for path in remaining], original)

    def test_codex_hooks_moved_after_lookup_are_not_recreated(self):
        """The same file observed by the Codex hook check must be the one read and updated."""
        from agent_box.errors import SharedFileConflict
        hooks = self.root / "hooks.json"
        moved = self.root / "editor-backup.json"
        original = b'{"personal":true}\n'
        hooks.write_bytes(original)
        lstat = Path.lstat

        def editor_save(path, *args, **kwargs):
            observed = lstat(path, *args, **kwargs)
            if path == hooks and not moved.exists():
                hooks.rename(moved)
            return observed

        with (mock.patch.object(Path, "lstat", editor_save),
              self.assertRaisesRegex(SharedFileConflict, "changed during apply")):
            herdr.reconcile_codex_hooks(True, self.root)
        self.assertFalse(hooks.exists())
        self.assertEqual(moved.read_bytes(), original)

    def test_disable_keeps_unreadable_settings_and_cleans_independent_entries(self):
        """A transient read failure in Claude must not leave the App and Codex registrations installed."""
        import errno
        from agent_box.errors import HerdrApplyError
        cfg = Config()
        self.enterContext(mock.patch.object(paths, "STATE_ROOT", self.root / "state"))
        self.enterContext(mock.patch.object(runtime, "CODEX_HOME", self.root / "codex"))
        self.enterContext(mock.patch.object(runtime, "CLAUDE_HOME", self.root / "claude"))
        runtime.apply_desktop_settings(cfg, first_use=True)
        settings = runtime.CLAUDE_HOME / "settings.json"
        original = settings.read_bytes()
        read = Path.read_bytes

        def read_bytes(path):
            if path.parent == Path("/proc/self/fd") and path.samefile(settings):
                raise PermissionError(errno.EACCES, "Permission denied", str(path))
            return read(path)

        cfg.host.herdr_desktop = False
        with (mock.patch.object(Path, "read_bytes", read_bytes),
              self.assertRaisesRegex(HerdrApplyError, "Permission denied") as err):
            runtime.apply_desktop_settings(cfg)
        marker = herdr.activation_marker(runtime.CODEX_HOME, runtime.CLAUDE_HOME)
        self.assertTrue(marker.is_file())
        self.assertIn(str(settings), str(err.exception))
        self.assertNotIn("/proc/self/fd/", str(err.exception))
        self.assertEqual(settings.read_bytes(), original)
        self.assertEqual(json.loads(self.path.read_bytes())["programs"], {})
        self.assertEqual(json.loads((runtime.CODEX_HOME / "hooks.json").read_bytes()), {})
        runtime.apply_desktop_settings(cfg)
        self.assertFalse(marker.exists())

    def test_disabling_after_switching_claude_homes_cleans_app_and_codex_despite_read_failure(self):
        """The new triple's marker cannot decide ownership of the App profile or Codex home."""
        import errno
        from agent_box.errors import HerdrApplyError
        cfg = Config()
        self.enterContext(mock.patch.object(paths, "STATE_ROOT", self.root / "state"))
        self.enterContext(mock.patch.object(runtime, "CODEX_HOME", self.root / "codex"))
        self.enterContext(mock.patch.object(runtime, "CLAUDE_HOME", self.root / "claude"))
        runtime.apply_desktop_settings(cfg, first_use=True)
        alternate = self.root / "alternate-claude"
        alternate.mkdir()
        settings = alternate / "settings.json"
        settings.write_text("{}\n")
        read = Path.read_bytes

        def read_bytes(path):
            if path.parent == Path("/proc/self/fd") and path.samefile(settings):
                raise PermissionError(errno.EACCES, "Permission denied", str(path))
            return read(path)

        cfg.host.herdr_desktop = False
        with (mock.patch.object(runtime, "CLAUDE_HOME", alternate),
              mock.patch.object(Path, "read_bytes", read_bytes),
              self.assertRaisesRegex(HerdrApplyError, "Permission denied") as err):
            self.assertFalse(herdr.activation_marker(runtime.CODEX_HOME, alternate).exists())
            runtime.apply_desktop_settings(cfg)
        self.assertIn(str(settings), str(err.exception))
        self.assertEqual(settings.read_text(), "{}\n")
        self.assertEqual(json.loads(self.path.read_bytes())["programs"], {})
        self.assertEqual(json.loads((runtime.CODEX_HOME / "hooks.json").read_bytes()), {})

    def test_broken_menu_does_not_block_launch_or_recovery(self):
        """A kept conversation can recover while first-use menu registration is pending."""
        from agent_box import upgrades
        config = Config()
        self.enterContext(mock.patch.object(paths, "STATE_ROOT", self.root))
        self.enterContext(mock.patch.object(runtime, "CLAUDE_HOME", self.root / "claude"))
        self.enterContext(mock.patch.object(runtime, "CODEX_HOME", self.root / "codex"))
        self.enterContext(mock.patch.object(upgrades, "PACKAGE_APPLY_LOCK", self.root / "lock"))
        self.enterContext(mock.patch.object(runtime, "load_config", return_value=config))
        self.enterContext(mock.patch.object(runtime, "inside_box", return_value=False))
        self.enterContext(mock.patch.object(runtime, "interactive_terminal", return_value=True))
        self.enterContext(mock.patch.object(herdr, "terminal", return_value=True))
        self.enterContext(mock.patch.object(herdr, "terminal_created", return_value=123))
        self.path.write_text("broken")
        with mock.patch.object(runtime, "warn") as warning:
            self.assertTrue(runtime.desktop_launch(config, "claude", []))
            self.assertIn(str(self.path), warning.call_args.args[0])
        self.assertEqual(self.path.read_text(), "broken")
        marker = herdr.activation_marker(runtime.CODEX_HOME, runtime.CLAUDE_HOME)
        self.assertTrue(herdr.registration_state(marker)["pending"])
        with (mock.patch.object(herdr, "recovering", return_value=True),
              mock.patch.object(herdr, "registration_deferred", return_value=False),
              mock.patch.object(runtime, "apply_config", side_effect=AssertionError("recovery retried menu registration"))):
            self.assertEqual(runtime.desktop_launch(config, "claude", ["--resume", "original"]), 123)
        self.assertTrue(herdr.registration_state(marker)["pending"])
        self.assertEqual(self.path.read_text(), "broken")
        self.path.write_text("{}")
        self.assertTrue(runtime.desktop_launch(config, "claude", []))
        self.assertIn("agent-box-claude-box", self.path.read_text())

    def test_failed_default_profile_refresh_keeps_the_last_applied_identity(self):
        """Repairing the menu must make the next package refresh retryable."""
        from agent_box.errors import HerdrApplyError
        self.enterContext(mock.patch.object(paths, "STATE_ROOT", self.root / "state"))
        self.enterContext(mock.patch.object(runtime, "CLAUDE_HOME", self.root / "claude"))
        self.enterContext(mock.patch.object(runtime, "CODEX_HOME", self.root / "codex"))
        config = Config()
        runtime.apply_desktop_settings(config, first_use=True)
        marker = herdr.activation_marker(runtime.CODEX_HOME, runtime.CLAUDE_HOME)
        previous = marker.read_bytes()
        self.path.write_text("broken")
        with self.assertRaises(HerdrApplyError):
            runtime.apply_desktop_settings(config, first_use=True)
        self.assertEqual(marker.read_bytes(), previous)

    def test_registry_replaced_after_exchange_aborts_apply(self):
        """A successful refresh must still own the installed settings at verification."""
        self.path.write_text("{}")
        exchange = atomicio._exchange_files

        def save(staged, path):
            exchange(staged, path)
            edit = self.root / "editor-save"
            edit.write_text('{"personal": true}')
            os.replace(edit, path)

        with mock.patch.object(atomicio, "_exchange_files", side_effect=save):
            with self.assertRaisesRegex(AgentBoxError, "changed during apply"):
                herdr.reconcile(True)
        self.assertEqual(json.loads(self.path.read_bytes()), {"personal": True})

    def settings_access_acl(self, named_permission=4):
        import errno
        import struct

        acl = "system.posix_acl_access"
        # The test can run in a user namespace that maps only the current UID.
        entries = [(1, 6, 0xffffffff), (2, named_permission, os.getuid()), (4, 0, 0xffffffff),
                   (16, 4, 0xffffffff), (32, 0, 0xffffffff)]
        value = struct.pack("<I", 2) + b"".join(struct.pack("<HHI", *entry) for entry in entries)
        try:
            os.setxattr(self.path, acl, value)
        except OSError as exc:
            if exc.errno == errno.EOPNOTSUPP:
                self.skipTest("fixture filesystem does not support access ACLs")
            raise
        return acl, value

    def test_shared_settings_keep_the_named_acl_and_its_mask(self):
        """The ACL's mask must never become a read grant for the owning group."""
        self.path.write_text("{}")
        acl, value = self.settings_access_acl()
        original = self.path.stat()
        self.assertEqual(original.st_mode & 0o777, 0o640)
        with mock.patch.object(atomicio.os, "setxattr", side_effect=PermissionError("fixture denied")):
            with self.assertRaisesRegex(AgentBoxError, "fixture denied"):
                herdr.reconcile(True)
        self.assertEqual(self.path.read_bytes(), b"{}")
        self.assertEqual(self.path.stat().st_ino, original.st_ino)
        self.assertEqual(os.getxattr(self.path, acl), value)

        herdr.reconcile(True)
        self.assertIn("agent-box-codex-host", json.loads(self.path.read_bytes())["programs"])
        self.assertEqual(os.getxattr(self.path, acl), value)
        self.assertEqual(self.path.stat().st_mode, original.st_mode)

    def test_acl_edit_with_unchanged_mode_during_exchange_is_preserved(self):
        """An editor can change named permissions without changing bytes, mode or mtime."""
        self.path.write_text("{}")
        self.settings_access_acl()
        updated = []
        exchange = atomicio._exchange_files
        before = self.path.stat()

        def edit(staged, path):
            if path.stat().st_ino == before.st_ino:
                updated[:] = self.settings_access_acl(0)
            exchange(staged, path)

        with (mock.patch.object(atomicio, "_exchange_files", side_effect=edit),
              self.assertRaisesRegex(AgentBoxError, "changed during apply")):
            herdr.reconcile(True)
        self.assertEqual(self.path.read_bytes(), b"{}")
        self.assertEqual(self.path.stat().st_ino, before.st_ino)
        acl, value = updated
        self.assertEqual(os.getxattr(self.path, acl), value)

    def test_editor_write_to_displaced_inode_during_destination_check_is_preserved(self):
        """An existing writable descriptor can change the displaced file while we verify its replacement."""
        self.path.write_text("{}")
        compare = atomicio._matches_exchanged_file
        with self.path.open("r+b", buffering=0) as editor:
            def save(path, expected, contents, attributes):
                if path == self.path:
                    editor.seek(0)
                    editor.write(b'{"personal": true}')
                return compare(path, expected, contents, attributes)
            with (mock.patch.object(atomicio, "_matches_exchanged_file", side_effect=save),
                  self.assertRaisesRegex(AgentBoxError, "changed")):
                herdr.reconcile(True)
        self.assertEqual(json.loads(self.path.read_bytes()), {"personal": True})

    def test_native_provider_environment_selects_account_and_tenant_at_recovery(self):
        """An unchanged native config can route to a different account after a shell restart."""
        (self.root / "config.toml").write_text(
            '[model_providers.test]\nenv_key = "MY_ACCOUNT"\n'
            '[model_providers.test.env_http_headers]\nTenant = "MY_TENANT"\n')
        env = {"CODEX_HOME": str(self.root), "MY_ACCOUNT": "first", "MY_TENANT": "first"}
        original = herdr.provider_settings("codex", self.root, env)
        self.assertTrue(original)
        for name in ("MY_ACCOUNT", "MY_TENANT"):
            self.assertNotEqual(original, herdr.provider_settings("codex", self.root, env | {name: "other"}))

    def test_pty_session_owner_distinguishes_copied_core_coordinates(self):
        """A new PTY can inherit every Core variable from a parent on another terminal."""
        import pty
        pid, master = pty.fork()
        if not pid:
            try:
                correct = herdr.owns_terminal(os.getpid()) and not herdr.owns_terminal(os.getppid())
                background = os.fork()
                if not background:
                    os.setpgid(0, 0)
                    os._exit(1 if herdr.owns_terminal(os.getsid(0)) else 0)
                _, result = os.waitpid(background, 0)
                correct = correct and os.waitstatus_to_exitcode(result) == 0
                os._exit(0 if correct else 1)
            except BaseException:
                os._exit(2)
        try:
            _, status = os.waitpid(pid, 0)
            self.assertEqual(os.waitstatus_to_exitcode(status), 0)
        finally:
            os.close(master)

    def test_no_daemon_checks_the_admitted_executable_and_preserves_remote_clients(self):
        """A box can run another CLI version and Remote Control has its own private server."""
        command = ["codex", "--", "two words"]
        with mock.patch("subprocess.run", return_value=subprocess.CompletedProcess([], 0, b"  --no-daemon\n")) as probe:
            env = {runtime.host_k3s.CHILD_ENV: "internal", "PATH": "/provider"}
            isolated = herdr.codex_args(command, env=env)
            self.assertEqual(probe.call_args.kwargs["env"], {"PATH": "/provider"})
            self.assertIn(runtime.host_k3s.CHILD_ENV, env)
            self.assertEqual(probe.call_args.args[0], ["codex", "--help"])
            self.assertEqual(isolated, ["codex", "--no-daemon", "--", "two words"])
            self.assertEqual(herdr.codex_args(isolated), isolated)
            remote = ["codex", "--remote=unix:///tmp/sock"]
            self.assertEqual(herdr.codex_args(remote), remote)
            self.assertEqual(probe.call_count, 1)
            for literal in ("--remote", "--no-daemon"):
                self.assertEqual(herdr.codex_args(["codex", "--", literal]), ["codex", "--no-daemon", "--", literal])
                self.assertEqual(herdr.codex_args(["codex", "-m", literal]), ["codex", "--no-daemon", "-m", literal])
            with self.assertRaises(remote_control.Unavailable):
                remote_control.codex_commands(isolated)
            server, client, _ = remote_control.codex_commands(command)
            self.assertNotIn("--no-daemon", server)
            self.assertEqual(client[-2:], command[-2:])
            self.assertNotIn("--no-daemon", client)
        with mock.patch("subprocess.run", return_value=subprocess.CompletedProcess([], 0, b"older CLI")):
            self.assertEqual(herdr.codex_args(command), command)

    def test_revoked_recovery_cannot_start_a_cluster_during_preparation(self):
        """Even a recovery already inside the normal launch path must honor an explicit stop."""
        from agent_box.workspace import Workspace
        workspace = Workspace(self.root, self.root)
        self.enterContext(mock.patch.object(runtime, "STATE_ROOT", self.root))
        self.enterContext(mock.patch.object(paths, "STATE_ROOT", self.root))
        config = Config()
        config.box.k3s.enabled = True
        key = "f" * 32
        herdr.private_root().mkdir(parents=True)
        (herdr.private_root() / key).touch()
        token = herdr._replacing.set({"key": key, "scope": self.root / "revoked"})
        try:
            with mock.patch.object(runtime.k3s, "ensure") as start, self.assertRaisesRegex(AgentBoxError, "stopped"):
                runtime.prepare_k3s(config, workspace, runtime.workspace_runtime_state(workspace))
            start.assert_not_called()
        finally:
            herdr._replacing.reset(token)

    def test_private_core_environment_is_unavailable_to_helpers_and_wide_mounts(self):
        """Only the host publisher needs the token, including during box admission and helper startup."""
        endpoint = self.root / "core.sock"
        control = self.root.parent / "project" / "control.sock"
        os.environ.update(OSC7577_TOKEN="a" * 32, HC_TERMINAL_SOCKET=str(endpoint), HC_TERMINAL_ID="t10", HC_SOCKET=str(control))
        with herdr.publisher_environment():
            self.assertTrue(herdr.CORE_ENV.isdisjoint(os.environ))
            self.assertEqual(herdr.core_env()[herdr.TOKEN], "a" * 32)
            runtime.protect_mounts({"/src": (self.root.parent / "another-project", False)})
            for source in (control, control.parent):
                with self.assertRaisesRegex(AgentBoxError, "private host state"):
                    runtime.protect_mounts({"/src": (source, False)})
            for target in ("/dev", "/dev/shm", str(paths.CONTAINER_HERDR_IPC), str(paths.CONTAINER_HERDR_TMUX)):
                with self.assertRaisesRegex(AgentBoxError, "private container IPC"):
                    runtime.protect_mounts({target: (self.root.parent / "project", False)})
            (paths.XDG_STATE_HOME / "herdr-core").mkdir(parents=True, exist_ok=True)
            herdr.private_root().mkdir(parents=True)
            self.register_scope({"agent": "codex", "workspace": "1" * 16, "host": True}, "a" * 32)
            for path in (self.root, endpoint, herdr.private_root(), paths.XDG_STATE_HOME / "herdr-core",
                         paths.HOST_PRIVATE_STATE_ROOT):
                with self.subTest(path=path), self.assertRaises(AgentBoxError):
                    runtime.protect_mounts({"/src": (path, True)})
        self.assertIn(herdr.TOKEN, os.environ)

    def test_relative_menu_profile_leaves_core_mount_checks_independent(self):
        """A relative profile must leave clean projects usable without exposing Desktop state or sockets."""
        core = self.root / "core"
        config = self.root / "settings"
        project = self.root / "workspace"
        endpoint = core / "terminal.sock"
        control = core / "control.sock"
        with (mock.patch.dict(os.environ, {"HERDR_APP_HOME": ".", "XDG_CONFIG_HOME": str(config),
                                          "HC_TERMINAL_SOCKET": str(endpoint), "HC_SOCKET": str(control)}),
              mock.patch.object(paths, "STATE_ROOT", self.root / "agent-state"),
              mock.patch.object(paths, "XDG_STATE_HOME", self.root / "state"),
              herdr.publisher_environment()):
            with self.assertRaisesRegex(AgentBoxError, "absolute configuration directory"):
                herdr.reconcile(True)
            for directory in (config / "herdr-app", herdr.private_root(), paths.XDG_STATE_HOME / "herdr-core"):
                directory.mkdir(parents=True)
            runtime.protect_mounts({"/src": (project, False)})
            for path in (core, control, endpoint, endpoint.with_suffix(".holder.sock"),
                         config / "herdr-app", herdr.private_root(), paths.XDG_STATE_HOME / "herdr-core"):
                with self.subTest(path=path), self.assertRaisesRegex(AgentBoxError, "private host state"):
                    runtime.protect_mounts({"/src": (path, True)})
            with self.assertRaisesRegex(AgentBoxError, "private container IPC"):
                runtime.protect_mounts({str(paths.CONTAINER_HERDR_IPC): (project, False)})

    def test_shell_without_core_environment_protects_default_configured_and_live_addresses(self):
        """Future default sockets and an unrelated Core's custom listener remain host-only."""
        proc = self.root / "proc"
        process = proc / "123"
        (process / "fd").mkdir(parents=True)
        (process / "net").mkdir()
        (process / "exe").symlink_to("/usr/bin/herdr-core")
        (process / "cwd").symlink_to(self.root)
        (process / "fd/7").symlink_to("socket:[1234]")
        (process / "net/unix").write_text(
            "0: 2 0 00010000 0001 01 1234 relocated path/core.sock\n"
            "0: 2 0 00010000 0001 01 5678 /other/socket\n")
        runtime_dir, config_dir = self.root / "login", self.root / "config"
        config = config_dir / "herdr-core"
        config.mkdir(parents=True)
        manual_socket = self.root / "configured" / "core.sock"
        (config / "config.toml").write_text(f'socket = "{manual_socket}"\n')
        endpoints = set(herdr.running_core_sockets(proc))
        self.assertEqual(endpoints, {self.root / "relocated path/core.sock"})
        with (mock.patch.object(paths, "HOST_RUNTIME_DIR", runtime_dir),
              mock.patch.object(paths, "XDG_CONFIG_HOME", config_dir),
              mock.patch.object(paths, "STATE_ROOT", self.root / "agent-state"),
              mock.patch.object(runtime, "HOST_SESSIONS_ROOT", self.root / "host-sessions"),
              mock.patch.object(herdr, "running_core_sockets", return_value=endpoints)):
            (runtime_dir / "herdr-core").mkdir(parents=True)
            herdr.private_root().mkdir(parents=True)
            for path in (runtime_dir / "herdr-core", config, manual_socket.parent,
                         self.root / "relocated path", herdr.private_root(), paths.HOST_PRIVATE_STATE_ROOT):
                with self.subTest(path=path), self.assertRaisesRegex(AgentBoxError, "private host state"):
                    runtime.protect_mounts({"/src": (path, True)})
            runtime.protect_mounts({"/src": (self.root.parent / "ordinary-workspace", False)})

    def test_ordinary_mount_checks_include_live_app_profiles_from_a_different_login(self):
        """The App may use a different launch registry from the shell requesting a box or browser."""
        proc = self.root / "proc"
        direct = self.root / "shared" / "profile"
        inherited = self.root / "desktop-config" / "herdr-app"
        namespace = proc / "self/ns/mnt"
        namespace.parent.mkdir(parents=True)
        namespace.touch()
        for pid, directory, assignment in (("123", direct, f"HERDR_APP_HOME={direct}"),
                                           ("124", inherited, f"XDG_CONFIG_HOME={inherited.parent}")):
            directory.mkdir(parents=True)
            process = proc / pid
            process.mkdir(parents=True)
            (process / "exe").symlink_to("/usr/bin/herdr-app")
            (process / "environ").write_bytes(os.fsencode(assignment) + b"\0OTHER_SETTING=fixture\0")
            (process / "ns").mkdir()
        os.link(namespace, proc / "123/ns/mnt")
        (proc / "124/ns/mnt").touch()
        seen = set(herdr.running_app_directories(proc))
        self.assertEqual(seen, {direct, inherited})
        self.assertEqual(list(herdr.running_app_directories(proc, host_only=True)), [direct])
        with (mock.patch.dict(os.environ, {"HERDR_APP_HOME": str(self.root / "default")}),
              mock.patch.object(herdr, "running_app_directories", return_value=seen)):
            runtime.protect_mounts({"/project": (self.root / "allowed", False)})
            for directory in seen:
                with self.subTest(directory=directory), self.assertRaisesRegex(AgentBoxError, "private host state"):
                    runtime.protect_mounts({"/project": (directory.parent, False)})

    def test_first_launch_registers_and_remembers_the_running_apps_independent_profile(self):
        """Core's environment can lack the App profile, including during later cleanup."""
        from agent_box import upgrades
        app = self.root / "running-app"
        fallback = self.root / "env-config/herdr-app"
        fallback.mkdir(parents=True)
        untouched = fallback / "programs.json"
        untouched.write_text('{"programs":{"mine":{"run":["shell"]}}}')
        original = untouched.read_bytes()
        config = Config()
        codex, claude = self.root / "codex", self.root / "claude"
        self.enterContext(mock.patch.dict(os.environ, {"XDG_CONFIG_HOME": str(fallback.parent)}, clear=True))
        self.enterContext(mock.patch.object(paths, "XDG_CONFIG_HOME", fallback.parent))
        self.enterContext(mock.patch.object(runtime, "CODEX_HOME", codex))
        self.enterContext(mock.patch.object(runtime, "CLAUDE_HOME", claude))
        self.enterContext(mock.patch.object(upgrades, "PACKAGE_APPLY_LOCK", self.root / "apply.lock"))
        self.enterContext(mock.patch.object(runtime, "load_config", return_value=config))
        self.enterContext(mock.patch.object(runtime, "inside_box", return_value=False))
        self.enterContext(mock.patch.object(runtime, "interactive_terminal", return_value=True))
        self.enterContext(mock.patch.object(herdr, "terminal", return_value=True))
        self.enterContext(mock.patch.object(herdr, "terminal_created", return_value=123))
        with mock.patch.object(herdr, "running_app_directories", return_value=[app]) as discovered:
            self.assertEqual(runtime.desktop_launch(config, "codex", []), 123)
        discovered.assert_called_once_with(host_only=True)
        programs = paths.herdr_programs(app)
        self.assertEqual(set(json.loads(programs.read_bytes())["programs"]), {key for key, _ in herdr._programs()})
        marker = herdr.activation_marker(codex, claude, app_dir=app)
        self.assertEqual(herdr.registration_state(marker)["app_dir"], str(app))
        self.assertEqual(untouched.read_bytes(), original)
        with mock.patch.object(herdr, "running_app_directories", return_value=[]):
            self.assertEqual(herdr.registration_app_dir(codex, claude), app)
            config.host.herdr_desktop = False
            runtime.apply_desktop_settings(config)
        self.assertEqual(json.loads(programs.read_bytes())["programs"], {})
        self.assertFalse(marker.exists())
        self.assertEqual(untouched.read_bytes(), original)

    def test_native_status_query_fragmentation_and_child_attribution(self):
        """Splitting an escape sequence at any byte must preserve state and ordinary terminal text."""
        from agent_box.herdr_pane import CAPABILITIES, END, OPEN, Reports
        raw = (b"hello" + OPEN + b"?" + END + OPEN + b"state=working\x07" +
               OPEN + b"state=blocked:kind=question:id=child" + END +
               OPEN + b"state=made-up\x07" + OPEN + b"state=done:id=bad\x1b[31m\x07bye")
        for width in range(1, len(raw) + 1):
            incoming = bytearray()
            reports = Reports("claude")
            output = b"".join(reports.feed(raw[n:n + width], incoming) for n in range(0, len(raw), width))
            self.assertEqual(incoming, CAPABILITIES)
            reports.request_replay()
            replay = reports.replay()
            self.assertIn(b"state=working:app=claude-code", replay)
            self.assertIn(b"state=blocked:app=claude-code:kind=question:id=child", replay)
            self.assertEqual(reports.replay(), b"")
            self.assertIn(b"state=blocked:app=claude-code:kind=question:id=child", output)
            self.assertTrue(output.startswith(b"hello") and output.endswith(b"bye"))
            self.assertNotIn(b"made-up", output)
            self.assertNotIn(b"bad", output)

    def test_minimax_permission_report_is_attributed_to_the_admitted_pane(self):
        """An untrusted status field cannot claim another provider's identity after attach."""
        from agent_box.herdr_pane import END, OPEN, Reports, passthrough_frame
        reports = Reports("mcode")
        raw = OPEN + b"state=blocked:kind=permission:app=codex" + END
        expected = passthrough_frame(b"state=blocked:app=mcode:kind=permission")
        self.assertEqual(reports.feed(raw, bytearray()), expected)
        reports.request_replay()
        self.assertEqual(reports.replay(), passthrough_frame(b"state=clear") + expected)

    def test_replay_clears_a_finished_child_for_every_new_client(self):
        """An ordinary attachment can precede the Desktop terminal that still shows an old child."""
        from agent_box.herdr_pane import END, OPEN, Reports, passthrough_frame
        reports = Reports("codex")
        for body in (b"state=working", b"state=blocked:id=a", b"state=blocked:id=b", b"state=clear:id=a"):
            reports.feed(OPEN + body + END, bytearray())
        for _ in range(2):
            reports.request_replay()
            replay = reports.replay()
            self.assertTrue(replay.startswith(passthrough_frame(b"state=clear")))
            self.assertIn(b"state=working:app=codex", replay)
            self.assertIn(b"state=blocked:app=codex:id=b", replay)
            self.assertNotIn(b":id=a", replay)
            self.assertEqual(reports.replay(), b"")

    def test_box_exec_failure_keeps_the_original_resume_plan_and_closes_provider_admission(self):
        """A failed Podman exec cannot consume the old plan or start a late orphaned replacement."""
        from io import BytesIO
        from types import SimpleNamespace
        old, new = "1" * 32, "2" * 32
        self.enterContext(mock.patch.object(paths, "STATE_ROOT", self.root))
        herdr.private_root().mkdir(parents=True)
        (herdr.private_root() / old).touch()
        scope = self.register_scope({"agent": "codex", "workspace": "1" * 16, "host": False}, old)
        token = herdr._replacing.set({"key": old, "scope": scope})
        self.addCleanup(herdr._replacing.reset, token)
        gate = SimpleNamespace(stdin=BytesIO(), stderr=BytesIO())
        with (mock.patch("select.select", return_value=([gate.stderr], [], [])),
              mock.patch.object(herdr, "publish", return_value=True) as publish, self.assertRaisesRegex(AgentBoxError, "did not start")):
            herdr.admit_box_provider(gate, new, self.root)
        publish.assert_called_once_with(old, self.root)
        self.assertTrue(gate.stdin.closed and gate.stderr.closed)
        self.assertTrue((herdr.private_root() / old).is_file())

    def test_box_resume_checks_writable_code_and_signs_an_isolated_host_entry(self):
        """Neither a writable editable checkout nor a writable PATH target can become a Core host command."""
        import base64
        src = self.root / "source" / "agent_box"
        src.mkdir(parents=True)
        entry = src / "__main__.py"
        entry.touch()
        bin_directory = self.root / "host-bin"
        bin_directory.mkdir()
        writable = self.root / "workspace"
        writable.mkdir()
        candidate = writable / "agent-box"
        candidate.touch()
        self.enterContext(mock.patch.object(paths, "PACKAGE_ROOT", src))
        self.enterContext(mock.patch.object(paths, "HOST_LAUNCHER", entry))
        self.enterContext(mock.patch.object(paths, "STATE_ROOT", self.root / "state"))
        self.enterContext(mock.patch.object(paths, "public_launcher", return_value=candidate))
        self.enterContext(mock.patch.dict(os.environ, {"PATH": str(bin_directory), herdr.TOKEN: "b" * 32}))
        mounts = [{"Type": "bind", "RW": True, "Source": str(writable)},
                  {"Type": "bind", "RW": False, "Source": str(src.parent)}]
        container = {"Mounts": mounts}
        launch = herdr.isolated_box_launcher(container)
        self.assertIn(f"PATH={bin_directory}", launch)
        self.assertIn(f"AGENT_BOX_STATE_DIR={self.root / 'state'}", launch)
        self.assertEqual(launch[-3:], ["-I", "-S", str(entry)])
        mounts[1]["RW"] = True
        self.assertIsNone(herdr.isolated_box_launcher(container))
        mounts[1]["RW"] = False
        alias = bin_directory / "podman"
        alias.symlink_to(candidate)
        self.assertIsNone(herdr.isolated_box_launcher(container))
        alias.unlink()

        key = "a" * 32
        receipt = herdr.private_root() / key
        receipt.parent.mkdir(parents=True)
        record = {"agent": "codex", "workspace": "1" * 16, "host": False, "resume_launcher": launch}
        receipt.write_text(json.dumps(record))
        self.register_scope(record, key)
        with mock.patch("os.write", side_effect=lambda fd, content: len(content)) as write:
            self.assertTrue(herdr.publish(key, writable))
            wire = write.call_args.args[1]
            payload = wire.split(b":argv=", 1)[1].split(b":cwd=", 1)[0]
            self.assertEqual([base64.b64decode(arg).decode() for arg in payload.split(b",")],
                             [*launch, "_herdr-restore", key])
        from agent_box.launch_options import LaunchOptions
        from agent_box.workspace import Workspace
        record = {"host": False, "created_ms": 123}
        receipt.write_text(json.dumps(record))
        with mock.patch("os.write") as write, mock.patch.object(herdr.subprocess, "Popen") as spawn:
            herdr.observe(key, record)
            herdr.publish_initial(key, "codex", Workspace(writable, writable), LaunchOptions())
            write.assert_not_called()
            spawn.assert_not_called()
        self.assertFalse(receipt.exists())

        bundle = paths.STATE_ROOT / "runtime/launcher" / ("d" * 64) / "agent_box"
        bundle.mkdir(parents=True)
        (bundle / "__main__.py").touch()
        mounts[1]["RW"] = True
        mounts.append({"Type": "bind", "Source": str(bundle), "RW": False,
                       "Destination": str(paths.CONTAINER_LAUNCHER_ROOT / "agent_box")})
        with mock.patch.object(herdr.shutil, "which", return_value=str(bin_directory / "podman")):
            observer = herdr.box_observer_launcher(container, bundle)
        self.assertEqual(observer[-1], str(bundle / "__main__.py"))
        record["box_observer_launcher"] = observer
        receipt.write_text(json.dumps(record))
        with mock.patch("os.write") as write, mock.patch.object(herdr.subprocess, "Popen") as spawn:
            herdr.observe(key, record)
            herdr.publish_initial(key, "codex", Workspace(writable, writable), LaunchOptions())
            self.assertEqual(spawn.call_args.args[0], [*observer, "_herdr-watch", key])
            write.assert_not_called()
        self.assertTrue(receipt.exists())

    def test_private_python_uses_a_verified_system_interpreter_for_recovery_only(self):
        """A user-owned uv prefix cannot bootstrap a stored command, even after revocation."""
        bundle = runtime.runtime_bundle
        private = self.root / "python"
        python = Path("/usr/bin/python3")
        if not python.exists() or python.resolve().parent != Path("/usr/bin"):
            self.skipTest("system Python is unavailable")
        with (mock.patch.object(bundle, "current_python", return_value=(private, self.root, self.root)),
              mock.patch.object(bundle, "system_bootstrap", side_effect=lambda *paths: private not in paths),
              mock.patch.dict(os.environ, {"PATH": os.defpath})):
            with mock.patch.object(bundle.subprocess, "run", return_value=subprocess.CompletedProcess([], 0)) as probe:
                launch, _, reserved = herdr.protected_launchers([], None)
                self.assertEqual(probe.call_args.args[0][:3], [str(python.resolve()), "-I", "-S"])
                self.assertEqual(probe.call_args.kwargs["env"], {})
            self.assertIn(str(python.resolve()), launch)
            self.assertIn("/usr", reserved)
            self.assertNotIn(str(private), launch)
            exposed = {"Type": "bind", "RW": True, "Source": "/usr/lib"}
            with mock.patch.object(bundle.subprocess, "run", return_value=subprocess.CompletedProcess([], 0)):
                self.assertEqual(herdr.protected_launchers([exposed], None), (None, None, []))
            with mock.patch.object(bundle.subprocess, "run", return_value=subprocess.CompletedProcess([], 1)):
                self.assertEqual(herdr.protected_launchers([], None), (None, None, []))
            with (mock.patch.object(bundle, "system_bootstrap", return_value=False),
                  mock.patch.object(bundle.subprocess, "run") as attempt):
                self.assertEqual(herdr.protected_launchers([], None), (None, None, []))
                attempt.assert_not_called()

    def test_recovery_bundle_and_executable_dependencies_are_protected_for_the_scope_lifetime(self):
        """An unrelated writable mount must not be able to change a saved Core command."""
        checkout = self.root / "checkout"
        source = checkout / "agent_box"
        source.mkdir(parents=True)
        entry = source / "__main__.py"
        entry.write_text("original\n")
        tools = self.root / "tools"
        tools.mkdir()
        with (mock.patch.object(paths, "PACKAGE_ROOT", source),
              mock.patch.dict(os.environ, {"PATH": str(tools), "HERDR_APP_HOME": str(self.root / "app")})):
            exposed = {"Type": "bind", "RW": True, "Source": str(checkout)}
            self.assertEqual(herdr.protected_launchers([exposed], None), (None, None, []))
            launcher, _, dependencies = herdr.protected_launchers([], None)
            protected_entry = Path(launcher[-1])
            self.assertTrue(protected_entry.is_relative_to(paths.host_private_state()))
            self.assertIn(str(tools), dependencies)
            entry.write_text("edited\n")
            self.assertEqual(protected_entry.read_text(), "original\n")
            replacement, _, _ = herdr.protected_launchers([exposed], None, previous_launcher=launcher)
            self.assertEqual(replacement, launcher)
            record = {"agent": "codex", "workspace": "1" * 16, "host": True}
            scope = self.register_scope(record, "a" * 32)
            scope.write_text(json.dumps(dependencies))
            runtime.protect_mounts({"/project": (checkout, False), "/tools": (tools, True)})
            with self.assertRaisesRegex(AgentBoxError, "overlaps a host recovery executable"):
                runtime.protect_mounts({"/tools": (tools, False)})
            scope.unlink()
            runtime.protect_mounts({"/tools": (tools, False)})

    def test_standalone_codex_packages_shielded_and_unrelated_path_links_ignored(self):
        """A host Codex standalone binary under ~/.codex/packages stays protected read-only in boxes without blocking box launches, and unrelated PATH symlinks are not reserved."""
        from agent_box.config import Config
        from agent_box.workspace import Workspace

        codex_home = runtime.CODEX_HOME
        binary = codex_home / "packages" / "standalone" / "releases" / "0.178.0" / "bin" / "codex"
        binary.parent.mkdir(parents=True)
        binary.write_text("#!/bin/sh\n")
        unrelated = self.root / "unrelated-app" / "retroarch"
        unrelated.parent.mkdir(parents=True)
        unrelated.write_text("#!/bin/sh\n")
        tools = self.root / "tools"
        tools.mkdir()
        (tools / "codex").symlink_to(binary)
        (tools / "retroarch").symlink_to(unrelated)
        project = self.root / "workspace"
        project.mkdir()
        workspace = Workspace(project, project)
        src = self.root / "pkg" / "agent_box"
        src.mkdir(parents=True)
        (src / "__main__.py").write_text("pass\n")

        with (mock.patch.object(paths, "PACKAGE_ROOT", src),
              mock.patch.dict(os.environ, {"PATH": str(tools), "HERDR_APP_HOME": str(self.root / "app")})):
            _, _, codex_deps = herdr.protected_launchers([], None, agent="codex")
            _, _, claude_deps = herdr.protected_launchers([], None, agent="claude")
            self.assertIn(str(binary.resolve()), codex_deps)
            self.assertNotIn(str(binary.resolve()), claude_deps)
            self.assertNotIn(str(unrelated.resolve()), codex_deps)

            scope = self.register_scope({"agent": "codex", "workspace": "1" * 16, "host": True}, "a" * 32)
            scope.write_text(json.dumps(codex_deps))
            binds = runtime.workspace_binds(workspace, [], runtime.PACKAGE_ROOT, Config())
            self.assertEqual(binds[codex_home], (codex_home, False))
            self.assertEqual(binds[codex_home / "packages"], (codex_home / "packages", True))
            # Read-only ~/.codex/packages shields the reserved binary inside boxes.
            runtime.protect_mounts(binds)
            # Without the read-only shield or with an explicit writable child mount, protection still fires.
            unshielded = {k: v for k, v in binds.items() if k != codex_home / "packages"}
            with self.assertRaisesRegex(AgentBoxError, "overlaps a host recovery executable"):
                runtime.protect_mounts(unshielded)
            explicit_rw = {**binds, binary.parent: (binary.parent, False)}
            with self.assertRaisesRegex(AgentBoxError, "overlaps a host recovery executable"):
                runtime.protect_mounts(explicit_rw)
            # Box recovery launcher accepts the same rw ~/.codex + ro ~/.codex/packages pair.
            box_mounts = [
                {"Type": "bind", "RW": False, "Source": str(codex_home / "packages"), "Destination": str(codex_home / "packages")},
                {"Type": "bind", "RW": True, "Source": str(codex_home), "Destination": str(codex_home)},
            ]
            launcher, _, _ = herdr.protected_launchers(box_mounts, None, agent="codex")
            self.assertIsNotNone(launcher)

    def abandoned_host(self, agent="codex"):
        key = "a" * 32
        with mock.patch.object(paths, "STATE_ROOT", self.root / "deleted-profile"):
            record = dict(agent=agent, workspace="1" * 16, host=True, root=str(self.root / "gone"),
                          terminal="original", socket=str(self.root / "socket"), created_ms=123)
            scope = self.register_scope(record, key)
            scope.chmod(0o600)
            scope.write_text(json.dumps([str(self.root / "bin" / agent)]))
            receipt = herdr.private_root() / key
            receipt.parent.mkdir(parents=True, exist_ok=True)
            atomicio.atomic_write_json(receipt, record, 0o600)
            receipt.with_suffix(".identity").touch(mode=0o600)
        return scope, receipt

    def test_abandoned_host_revocation_targets_one_foreign_scope_without_podman(self):
        """An abandoned test can block unrelated work, but preview and repeat must not remove another scope."""
        import contextlib
        import io
        from agent_box import workspaces
        self.enterContext(mock.patch.dict(os.environ, {"HERDR_APP_HOME": str(self.root / "app")}))
        self.enterContext(mock.patch.object(runtime, "inside_box", return_value=False))
        self.enterContext(mock.patch.object(workspaces, "collect", side_effect=AssertionError))
        for agent in DESKTOP_RECOVERY_AGENTS:
            with self.subTest(agent=agent):
                scope, receipt = self.abandoned_host(agent)
                other = self.register_scope(dict(agent=agent, workspace="1" * 16, host=True), "a" * 32)
                binds = {"/tools": (self.root / "bin", False)}
                with self.assertRaisesRegex(AgentBoxError, "revoke-recovery") as failure:
                    runtime.protect_mounts(binds)
                selector = str(failure.exception).split()[-1]
                self.assertNotIn(receipt.name, str(failure.exception))
                cmd = ["revoke-recovery", selector]
                with contextlib.redirect_stdout(io.StringIO()) as output:
                    self.assertEqual(workspaces.main(cmd), 0)
                    self.assertIn("--yes", output.getvalue())
                    self.assertTrue(scope.exists())
                    with herdr.keep_recovery_dependencies((scope,)):
                        self.assertEqual(workspaces.main(cmd + ["--yes"]), 0)
                        with self.assertRaisesRegex(AgentBoxError, "still using"):
                            runtime.protect_mounts(binds)
                self.assertFalse(any(p.exists() for p in (receipt, scope, receipt.with_suffix(".identity"))))
                runtime.protect_mounts(binds)
                with self.assertRaisesRegex(AgentBoxError, "No unique"):
                    workspaces.main(cmd + ["--yes"])
                self.assertTrue(other.exists())

    def test_missing_socket_alone_or_active_ownership_prevents_revocation(self):
        """Workspace loss cannot invalidate a live or transferred terminal or a restore in progress."""
        import fcntl
        self.enterContext(mock.patch.object(runtime, "inside_box", return_value=False))
        scope, receipt = self.abandoned_host()
        selector = herdr.reservation_id(scope)
        for path in (scope, receipt):
            with path.open("rb") as handle:
                fcntl.flock(handle, fcntl.LOCK_EX)
                with self.assertRaisesRegex(AgentBoxError, "busy"):
                    herdr.revoke_abandoned_host(selector, confirm=True)
        workspace = self.root / "gone"
        workspace.mkdir()
        with self.assertRaisesRegex(AgentBoxError, "still exists"):
            herdr.revoke_abandoned_host(selector, confirm=True)
        workspace.rmdir()
        transferred = self.root / "transferred"
        transferred.touch()
        atomicio.atomic_write_json(scope.with_suffix(".terminal"),
                                   dict(socket=str(transferred), terminal="new", created_ms=124), 0o600)
        with self.assertRaisesRegex(AgentBoxError, "still exists"):
            herdr.revoke_abandoned_host(selector, confirm=True)
        self.assertTrue(scope.exists() and receipt.exists())

    def test_revocation_never_follows_a_redirected_foreign_profile(self):
        """A linked profile could select another receipt for inspection or deletion."""
        self.enterContext(mock.patch.object(runtime, "inside_box", return_value=False))
        scope, receipt = self.abandoned_host()
        moved = self.root / "other"
        receipt.parent.rename(moved)
        receipt.parent.symlink_to(moved)
        with self.assertRaisesRegex(AgentBoxError, "redirected"):
            herdr.revoke_abandoned_host(herdr.reservation_id(scope), confirm=True)
        self.assertTrue((moved / receipt.name).exists() and scope.exists())

    def test_recovery_diagnostics_hide_session_keys_on_read_and_revocation_errors(self):
        """The recovery key should stay private even if the filesystem reports it in an error."""
        self.enterContext(mock.patch.object(runtime, "inside_box", return_value=False))
        scope, receipt = self.abandoned_host()
        selector = herdr.reservation_id(scope)
        with mock.patch.object(Path, "unlink", side_effect=PermissionError(13, "denied", str(scope))):
            with self.assertRaisesRegex(AgentBoxError, selector) as failure:
                herdr.revoke_abandoned_host(selector, confirm=True)
            self.assertNotIn(receipt.name, str(failure.exception))
        scope.write_text("invalid")
        with self.assertRaisesRegex(AgentBoxError, selector) as failure:
            runtime.protect_mounts({})
        self.assertNotIn(receipt.name, str(failure.exception))

    def test_host_recorder_keeps_recovery_pinned_after_its_status_file_disappears(self):
        """The live provider must retain protection even if someone discards its temporary state tree."""
        import sys
        self.enterContext(mock.patch.object(runtime, "inside_box", return_value=False))
        scope, receipt = self.abandoned_host()
        status = self.root / "pane.status"
        command = [*runtime.helper(False), "_herdr-record", "--host-scope", str(scope), str(status), sys.executable,
                   "-c", "import sys; print('ready', flush=True); sys.stdin.read()"]
        with subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE) as pane:
            try:
                self.assertEqual(pane.stdout.readline(), b"ready\n")
                status.unlink()
                with self.assertRaisesRegex(AgentBoxError, "busy"):
                    herdr.revoke_abandoned_host(herdr.reservation_id(scope), confirm=True)
                self.assertTrue(receipt.exists())
            finally:
                pane.stdin.close()
                pane.wait(timeout=5)
        self.assertEqual(pane.returncode, 0)
        herdr.revoke_abandoned_host(herdr.reservation_id(scope), confirm=True)
        self.assertFalse(scope.exists())

    def test_status_only_pane_reuses_the_relay_without_recovery_admission(self):
        """The host relay uses the launcher's tmux even when the provider PATH omits it."""
        from agent_box import herdr_identity, herdr_pane
        self.enterContext(mock.patch.dict(os.environ, {
            "TMUX_PANE": "%7", "FIXTURE_LAUNCH_VALUE": "available", "PATH": "/provider/bin",
            herdr.HELPERS_ENV: "/host/bin/tmux",
        }))
        self.enterContext(mock.patch.object(herdr_identity, "pane_environment", side_effect=AssertionError("requested a grant")))
        with (mock.patch.object(runtime, "inside_box", return_value=False),
              mock.patch("subprocess.run", return_value=subprocess.CompletedProcess([], 0)) as tmux,
              mock.patch.object(herdr_pane, "TerminalProxy") as relay):
            relay.return_value.wait.return_value = 0
            self.assertEqual(herdr_pane.run("codex", ["--status-only", "codex"]), 0)
        self.assertTrue(all(call.args[0][0] == "/host/bin/tmux" for call in tmux.call_args_list))
        command, = relay.return_value.start.call_args.args
        self.assertEqual(command[-2:], ["_herdr-provider", "codex"])
        env = relay.return_value.start.call_args.kwargs["env"]
        self.assertEqual(env["TERM_PROGRAM"], "ghostty")
        self.assertEqual(env["FIXTURE_LAUNCH_VALUE"], "available")
        self.assertNotIn(herdr.HELPERS_ENV, env)
        self.assertIn(b"state=working", relay.call_args.kwargs["output_filter"](
            b"\x1b]7501;state=working\x1b\\", bytearray()))

    def test_box_runtime_requires_an_intact_bundle_without_writable_aliases(self):
        """A read-only collector bind cannot protect code reachable through another mount."""
        source = self.root / "source"
        source.mkdir()
        (source / "container-launcher").write_text("# disposable launcher\n")
        state = self.root / "state"
        self.enterContext(mock.patch.object(paths, "STATE_ROOT", state))
        bundle = runtime.runtime_bundle.prepare(source, state / "runtime/launcher")
        destination = paths.CONTAINER_LAUNCHER_ROOT / "agent_box"
        mounts = [
            {"Type": "bind", "Source": str(bundle), "Destination": str(destination), "RW": False},
            {"Type": "bind", "Source": str(bundle / "container-launcher"), "Destination": str(paths.CONTAINER_LAUNCHER),
             "RW": False},
        ]
        container = {"Mounts": mounts, "Config": {"Labels": {runtime.WORKSPACE_RUNTIME_LABEL: bundle.parent.name}}}
        self.assertEqual(herdr.box_runtime_package(container), bundle)
        alias = self.root / "alias"
        alias.symlink_to(state / "runtime")
        mounts.append({"Type": "bind", "Source": str(alias), "Destination": "/other", "RW": True})
        self.assertIsNone(herdr.box_runtime_package(container))
        mounts[-1]["RW"] = False
        self.assertEqual(herdr.box_runtime_package(container), bundle)
        mounts[-1]["Destination"] = str(destination / "replacement")
        self.assertIsNone(herdr.box_runtime_package(container))
        mounts.pop()
        (bundle / "unexpected.pyc").touch()
        self.assertIsNone(herdr.box_runtime_package(container))
        (bundle / "unexpected.pyc").unlink()
        (bundle / "container-launcher").write_text("# changed launcher\n")
        self.assertIsNone(herdr.box_runtime_package(container))

    def test_isolated_direct_launcher_does_not_import_from_the_package_parent(self):
        """The checked package directory is the only added source of Python modules."""
        host_root = self.root / "host"
        package = host_root / "agent_box"
        package.mkdir(parents=True)
        entry = package / "__main__.py"
        entry.write_bytes(paths.HOST_LAUNCHER.read_bytes())
        (package / "__init__.py").touch()
        (package / "cli.py").write_text(
            "import json, os, sys\ndef main():\n"
            "    names = ('AGENT_BOX_STATE_DIR', 'AGENT_BOX_CONFIG_DIR', 'CODEX_HOME', 'CLAUDE_CONFIG_DIR',\n"
            "             'MINIMAX_DATA_DIR', 'MAVIS_DATA_DIR', 'MINIMAX_PROFILE', 'AGENT_BOX_AGENTS_DIR',\n"
            "             '__MAVIS_RUNTIME_MANAGED')\n"
            "    print(json.dumps([sys.path, [os.environ.get(name) for name in names]]))\n")
        profile = self.root / "command scoped state"
        config = self.root / "command scoped config"
        codex = self.root / "command scoped Codex"
        with (mock.patch.object(paths, "PACKAGE_ROOT", package), mock.patch.object(paths, "HOST_LAUNCHER", entry),
              mock.patch.object(paths, "STATE_ROOT", profile), mock.patch.object(paths, "CONFIG_ROOT", config),
              mock.patch.dict(os.environ, {"CODEX_HOME": str(codex), "MINIMAX_DATA_DIR": str(self.root / "MiniMax"),
                                           "MINIMAX_PROFILE": "research", "MCODE_PROVIDER_API_KEY": "private",
                                           "AGENT_BOX_AGENTS_DIR": str(self.root / "shared")})):
            os.environ.pop("MAVIS_DATA_DIR", None)
            os.environ["__MAVIS_RUNTIME_MANAGED"] = "1"
            command = herdr.isolated_box_launcher({"Mounts": []}, search=os.defpath, agent="mcode")
            self.assertNotIn("MCODE_PROVIDER_API_KEY=private", command)
            output = subprocess.check_output(command, cwd=host_root, text=True, timeout=5,
                                             env={**os.environ, "AGENT_BOX_STATE_DIR": str(self.root / "Core startup state"),
                                                  "AGENT_BOX_CONFIG_DIR": str(self.root / "Core startup config"),
                                                  "CODEX_HOME": str(self.root / "Core startup Codex"),
                                                  "CLAUDE_CONFIG_DIR": str(self.root / "Core startup Claude"),
                                                  "MINIMAX_DATA_DIR": "/other", "MAVIS_DATA_DIR": "/alias",
                                                  "MINIMAX_PROFILE": "other", "AGENT_BOX_AGENTS_DIR": "/elsewhere",
                                                  "__MAVIS_RUNTIME_MANAGED": "0"})
            del os.environ["__MAVIS_RUNTIME_MANAGED"]
            ordinary = herdr.isolated_box_launcher({"Mounts": []}, search=os.defpath, agent="mcode")
            self.assertIn("--unset=__MAVIS_RUNTIME_MANAGED", ordinary)
        import_paths, values = json.loads(output)
        self.assertNotIn(str(host_root), import_paths)
        self.assertEqual(values, [str(profile), str(config), str(codex), None, str(self.root / "MiniMax"), None,
                                  "research", str(self.root / "shared"), "1"])

    def test_identity_update_does_not_retry_a_missing_collector(self):
        """Once admitted, a provider must keep turning even after its identity collector exits."""
        from agent_box import herdr_identity
        with mock.patch.object(herdr_identity.socket, "socket") as make, mock.patch.object(herdr_identity.time, "sleep") as sleep:
            client = make.return_value.__enter__.return_value
            client.connect.side_effect = FileNotFoundError()
            with self.assertRaises(FileNotFoundError):
                herdr_identity.report("a" * 32, "12345678-abcd-1234-abcd-123456789012")
            client.connect.assert_called_once()
            client.settimeout.assert_called_once_with(1)
            sleep.assert_not_called()

    def test_box_replacement_keeps_a_verifiable_owner_even_when_the_last_grant_is_lost(self):
        """The prepared exec PID lets the next recovery distinguish a live provider from a failed handoff."""
        from io import BytesIO
        from types import SimpleNamespace
        self.enterContext(mock.patch.object(paths, "STATE_ROOT", self.root))
        herdr.private_root().mkdir(parents=True)
        old, new = "1" * 32, "2" * 32
        session = "12345678-abcd-1234-abcd-123456789012"
        receipt = herdr.private_root() / old
        receipt.touch()
        identity = herdr.identity_path("claude", new)
        identity.write_bytes(herdr.identity_bytes(session, None))
        (herdr.private_root() / new).write_text("{}")
        route = herdr.route_identity({}, ())
        token = herdr._replacing.set({"key": old, "agent": "claude", "route": route})
        self.addCleanup(herdr._replacing.reset, token)
        with subprocess.Popen(["sleep", "10"]) as owner:
            stamp = herdr.process_stamp(owner.pid).removeprefix(b"\n@")
            gate = SimpleNamespace(stdin=BytesIO(), stderr=BytesIO(b"ready " + stamp + b" " + route.encode() + b"\n"))
            try:
                with (mock.patch("select.select", return_value=([gate.stderr], [], [])),
                      mock.patch.object(herdr, "check_recovery_admission"), mock.patch.object(herdr, "publish", return_value=True)):
                    herdr.admit_box_provider(gate, new, self.root)
                recovered, _, recorded = herdr.read_binding("claude", new)
                self.assertEqual(recovered, session)
                self.assertFalse(herdr.original_exited(recorded))
            finally:
                owner.terminate()
        self.assertTrue(herdr.original_exited(recorded))

    def test_boxed_recovery_rejects_the_collectors_changed_effective_route(self):
        """A lower-case proxy inherited by the collector must block the grant and preserve the old plan."""
        from io import BytesIO
        from types import SimpleNamespace
        self.enterContext(mock.patch.object(paths, "STATE_ROOT", self.root))
        directory = herdr.private_root()
        directory.mkdir(parents=True)
        old, new = "1" * 32, "2" * 32
        (directory / old).touch()
        (directory / new).write_text(json.dumps({"route": None, "root": str(self.root), "agent": "codex"}))
        overlay = {"PATH": "/work/bin:/usr/bin", "MY_ENDPOINT": "original"}
        environment = {"https_proxy": "http://original.invalid:8080"} | overlay
        route = herdr.route_identity(environment, {"MY_ENDPOINT"})
        changed_route = herdr.route_identity(environment | {"https_proxy": "http://different.invalid:8080"},
                                            {"MY_ENDPOINT"})
        self.assertNotEqual(route, herdr.route_identity(environment | {"MY_ENDPOINT": "different"}, {"MY_ENDPOINT"}))
        scope = self.register_scope({"agent": "codex", "workspace": "1" * 16, "host": False}, old)
        token = herdr._replacing.set({"key": old, "scope": scope, "agent": "codex", "route": route})
        self.addCleanup(herdr._replacing.reset, token)
        gate = SimpleNamespace(stdin=mock.Mock(), stderr=BytesIO(f"ready 42/123 {changed_route}\n".encode()))
        with (mock.patch("select.select", return_value=([gate.stderr], [], [])),
              mock.patch.object(herdr, "publish", return_value=True) as publish,
              mock.patch.object(herdr, "observe") as observe,
              mock.patch.object(paths, "public_launcher", return_value=Path("/usr/bin/agent-box")),
              self.assertRaisesRegex(AgentBoxError, "provider routing changed") as failure):
            herdr.admit_box_provider(gate, new, self.root)
        self.assertIn(herdr.launcher_command(False, str(self.root), "codex", "resume"), str(failure.exception))
        publish.assert_called_once_with(old, self.root)
        observe.assert_not_called()
        gate.stdin.write.assert_not_called()
        gate.stdin.close.assert_called_once()
        self.assertIsNone(herdr.read_receipt(directory / new)["route"])

    def test_initial_box_admission_preserves_requested_policy_and_waits_to_publish(self):
        """A new box can inherit active policy and fail before the authenticated pane exists."""
        from io import BytesIO
        from types import SimpleNamespace
        from agent_box.launch_options import LaunchOptions
        self.enterContext(mock.patch.object(paths, "STATE_ROOT", self.root))
        self.enterContext(mock.patch.dict(os.environ, {"HERDR_APP_HOME": str(self.root / "app"),
                                                       "HC_TERMINAL_ID": "t1", "HC_TERMINAL_SOCKET": "/core/socket"}))
        self.enterContext(mock.patch.object(herdr, "terminal_created", return_value=123))
        self.enterContext(mock.patch.object(herdr, "native_policy", return_value="verified"))
        observe = self.enterContext(mock.patch.object(herdr, "observe"))
        package = self.root / "runtime/launcher/digest/agent_box"
        self.enterContext(mock.patch.object(herdr, "box_runtime_package", return_value=package))
        box = self.enterContext(mock.patch.object(runtime, "inspect_workspace_container", return_value={
            "Id": "original", "HostConfig": {"IpcMode": "private"},
            "Config": {"Env": [
                f"CODEX_HOME={runtime.CODEX_HOME}",
                f"CLAUDE_CONFIG_DIR={self.root / 'claude'}",
            ]},
        }))
        workspace = SimpleNamespace(cwd=self.root, host_root=self.root, container_cwd="/work")
        spec = SimpleNamespace(name="box", admitted_id=None, policy_id="policy", base_config_hash="shape",
                               recovery_config_hash="stable",
                               extra_mounts_hash=runtime.explicit_mounts_hash([]))
        admitted, requested = Config(), Config()
        requested.box.k3s.enabled = True
        admitted.box.audio = True
        creation = {"format_version": runtime.migrations.BOX_POLICY.version, "box": {"audio": False}, "workflow_mount": True}
        self.enterContext(mock.patch.object(herdr, "box_creation_policy", return_value=creation))
        self.enterContext(mock.patch.object(runtime, "launch_config", return_value=requested))
        publish = self.enterContext(mock.patch.object(herdr, "publish", return_value=True))
        route = herdr.route_identity({}, ())
        accepted = f"podman: warning\nready 42/123 {route}\n".encode()
        for key, message, ready in (("a" * 32, b"podman: refused exec\n", False),
                                    ("b" * 32, accepted, True)):
            observe.reset_mock()
            publish.reset_mock()
            options = LaunchOptions()
            profiles = paths.mcode_state_root(runtime.STATE_ROOT, runtime.workspace_identity(workspace))
            default_home = paths.mcode_profile_home("default")
            box.return_value["Mounts"] = (
                [{"Type": "bind", "Source": str(profiles / "default"), "RW": True, "Destination": str(default_home)},
                 {"Type": "bind", "Source": str(default_home / "auth"), "RW": True, "Destination": str(default_home / "auth")}]
                if ready else []
            )
            stream = mock.Mock()
            gate = SimpleNamespace(stdin=stream, stderr=BytesIO(message))
            with mock.patch.object(herdr.subprocess, "Popen", return_value=gate):
                self.assertIs(herdr.start_record(key, "codex", workspace, admitted, options, [], "",
                                                 created_ms=123, spec=spec), gate)
            data = json.loads((herdr.private_root() / key).read_bytes())
            self.assertNotIn("mcode_state", data)
            self.assertNotIn("agy_state", data)
            self.assertTrue(data["cold"])
            self.assertEqual(data["policy"], herdr.policy(requested))
            joined = runtime.apply_box_policy(Config(), creation)
            self.assertEqual(data["effective_policy"], herdr.policy(joined))
            self.assertNotEqual(data["effective_policy"], herdr.policy(admitted))
            self.assertIsNone(data["route"])
            self.assertIn(str(package.parent), json.loads(herdr.recovery_scope(data, key).read_bytes()))
            runtime.protect_mounts({"/project": (package.parent, True)})
            with self.assertRaisesRegex(AgentBoxError, "writable and overlaps"):
                runtime.protect_mounts({"/project": (package.parent, False)})
            observe.assert_not_called()
            publish.assert_not_called()
            with mock.patch("select.select", return_value=([gate.stderr], [], [])):
                if ready:
                    herdr.admit_box_provider(gate, key, self.root)
                    self.assertEqual(stream.write.call_args_list[-1], mock.call(b"1"))
                    finalized = herdr.read_receipt(herdr.private_root() / key)
                    self.assertEqual(finalized["route"], route)
                    observe.assert_called_once_with(key, finalized)
                else:
                    with self.assertRaisesRegex(AgentBoxError, "with --no-tmux as its first option"):
                        herdr.admit_box_provider(gate, key, self.root)
                    self.assertEqual(stream.write.call_args_list, [mock.call(b"{}\n"), mock.call(b"{}\n")])
                stream.close.assert_called_once()
                self.assertTrue(gate.stderr.closed)
            self.assertEqual(herdr.identity_path("codex", key).read_bytes(), b"")

    def test_other_container_cannot_write_the_helper_used_for_box_recovery(self):
        """Reject a writable helper before asking it for provider or process evidence."""
        from types import SimpleNamespace
        from agent_box.launch_options import LaunchOptions
        package = self.root / "runtime/launcher/digest/agent_box"
        self.enterContext(mock.patch.object(paths, "STATE_ROOT", self.root))
        self.enterContext(mock.patch.object(herdr, "box_creation_policy", return_value={
            "format_version": runtime.migrations.BOX_POLICY.version, "workflow_mount": False,
        }))
        self.enterContext(mock.patch.object(herdr, "box_runtime_package", return_value=package))
        self.enterContext(mock.patch.object(runtime, "inspect_workspace_container", return_value={
            "Id": "original", "HostConfig": {"IpcMode": "private"},
        }))
        self.enterContext(mock.patch.object(runtime, "managed_container_names", side_effect=[["other-box"], []]))
        inventory = [{"Mounts": [{"Type": "bind", "Source": str(package.parent),
                                  "Destination": "/project", "RW": True}]}]
        self.enterContext(mock.patch.object(runtime.subprocess, "run", return_value=mock.Mock(
            returncode=0, stdout=json.dumps(inventory))))
        policy_probe = self.enterContext(mock.patch.object(herdr, "native_policy"))
        key = "a" * 32
        workspace = SimpleNamespace(cwd=self.root, host_root=self.root)
        with self.assertRaisesRegex(herdr.HerdrStateUnavailable, "other-box: .*writable and overlaps"):
            herdr.start_record(key, "codex", workspace, Config(), LaunchOptions(), [], "",
                               created_ms=123, spec=SimpleNamespace(name="box"))
        policy_probe.assert_not_called()
        self.assertFalse((herdr.private_root() / key).exists())
        self.assertFalse(herdr.identity_path("codex", key).exists())

    def test_box_desktop_cannot_restore_is_reported_as_optional(self):
        """An error the launch cannot fall back from would block the agent over its Desktop restore."""
        from types import SimpleNamespace
        from agent_box.launch_options import LaunchOptions
        self.enterContext(mock.patch.object(paths, "STATE_ROOT", self.root))
        self.enterContext(mock.patch.object(herdr, "box_creation_policy", return_value={
            "format_version": runtime.migrations.BOX_POLICY.version, "workflow_mount": False,
        }))
        workspace = SimpleNamespace(cwd=self.root, host_root=self.root)
        for ipc, package, reason in (("host", self.root, "private container IPC"),
                                     ("private", None, "read-only workspace launcher")):
            with (self.subTest(reason=reason),
                  mock.patch.object(herdr, "box_runtime_package", return_value=package),
                  mock.patch.object(runtime, "inspect_workspace_container",
                                    return_value={"Id": "original", "HostConfig": {"IpcMode": ipc}}),
                  self.assertRaisesRegex(herdr.HerdrStateUnavailable, reason)):
                herdr.start_record("a" * 32, "codex", workspace, Config(), LaunchOptions(), [], "",
                                   created_ms=123, spec=SimpleNamespace(name="box"))

    def test_external_panes_keep_live_receipts_without_reading_native_accounts(self):
        """Both routes must keep attach available without probing the provider's saved native login."""
        from types import SimpleNamespace
        from agent_box.launch_options import LaunchOptions
        self.enterContext(mock.patch.object(paths, "STATE_ROOT", self.root))
        self.enterContext(mock.patch.dict(os.environ, {"HC_TERMINAL_ID": "t1", "HC_TERMINAL_SOCKET": "/core/socket"}))
        self.enterContext(mock.patch.object(herdr, "native_policy", side_effect=AssertionError("read the native account")))
        self.enterContext(mock.patch.object(herdr, "box_runtime_package", return_value=self.root))
        self.enterContext(mock.patch.object(herdr, "isolated_box_launcher", return_value=["agent-box"]))
        self.enterContext(mock.patch.object(runtime, "inspect_workspace_container", return_value={
            "Id": "original", "HostConfig": {"IpcMode": "private"},
        }))
        config = Config()
        self.enterContext(mock.patch.object(runtime, "launch_config", return_value=config))
        self.enterContext(mock.patch.object(herdr, "box_creation_policy", return_value={
            "format_version": runtime.migrations.BOX_POLICY.version, "box": {}, "workflow_mount": True,
        }))
        self.enterContext(mock.patch.object(herdr, "observe"))
        self.enterContext(mock.patch.object(herdr, "publish", return_value=True))
        workspace = SimpleNamespace(cwd=self.root, host_root=self.root, container_cwd="/work")
        spec = SimpleNamespace(name="box", base_config_hash="shape", recovery_config_hash="stable",
                               extra_mounts_hash=runtime.explicit_mounts_hash([]))
        for host, key in ((True, "a" * 32), (False, "b" * 32)):
            with mock.patch.object(herdr.subprocess, "Popen") as collector:
                herdr.start_record(key, "codex", workspace, config, LaunchOptions(host=host), [], "external",
                                   created_ms=123, spec=None if host else spec)
                self.assertEqual(collector.called, not host)
            record = herdr.read_receipt(herdr.private_root() / key)
            self.assertIsNone(record["native_policy"])
            self.assertIs(record["cold"], False)
            self.assertEqual(record["api_provider"], "external")

    def test_box_pane_acknowledges_its_environment_before_waiting_for_permission_to_exec(self):
        """A delivered environment alone cannot start a replacement whose host admission was lost."""
        from concurrent.futures import ThreadPoolExecutor
        from contextlib import nullcontext
        import socket
        from agent_box import herdr_identity
        for release in (False, True):
            with ThreadPoolExecutor(1) as pool:
                client, server = socket.socketpair()
                with client, server, mock.patch.object(herdr_identity, "connection", return_value=nullcontext(client)):
                    server.settimeout(30)
                    future = pool.submit(herdr_identity.pane_environment, "codex", "a" * 32)
                    with server.makefile("rb") as stream:
                        self.assertEqual(stream.readline(), b"env\n")
                        values = {"PATH": "/provider-only", "EXAMPLE": "two\nlines"}
                        server.sendall(herdr.environment_frame(values))
                        self.assertEqual(stream.read(1), b"1")
                        self.assertFalse(future.done())
                        if release:
                            server.sendall(b"G")
                            self.assertEqual(future.result(30), values)
                        else:
                            server.shutdown(socket.SHUT_WR)
                            with self.assertRaisesRegex(AgentBoxError, "admission was interrupted"):
                                future.result(30)

    def test_identity_hook_keeps_one_root_conversation_and_refuses_conflicts(self):
        """A child thread or an unrelated UUID cannot replace a confirmed root conversation."""
        from io import BytesIO
        self.enterContext(mock.patch.dict(os.environ, {herdr.ROOT_PID_ENV: str(os.getppid())}))
        self.enterContext(mock.patch.object(runtime, "inside_box", return_value=False))
        self.enterContext(mock.patch.object(runtime, "CODEX_HOME", self.root))
        key = "f" * 32
        os.environ[herdr.RUN_ENV] = "codex/" + key
        self.enterContext(mock.patch.object(paths, "STATE_ROOT", self.root))
        identity = herdr.identity_path("codex", key)
        identity.parent.mkdir(parents=True)
        identity.touch(mode=0o600)
        (herdr.private_root() / key).write_text(json.dumps({"cwd": str(self.root)}))
        session = "12345678-abcd-1234-abcd-123456789012"

        def event(value, **extra):
            body = json.dumps({"session_id": value, "hook_event_name": "SessionStart", **extra}).encode()
            with mock.patch("sys.stdin", buffer=BytesIO(body)):
                herdr.identity_hook()

        with mock.patch.dict(os.environ, {herdr.ROOT_PID_ENV: str(os.getpid())}):
            event("a" + session[1:])
        self.assertEqual(identity.read_bytes(), b"")
        event(session, agent_id="child")
        event("../bad")
        self.assertIsNone(herdr.read_binding("codex", key)[0])
        event(session)
        event(session)
        self.assertEqual(herdr.read_binding("codex", key)[0], session)
        event("a" + session[1:])
        self.assertIsNone(herdr.read_binding("codex", key)[0])
        identity.unlink()
        target = self.root / "user"
        target.write_text("keep")
        identity.symlink_to(target)
        event(session)
        self.assertEqual(target.read_text(), "keep")

    def test_paused_or_transitioning_box_keeps_its_live_panes(self):
        """Losing an exec while Podman is paused cannot authorize cleanup or replacement."""
        for state in ("paused", "stopping", "restarting", "unknown"):
            box = {"State": {"Status": state}}
            with self.subTest(state=state), mock.patch.object(runtime, "inspect_workspace_container", return_value=box), \
                    mock.patch.object(runtime, "remove_workspace_container_then_confirm_absent") as remove:
                self.assertFalse(runtime.cleanup_workspace_container_if_idle("box", None))
                with self.assertRaisesRegex(AgentBoxError, state):
                    herdr.box_running(box)
                remove.assert_not_called()

    def test_native_login_rotation_preserves_account_but_switching_refuses_resume(self):
        """A renewed token for the same account may resume. Another account needs manual selection."""
        home = self.root / "codex"
        home.mkdir()
        def policy(account, token):
            (home / "auth.json").write_text(json.dumps({"tokens": {"account_id": account, "access_token": token}}))
            return herdr.provider_settings("codex", self.root, {"CODEX_HOME": str(home)})
        original = policy("alice", "first")
        self.assertEqual(original, policy("alice", "renewed"))
        other = self.root / "other"
        other.mkdir()
        (other / "auth.json").write_bytes((home / "auth.json").read_bytes())
        self.assertNotEqual(original, herdr.provider_settings("codex", self.root, {"CODEX_HOME": str(other)}))
        self.assertNotEqual(original, policy("bob", "renewed"))
        (home / "config.toml").write_text('cli_auth_credentials_store = "keyring"\n')
        self.assertIsNone(policy("bob", "renewed"))

    def test_claude_oauth_renewal_keeps_the_original_plan_and_shows_the_correct_resume_command(self):
        """A credential change with no bound account ID needs an exact manual route in both modes."""
        from types import SimpleNamespace
        from agent_box import usage_auth
        from agent_box.launch_options import LaunchOptions
        from agent_box.workspace import Workspace

        home = self.root / "claude"
        home.mkdir()
        credential = home / ".credentials.json"
        old_oauth = {"accessToken": "fixture-one", "refreshToken": "fixture-refresh", "expiresAt": 0}
        credential.write_text(json.dumps({"claudeAiOauth": old_oauth}))
        project = self.root / "workspace with spaces"
        project.mkdir()
        workspace = Workspace(project, project)
        config = Config()
        environment = {"CLAUDE_CONFIG_DIR": str(home)}
        self.enterContext(mock.patch.object(runtime, "CLAUDE_HOME", home))
        self.enterContext(mock.patch.object(paths, "STATE_ROOT", self.root / "state"))
        old_policy = herdr.provider_settings("claude", project, environment)
        usage_auth.refresh(credential, old_oauth, lambda *_: {
            "access_token": "fixture-two", "refresh_token": "fixture-new-refresh", "expires_in": 3600})
        self.assertNotEqual(herdr.provider_settings("claude", project, environment), old_policy)

        def boxed_policy(argv, *, input, **_kwargs):
            self.assertEqual(argv[-2:], ["_herdr-policy", "claude"])
            self.assertEqual(json.loads(input), environment)
            digest = herdr.provider_settings("claude", project, environment)
            return subprocess.CompletedProcess(argv, 0, digest.encode(), b"")

        herdr.private_root().mkdir(parents=True)
        old, new = "a" * 32, "b" * 32
        original_receipt = herdr.private_root() / old
        original_receipt.write_bytes(b"{}")
        box = {"Id": "fixture-box", "HostConfig": {"IpcMode": "private"}}
        spec = SimpleNamespace(name="fixture-box", admitted_id="fixture-box", creation_config=SimpleNamespace(_box_policy={}))
        for host in (True, False):
            scope = self.register_scope({"agent": "claude", "workspace": runtime.workspace_identity(workspace), "host": host}, old)
            previous = {"key": old, "scope": scope, "native_policy": old_policy,
                        "admitted_access": herdr.admitted_access(config), "effective_policy": herdr.policy(config)}
            token = herdr._replacing.set(previous)
            try:
                with (self.subTest(host=host),
                      mock.patch.object(runtime, "inspect_workspace_container", return_value=box),
                      mock.patch.object(runtime, "apply_box_policy", side_effect=lambda config, _: config),
                      mock.patch.object(herdr, "box_runtime_package", return_value=self.root / "isolated-package" / "agent_box"),
                      mock.patch.object(herdr.subprocess, "run", side_effect=boxed_policy) as boxed,
                      mock.patch.object(paths, "public_launcher", return_value=Path("/usr/bin/agent-box")),
                      self.assertRaisesRegex(AgentBoxError, "original account could not be verified") as refusal):
                    herdr.start_record(new, "claude", workspace, config, LaunchOptions(host=host), [], "",
                                       created_ms=123, spec=None if host else spec, route_env=environment)
                self.assertIn(herdr.launcher_command(host, str(project), "claude", "--resume"), str(refusal.exception))
                self.assertEqual(boxed.call_count, int(not host))
                self.assertEqual(original_receipt.read_bytes(), b"{}")
                self.assertFalse((herdr.private_root() / new).exists())
            finally:
                herdr._replacing.reset(token)

    def test_recovery_checks_box_creation_grants_before_runtime_or_credential_seeding(self):
        """A session that joined a box without GitLab access must never recreate it with host credentials."""
        from types import SimpleNamespace
        original = Config()
        proposed = Config()
        proposed.credentials.gitlab.config = True
        spec = SimpleNamespace(admitted_id="id", base_config_hash="same", recovery_config_hash="stable",
                               extra_mounts_hash="same",
                               creation_config=SimpleNamespace(_box_policy={"credentials": {"gitlab": {"config": False}}}))
        token = herdr._replacing.set({"agent": "codex", "host": False, "root": str(self.root),
                                      "admitted_access": herdr.admitted_access(original), "shared_policy": herdr.shared_policy(spec),
                                      "container": "id", "box_shape": ["same", "same"], "recovery_config_hash": "stable"})
        try:
            herdr.check_admitted_access(original)
            herdr.validate_shape(spec)
            spec.base_config_hash = "new-port"
            with self.assertRaisesRegex(AgentBoxError, "box settings differ"):
                herdr.validate_shape(spec)
            spec.admitted_id = "replacement"
            herdr.validate_shape(spec)
            with self.assertRaisesRegex(AgentBoxError, "credential access"):
                herdr.check_admitted_access(proposed)
            spec.creation_config._box_policy["credentials"]["gitlab"]["config"] = True
            with self.assertRaisesRegex(AgentBoxError, "box settings differ"):
                herdr.validate_shape(spec)
        finally:
            herdr._replacing.reset(token)

    def test_recovery_preserves_unavailable_git_snapshots_on_join_and_recreation(self):
        """A newly unlocked glab keyring and new Git files must not add access to a recovered conversation."""
        from contextlib import nullcontext
        from dataclasses import replace
        from agent_box.workspace import Workspace

        project = self.root / "project"
        project.mkdir()
        workspace = Workspace(project, project)
        saved = Config()
        saved.credentials.git.full_config = saved.credentials.github.config = saved.credentials.gitlab.config = True
        saved.host.herdr_desktop = True
        home = self.root / "home"
        self.enterContext(mock.patch.object(runtime, "HOST_HOME", home))
        self.enterContext(mock.patch.object(runtime, "STATE_ROOT", self.root / "state"))
        self.enterContext(mock.patch.object(paths, "STATE_ROOT", runtime.STATE_ROOT))
        self.enterContext(mock.patch.object(runtime, "inside_box", return_value=False))
        self.enterContext(mock.patch.object(runtime, "load_config", return_value=saved))
        self.enterContext(mock.patch("agent_box.project_config.load", return_value={}))
        self.enterContext(mock.patch("agent_box.personal_config.project_root", return_value=project))
        self.enterContext(mock.patch.object(runtime, "resolved_workspace", return_value=workspace))
        self.enterContext(mock.patch.object(runtime.host_podman, "require"))
        self.enterContext(mock.patch.object(runtime, "image_tool_groups", return_value=None))
        self.enterContext(mock.patch.object(runtime, "ensure_workspace_image", return_value=runtime.IMAGE))
        self.enterContext(mock.patch.object(runtime.runtime_bundle, "prepare", return_value=runtime.PACKAGE_ROOT))
        self.enterContext(mock.patch.object(runtime, "prepare_repository_guidance"))
        self.enterContext(mock.patch.object(runtime, "prepare_k3s", return_value=None))
        self.enterContext(mock.patch.object(runtime, "desktop_launch", return_value=123))
        self.enterContext(mock.patch.object(runtime, "tmux_enabled", return_value=True))
        self.enterContext(mock.patch.object(runtime, "announce_existing_sessions"))
        self.enterContext(mock.patch.object(runtime, "private_host_state", return_value=nullcontext([])))
        self.enterContext(mock.patch.object(runtime, "inspect_workspace_container", return_value={
            "Id": "original", "HostConfig": {"IpcMode": "private"},
            "Config": {"Env": [f"CLAUDE_CONFIG_DIR={runtime.CLAUDE_HOME}"]}}))
        self.enterContext(mock.patch.object(herdr, "box_runtime_package", return_value=self.root / "launcher/package"))
        self.enterContext(mock.patch.object(herdr, "protected_launchers", return_value=(["agent-box"], None, [])))
        self.enterContext(mock.patch.object(herdr, "native_policy", return_value="verified"))
        self.enterContext(mock.patch.object(herdr, "terminal_created", return_value=123))
        self.enterContext(mock.patch.dict(os.environ, {"HERDR_APP_HOME": str(self.root / "app"),
                                                       "HC_TERMINAL_ID": "t1", "HC_TERMINAL_SOCKET": "/core/socket"}))
        key = "a" * 32
        options = runtime.LaunchOptions()
        requested = runtime.launch_config(options)
        original = runtime.workspace_container_spec(workspace, [], runtime.PACKAGE_ROOT, requested)
        with mock.patch.object(runtime.glab_config, "snapshot_config", side_effect=AgentBoxError("keyring locked")):
            runtime.prepare_container_lifetime_state(requested, runtime_state=original.runtime_state)
        (home / ".config/gh").mkdir(parents=True)
        (home / ".config/gh/hosts.yml").write_text("new login")
        (home / ".gitconfig").write_text("[user]\nname = Late Identity\n")
        os.environ["GIT_CONFIG_GLOBAL"] = str(home / ".gitconfig")
        with mock.patch.object(herdr.subprocess, "Popen"):
            herdr.start_record(key, "claude", workspace, requested, options, [], "", created_ms=123, spec=original)
        record = herdr.read_receipt(herdr.private_root() / key)
        self.assertTrue(record["cold"])
        session = "12345678-abcd-1234-abcd-123456789012"
        token = herdr._replacing.set(dict(record, key=key, scope=herdr.recovery_scope(record, key),
                                          session=session, binding_policy=None))
        self.addCleanup(herdr._replacing.reset, token)
        warm = replace(original, admitted_id="original",
                       creation_config=runtime.apply_box_policy(Config(), runtime.workspace_box_policy(original)))
        broader = replace(original, admitted_id="other",
                          creation_config=runtime.apply_box_policy(Config(), runtime.workspace_box_policy(
                              replace(original, creation_config=saved))))

        def resume(spec, workspace, *, prepare_invocation, **kwargs):
            if not spec.admitted_id:
                runtime.prepare_container_lifetime_state(spec.creation_config, runtime_state=spec.runtime_state)
                self.assertNotIn("Late Identity", (spec.runtime_state.git / "config").read_text())
                self.assertFalse((spec.runtime_state.gh / "hosts.yml").exists())
            with mock.patch.object(herdr.subprocess, "Popen") as collector:
                prepare_invocation()
                collector.assert_called_once()
            raise SystemExit(0)

        for existing in (warm, None, broader):
            with (self.subTest(box=existing.admitted_id if existing else "cold"),
                  mock.patch.object(runtime, "existing_workspace_spec", return_value=existing),
                  mock.patch.object(runtime.glab_config, "snapshot_config", return_value="host: unlocked") as login,
                  mock.patch.object(runtime, "launch_in_workspace_container", side_effect=resume) as launch,
                  mock.patch.object(herdr, "cancel_box_start")):
                if existing is broader:
                    with self.assertRaisesRegex(AgentBoxError, "credential access"):
                        runtime.runtime_main(["claude", "--resume", session], runtime.PACKAGE_ROOT)
                    launch.assert_not_called()
                else:
                    with self.assertRaises(SystemExit) as result:
                        runtime.runtime_main(["claude", "--resume", session], runtime.PACKAGE_ROOT)
                    self.assertEqual(result.exception.code, 0)
                    launch.assert_called_once()
                login.assert_not_called()

    def test_host_recovery_checks_inherited_cluster_grants_before_reserving_a_cluster(self):
        """A sibling can change the effective k3s policy between the saved-settings check and admission."""
        from agent_box.launch_options import LaunchOptions
        from agent_box.workspace import Workspace
        config = Config()
        workspace = Workspace(self.root, self.root)
        self.enterContext(mock.patch.object(paths, "STATE_ROOT", self.root))
        self.enterContext(mock.patch.object(runtime, "STATE_ROOT", self.root))
        key = "a" * 32
        herdr.private_root().mkdir(parents=True)
        (herdr.private_root() / key).touch()
        scope = self.register_scope({"agent": "codex", "workspace": runtime.workspace_identity(workspace), "host": True}, key)
        token = herdr._replacing.set({"key": key, "scope": scope, "admitted_access": herdr.admitted_access(config),
                                      "agent": "codex", "host": True, "root": str(self.root)})
        try:
            with (mock.patch.object(runtime.host_k3s, "inherit"),
                  mock.patch.object(runtime.host_k3s, "box_policy", return_value={"k3s": {"enabled": True}}),
                  mock.patch.object(runtime.host_k3s, "local_podman") as podman,
                  self.assertRaisesRegex(AgentBoxError, "sidecar settings changed")):
                runtime.host_k3s._reserve(config, LaunchOptions(host=True), workspace)
            podman.assert_not_called()
        finally:
            herdr._replacing.reset(token)

    def test_manual_resume_retains_the_explicit_workspace_and_quotes_its_path(self):
        """A nested checkout can select a different box without its original workspace flag."""
        import shlex
        args = shlex.split(herdr.launcher_command(True, "/root with spaces", "codex", "resume"))
        self.assertEqual(args, ["agent-box", "--host", "--workspace", "/root with spaces", "codex", "resume"])

    def test_claude_cold_recovery_refuses_authentication_selected_outside_the_launch(self):
        """A cloud account or helper output can change without any local profile name changing."""
        home = self.root / "claude"
        home.mkdir()
        cfg = home / "settings.json"
        env = {"CLAUDE_CONFIG_DIR": str(home), "AWS_PROFILE": "same-name"}
        self.assertIsNotNone(herdr.provider_settings("claude", self.root, env))
        for variable in ("CLAUDE_CODE_USE_BEDROCK", "CLAUDE_CODE_USE_VERTEX", "CLAUDE_CODE_USE_FOUNDRY",
                         "CLAUDE_CODE_API_KEY_FILE_DESCRIPTOR", "CLAUDE_CODE_OAUTH_TOKEN_FILE_DESCRIPTOR"):
            self.assertIsNone(herdr.provider_settings("claude", self.root, env | {variable: "1"}))
            cfg.write_text(json.dumps({"env": {variable: "1"}}))
            self.assertIsNone(herdr.provider_settings("claude", self.root, env))
            cfg.unlink()
        cfg.write_text('{"apiKeyHelper":"configured-credential-helper"}')
        self.assertIsNone(herdr.provider_settings("claude", self.root, env))

    def test_shared_hook_structure_is_validated_before_notification_installation(self):
        """A notification apply must preserve malformed hook data a first-use registration would reject."""
        from agent_box import claude_settings
        from agent_box.errors import HerdrApplyError
        settings = self.root / "settings.json"
        contents = b'{"hooks":null,"model":"preset"}'
        settings.write_bytes(contents)
        for managed in (None, True):
            error = HerdrApplyError if managed else ValueError
            with self.assertRaisesRegex(error, "hooks must be a JSON object"):
                claude_settings.reconcile_claude_settings(
                    settings, notifications=True, statusline=True, herdr_desktop=managed, shared=True)
            self.assertEqual(settings.read_bytes(), contents)

    def test_claude_permission_and_sandbox_changes_require_manual_recovery(self):
        """An unchanged API endpoint cannot authorize an expanded native permission or sandbox policy."""
        cwd = self.root / "project"
        layer = cwd / ".claude"
        layer.mkdir(parents=True)
        env = {"CLAUDE_CONFIG_DIR": str(self.root / "home")}
        settings = layer / "settings.local.json"
        settings.write_text('{"permissions":{"allow":[]},"sandbox":{"enabled":true}}')
        initial = herdr.provider_settings("claude", cwd, env)
        settings.write_text('{"permissions":{"allow":["Bash(pwd)"]},"sandbox":{"enabled":true}}')
        self.assertNotEqual(initial, herdr.provider_settings("claude", cwd, env))
        settings.write_text('{"permissions":{"allow":[]},"sandbox":{"enabled":false}}')
        self.assertNotEqual(initial, herdr.provider_settings("claude", cwd, env))

    def test_codex_recovery_binds_hook_policy_in_home_and_project_layers(self):
        """Independent hook files can change recovery policy without changing any TOML setting."""
        cwd = self.root / "checkout"
        home = self.root / "codex"
        managed = self.root / "managed"
        for root in (home, cwd / ".codex", managed):
            root.mkdir(parents=True)
        self.enterContext(mock.patch.object(paths, "CODEX_MANAGED_DIR", managed))
        env = {"CODEX_HOME": str(home)}
        for path in (home / "hooks.json", cwd / ".codex/hooks.json", managed / "hooks.json"):
            initial = herdr.provider_settings("codex", cwd, env)
            path.write_text('{"hooks":{"SessionStart":[{"hooks":[{"type":"command","command":"true"}]}]}}')
            admitted = herdr.provider_settings("codex", cwd, env)
            self.assertNotEqual(initial, admitted)
            data = json.loads(path.read_bytes())
            data["description"] = "Formatting and documentation only"
            path.write_text(json.dumps(data, indent=4))
            self.assertEqual(admitted, herdr.provider_settings("codex", cwd, env))
            data["hooks"]["SessionStart"][0]["hooks"][0]["command"] = "false"
            path.write_text(json.dumps(data))
            self.assertNotEqual(admitted, herdr.provider_settings("codex", cwd, env))

    def test_first_use_project_trust_is_bound_to_the_original_codex_thread(self):
        """A trust prompt on admission may initialize the worktree. A later trust change requires manual resume."""
        config = self.root / "config.toml"
        home = {"CODEX_HOME": str(self.root)}
        pre = herdr.provider_settings("codex", self.root, home)
        def trust(current, other):
            config.write_text(f'[projects."{self.root}"]\ntrust_level="{current}"\n'
                              f'[projects."/unrelated"]\ntrust_level="{other}"\n')
            self.assertEqual(pre, herdr.provider_settings("codex", self.root, home))
            return herdr.provider_settings("codex", self.root, home, confirmed=True)
        initial = trust("trusted", "untrusted")
        self.assertEqual(initial, trust("trusted", "trusted"))
        self.assertNotEqual(initial, trust("untrusted", "trusted"))
        config.write_text("projects = []")
        self.assertIsNone(herdr.provider_settings("codex", self.root, home, confirmed=True))

    def test_signalled_pane_clears_attention_and_returns_shell_signal_status(self):
        """A provider killed during a permission request cannot leave a stale Desktop status."""
        from agent_box import herdr_pane
        os.environ["TMUX_PANE"] = "%1"
        with mock.patch.object(runtime, "inside_box", return_value=True), \
                mock.patch("subprocess.run", return_value=subprocess.CompletedProcess([], 0)), \
                mock.patch("agent_box.herdr_identity.pane_environment", return_value={}), \
                mock.patch.object(herdr_pane, "TerminalProxy") as factory, mock.patch("signal.signal"), mock.patch("os.write") as output:
            proxy = factory.return_value
            def killed():
                factory.call_args.kwargs["output_filter"](herdr_pane.OPEN + b"state=blocked" + herdr_pane.END, bytearray())
                return -9
            proxy.wait.side_effect = killed
            self.assertEqual(herdr_pane.run("codex", ["f" * 32, "codex"]), 137)
            self.assertIn(b"state=clear", output.call_args.args[1])

    def test_box_confirms_hook_parent_against_the_admitted_pane(self):
        """The receiver authenticates the root even when a nested CLI has the same launch environment."""
        from agent_box import herdr_identity
        pane, provider, nested, hook = 90, 91, 92, 93
        parents = {provider: pane, nested: provider, hook: provider}
        with (mock.patch.object(herdr_identity, "parent_pid", side_effect=parents.__getitem__),
              mock.patch("os.getsid", return_value=provider),
              mock.patch.object(herdr_identity, "owned_command", return_value=True) as owned):
            self.assertTrue(herdr_identity.provider_report(hook, pane, "claude"))
            parents[hook] = nested
            self.assertFalse(herdr_identity.provider_report(hook, pane, "claude"))
            parents[hook] = provider
            owned.return_value = False
            self.assertFalse(herdr_identity.provider_report(hook, pane, "claude"))


    def test_minimax_selectors_can_restore_only_the_confirmed_conversation(self):
        """Selectors are redundant after confirmation, while a model override would be lost."""
        from agent_box.launch_options import LaunchOptions
        from agent_box.workspace import Workspace
        config = Config()
        with (mock.patch.dict(os.environ, HC_TERMINAL_SOCKET="/core/socket", HC_TERMINAL_ID="t2"),
              mock.patch.object(paths, "STATE_ROOT", self.root / "state"),
              mock.patch.object(runtime, "launch_config", return_value=config),
              mock.patch.object(herdr, "native_policy", return_value="f" * 64),
              mock.patch.object(herdr, "observe"), mock.patch.object(herdr, "publish", return_value=True)):
            session = "mvs_" + "a" * 32
            eligible = [["continue"], ["resume"], ["fork"], ["--session"], ["--continue"], ["-c"],
                        ["--session", session], ["--resume", session], ["--session=" + session],
                        ["--resume=" + session]]
            unsafe = [["--session", "--model", "some/model"], ["-c", "--permission", "off"],
                      ["--resume", "unknown"], ["--session="], ["login"], ["exec"]]
            for index, args in enumerate(eligible + unsafe):
                key = f"{index:032x}"
                herdr.start_record(key, "mcode", Workspace(self.root, self.root), config, LaunchOptions(host=True),
                                   ["--profile", "work", *args], "", created_ms=123)
                record = herdr.read_receipt(herdr.private_root() / key)
                self.assertEqual(record["cold"], args in eligible, args)
                self.assertEqual(record["mcode_profile"], "work")
                self.assertEqual(herdr.identity_path("mcode", key).read_bytes(), b"")
            key = "b" * 32
            herdr.start_record(key, "mcode", Workspace(self.root, self.root), config, LaunchOptions(host=True),
                               ["--model", "custom", "--profile=work"], "", created_ms=123)
            record = herdr.read_receipt(herdr.private_root() / key)
            self.assertFalse(record["cold"])
            self.assertEqual(record["mcode_profile"], "work")

    def test_minimax_picker_keeps_empty_account_overrides(self):
        """A saved directory can otherwise take precedence over the requested profile."""
        from agent_box import launch_options
        import shlex
        self.enterContext(mock.patch.object(paths, "public_launcher", return_value=Path("/bin/agent-box")))
        for name in ("MINIMAX_DATA_DIR", "MAVIS_DATA_DIR", "MINIMAX_PROFILE"):
            with self.subTest(name=name):
                options, _ = launch_options.parse(["--env", name + "="])
                record = herdr.mcode_picker({}, options=options)
                record["mcode_profile"] = "work"
                for host in (True, False):
                    command = herdr.resume_hint(host, "", "mcode", record)
                    parsed, args = launch_options.parse(shlex.split(command)[1:])
                    self.assertIn((name, ""), parsed.env)
                    self.assertEqual(args, ["mcode", "--profile", "work", "--session"])

    def test_minimax_picker_preserves_withdrawals_without_replaying_grants(self):
        """A picker must not silently resume sending project names to a saved bot."""
        from agent_box import launch_options
        options, _ = launch_options.parse(["--no-notify", "--no-personal-browser", "--no-browser",
                                           "--no-kvm", "--no-publish", "--gh-token", "--env", "KEY=private",
                                           "--network", "default"])
        self.enterContext(mock.patch.object(paths, "public_launcher", return_value=Path("/bin/agent-box")))
        record = herdr.mcode_picker({}, options=options)
        for message in (herdr.direct_notice("mcode", False, options=options),
                        herdr.resume_hint(False, "", "mcode", record)):
            for flag in ("--no-notify", "--no-personal-browser", "--no-browser", "--no-kvm", "--no-publish"):
                self.assertIn(flag, message)
            self.assertIn("--network default", message)
            self.assertNotIn("--gh-token", message)
            self.assertNotIn("private", message)

    def test_minimax_picker_reuses_only_the_account_bind_and_selected_directory(self):
        """A custom-only box has no native profile mount to fall back to after process loss."""
        import contextlib
        import io
        import shlex
        from agent_box.mounts import MountSpec
        from agent_box import mcode
        parent = self.root / "separate account"
        account = parent / "user's profile"
        mounts = [MountSpec(parent, False), MountSpec(self.root / "other", False)]
        env = {mcode.DATA_ENV: str(account), "API_KEY": "unrelated-secret"}
        self.enterContext(mock.patch.object(paths, "public_launcher", return_value=Path("/bin/agent-box")))
        record = {"api_provider": "", "root": str(self.root), **herdr.mcode_picker(env, mounts)}
        with (mock.patch.object(herdr, "read_receipt", return_value=record),
              mock.patch.object(herdr, "read_binding", return_value=("conversation", None, None)),
              mock.patch.object(herdr, "retire"), contextlib.redirect_stderr(io.StringIO()) as output):
            herdr.retire_after_exit("mcode", "a" * 32, 1, host=False)
        command = shlex.join(["agent-box", "--workspace", str(self.root), "--mount", str(parent),
                              "--env", f"MINIMAX_DATA_DIR={account}", "mcode", "--session"])
        direct = herdr.direct_notice("mcode", False, workspace=str(self.root), environment=env, mounts=mounts)
        for message in (direct, output.getvalue()):
            self.assertIn(command, message)
            self.assertNotIn("unrelated-secret", message)
            self.assertNotIn(str(self.root / "other"), message)
        account.mkdir(parents=True)
        alias = self.root / "workspace alias"
        alias.symlink_to(account)
        env[mcode.DATA_ENV] = str(alias)
        hint = herdr.direct_notice("mcode", False, environment=env, mounts=mounts)
        self.assertIn(shlex.join(["--mount", str(parent), "--env", f"MINIMAX_DATA_DIR={alias}"]), hint)
        env[mcode.DATA_ENV] = str(account)
        host = herdr.direct_notice("mcode", True, environment=env)
        self.assertIn(shlex.join(["agent-box", "--host", "--env", f"MINIMAX_DATA_DIR={account}",
                                  "mcode", "--session"]), host)
        work_home = str(paths.mcode_profile_home("work"))
        private = {mcode.DATA_ENV: work_home, mcode.PROFILE_DIR_ENV: work_home}
        notice = herdr.direct_notice("mcode", False, environment=private)
        self.assertIn("mcode --profile work --session", notice)
        unsafe = herdr.direct_notice("mcode", False, environment={mcode.DATA_ENV: "/x\nnext"})
        self.assertNotIn("next", unsafe)
        self.assertIn("original MiniMax account", unsafe)

    def test_minimax_policy_refusal_keeps_profile_and_unconfirmed_exit_avoids_resume(self):
        """Known recovery can select the profile, while startup failure has no confirmed session to reopen."""
        import contextlib
        import io
        key = "a" * 32
        record = dict(agent="mcode", host=True, root=str(self.root), mcode_profile="research", api_provider="")
        token = herdr._replacing.set(record)
        try:
            error = herdr.manual_recovery_error(True, str(self.root), "mcode", "account changed")
            self.assertIn("mcode --profile research --session", str(error))
        finally:
            herdr._replacing.reset(token)
        with (mock.patch.object(herdr, "read_receipt", return_value=record),
              mock.patch.object(herdr, "retire"), contextlib.redirect_stderr(io.StringIO()) as output):
            herdr.retire_after_exit("mcode", key, 1, host=True)
        self.assertIn("no confirmed conversation", output.getvalue())
        self.assertNotIn("--session", output.getvalue())

    def test_failed_receipt_read_suggests_both_manual_routes(self):
        """Unreadable, malformed or missing metadata must not hide the route back to a live pane."""
        key = "1" * 32
        self.enterContext(mock.patch.object(paths, "STATE_ROOT", self.root))
        self.enterContext(mock.patch.object(paths, "public_launcher", return_value=Path("/bin/agent-box")))
        self.enterContext(mock.patch.object(herdr, "terminal", return_value=True))
        self.enterContext(mock.patch.object(runtime, "inside_box", return_value=False))
        for stream in ("stdin", "stdout"):
            self.enterContext(mock.patch(f"sys.{stream}.isatty", return_value=True))
        receipt = herdr.private_root() / key
        receipt.parent.mkdir(parents=True)
        for raw in (None, b"{broken", b"{}", b"[true]"):
            with self.subTest(raw=raw):
                if raw is not None:
                    receipt.write_bytes(raw)
                    receipt.chmod(0o600)
                with self.assertRaises(AgentBoxError) as failure:
                    herdr.restore(key)
                self.assertIn("agent-box attach", str(failure.exception))
                self.assertIn("agent-box --host attach", str(failure.exception))
        with (mock.patch.object(herdr.os, "open", side_effect=PermissionError("inaccessible receipt")),
              self.assertRaisesRegex(AgentBoxError, "inaccessible receipt.*agent-box attach.*agent-box --host attach")):
            herdr.restore(key)

    def test_recovery_signs_only_wrapper_and_resumes_exact_thread_through_original_mode(self):
        """A lost process may resume its own conversation, without replaying even a shell-shaped first prompt."""
        import base64
        import hashlib
        from types import SimpleNamespace
        from agent_box.launch_options import LaunchOptions
        from agent_box.sessions import tmux_sessions
        key = "c" * 32
        session = "12345678-abcd-1234-abcd-123456789012"
        workspace = SimpleNamespace(cwd=self.root, host_root=self.root)
        config = Config()
        config.host.herdr_desktop = True
        self.enterContext(mock.patch.object(paths, "STATE_ROOT", self.root))
        self.enterContext(mock.patch.object(runtime, "CODEX_HOME", self.root))
        self.enterContext(mock.patch.object(paths, "public_launcher", return_value=Path("/bin/agent-box")))
        os.environ.update(OSC7577_TOKEN="d" * 32, HC_TERMINAL_SOCKET=str(self.root / "socket"), HC_TERMINAL_ID="t10")
        write = self.enterContext(mock.patch("os.write", side_effect=lambda fd, data: len(data)))
        self.enterContext(mock.patch.object(herdr, "owns_terminal", return_value=True))
        self.enterContext(mock.patch.object(herdr, "terminal_info", return_value={"created_ms": 123, "state": "live", "pid": 42}))
        self.enterContext(mock.patch.object(herdr, "observe"))
        self.enterContext(mock.patch.object(runtime, "STATE_ROOT", self.root))
        self.enterContext(mock.patch.object(runtime, "HOST_SESSIONS_ROOT", self.root / "host-sessions"))
        self.enterContext(mock.patch("agent_box.runtime.inside_box", return_value=False))
        self.enterContext(mock.patch("agent_box.upgrades.before_launch",
                                     side_effect=AssertionError("recovery reapplied shared settings")))
        self.enterContext(mock.patch("agent_box.runtime.resolved_workspace", return_value=workspace))
        self.enterContext(mock.patch("agent_box.runtime.launch_config", return_value=config))
        self.enterContext(mock.patch("agent_box.sessions.tmux_sessions", return_value=[]))
        for stream in ("stdin", "stdout"):
            self.enterContext(mock.patch(f"sys.{stream}.isatty", return_value=True))
        self.enterContext(mock.patch.object(herdr, "terminal", return_value=True))
        with mock.patch.object(herdr, "terminal_info", side_effect=AssertionError("queried Core after initial admission")):
            herdr.start_record(key, "codex", workspace, config, LaunchOptions(host=True), ["--", "first $(literal)"], "", created_ms=123)
        wire = write.call_args.args[1].decode()
        body, mac = wire.removeprefix("\x1b]7577;").removesuffix("\x1b\\").rsplit(":mac=", 1)
        self.assertEqual(mac, hashlib.sha256((body + ":" + os.environ[herdr.TOKEN]).encode()).hexdigest())
        argv = body.split(":argv=")[1].split(":cwd=")[0].split(",")
        argv = [base64.b64decode(x).decode() for x in argv]
        saved = herdr.read_receipt(herdr.private_root() / key)
        self.assertEqual(argv, [*saved["resume_launcher"], "_herdr-restore", key])
        self.assertTrue(Path(argv[-3]).is_relative_to(paths.host_private_state()))
        (runtime.CODEX_HOME / f".agent-box-herdr-{key}").write_text(session)
        self.assertNotEqual(herdr.identity_path("codex", key).parent, runtime.CODEX_HOME)
        with self.assertRaisesRegex(AgentBoxError, "select the original conversation"):
            herdr.restore(key)
        receipt = herdr.private_root() / key
        original = receipt.read_bytes()
        with receipt.open("w") as saved:
            json.dump(dict(json.loads(original), workspace_arg=True), saved)
        with self.assertRaises(AgentBoxError) as manual:
            herdr.restore(key)
        self.assertIn(herdr.launcher_command(True, str(self.root), "codex", "resume"), str(manual.exception))
        receipt.write_bytes(original)
        with mock.patch.object(config.host, "herdr_desktop", False), self.assertRaisesRegex(AgentBoxError, "disabled"):
            herdr.restore(key)
        with mock.patch.object(config.host, "claude_skill_links", False), self.assertRaisesRegex(AgentBoxError, "settings changed"):
            herdr.restore(key)
        elsewhere = self.root / "other"
        elsewhere.mkdir()
        with mock.patch("agent_box.runtime.resolved_workspace", return_value=SimpleNamespace(
                cwd=elsewhere, host_root=self.root)), self.assertRaisesRegex(AgentBoxError, "worktree unavailable"):
            herdr.restore(key)
        with (mock.patch("agent_box.sessions.tmux_sessions", return_value=["codex-" + key]),
              mock.patch.object(herdr, "terminal_info", side_effect=[{"created_ms": 123, "state": "live", "pid": 42}, {}]),
              mock.patch.object(config.host, "claude_skill_links", False),
              mock.patch("subprocess.run", return_value=subprocess.CompletedProcess([], 0, b"state=working", b"")),
              mock.patch("agent_box.runtime.host_session_main", return_value=7) as attach):
            self.assertEqual(herdr.restore(key), 7)
            attach.assert_called_once_with(["codex-" + key], workspace_root="", preserve_status=True,
                                           recovery_scope=herdr.recovery_scope(herdr.read_receipt(receipt), key))
        with (mock.patch("agent_box.sessions.tmux_sessions", return_value=["codex-" + key]),
              mock.patch.object(herdr, "terminal_info", return_value={"created_ms": 123, "state": "live", "pid": 42}),
              mock.patch("time.sleep"), mock.patch.object(runtime, "host_session_main", side_effect=[137, 137, 0]) as attach):
            self.assertEqual(herdr.restore(key), 0)
            self.assertEqual(attach.call_count, 3)
        with (mock.patch("agent_box.sessions.tmux_sessions", return_value=["codex-" + key]),
              mock.patch("time.sleep"), mock.patch.object(runtime, "host_session_main", return_value=137) as attach,
              self.assertRaisesRegex(AgentBoxError, herdr.launcher_command(True, str(self.root), "attach", "codex-" + key))):
            herdr.restore(key)
        self.assertEqual(attach.call_count, 4)
        import fcntl
        with (herdr.private_root() / key).open("rb") as handle:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        with (mock.patch("agent_box.sessions.tmux_sessions", side_effect=tmux_sessions),
              mock.patch("subprocess.run", side_effect=subprocess.TimeoutExpired("tmux list-sessions", 5)),
              self.assertRaisesRegex(AgentBoxError, "tmux did not answer in 5 seconds") as stalled):
            herdr.restore(key)
        self.assertIn(herdr.launcher_command(True, str(self.root), "attach", "codex-" + key), str(stalled.exception))
        binding = herdr.confirmed_identity("codex", session, self.root)
        herdr.identity_path("codex", key).write_bytes(binding + herdr.process_stamp(os.getpid()))
        with self.assertRaisesRegex(AgentBoxError, "confirm the original provider exited"):
            herdr.restore(key)
        with subprocess.Popen(["true"]) as exited:
            stamp = herdr.process_stamp(exited.pid)
            exited.wait()
        herdr.identity_path("codex", key).write_bytes(binding + stamp)
        with mock.patch.dict(os.environ, {"HC_TERMINAL_ID": "t11"}), self.assertRaisesRegex(AgentBoxError, "different terminal"):
            herdr.restore(key)
        status_dir = self.root / "host-sessions" / runtime.workspace_identity(workspace)
        status_dir.mkdir(parents=True, exist_ok=True)
        import fcntl
        status_file = status_dir / f"codex-{key}.status"
        with (status_file.open("wb") as active_recorder, mock.patch.object(runtime, "HOST_SESSIONS_ROOT", status_dir.parent),
              mock.patch.object(herdr, "original_exited", return_value=True)):
            fcntl.flock(active_recorder, fcntl.LOCK_EX)
            with self.assertRaisesRegex(AgentBoxError, "waiting for the original exit status"):
                herdr.restore(key)
        status_file.unlink()
        with (mock.patch.object(runtime, "HOST_SESSIONS_ROOT", status_dir.parent),
              mock.patch.object(herdr, "original_exited", return_value=True),
              mock.patch.object(runtime, "host_main") as cold):
            os.mkfifo(status_file)
            with (mock.patch("agent_box.sessions.tmux_sessions", return_value=["codex-" + key]),
                  mock.patch.object(runtime, "host_session_main", return_value=0) as attach):
                self.assertEqual(herdr.restore(key), 0)
                attach.assert_called_once()
            with self.assertRaisesRegex(AgentBoxError, "could not verify the original exit status"):
                herdr.restore(key)
            status_file.unlink()
            def late_status(*args):
                status_file.write_text("256")
                return True
            with (mock.patch.object(herdr, "original_exited", side_effect=late_status),
                  self.assertRaisesRegex(AgentBoxError, "could not verify the original exit status")):
                herdr.restore(key)
            status_file.unlink()
            cold.assert_not_called()
            self.assertTrue(receipt.is_file())
        def quit_before_list(*args, **kwargs):
            (status_dir / f"codex-{key}.status").write_text("0")
            return []
        with (mock.patch.object(runtime, "HOST_SESSIONS_ROOT", status_dir.parent),
              mock.patch("agent_box.sessions.tmux_sessions", side_effect=quit_before_list),
              mock.patch.object(herdr, "retire") as retire,
              self.assertRaisesRegex(AgentBoxError, "already exited")):
            herdr.restore(key)
        scope = herdr.workspace_recovery_scope(runtime.workspace_identity(workspace), True, f"codex-{key}")
        retire.assert_called_once_with("codex", key, scope=scope)
        status_file.unlink()
        def launch(*args):
            from contextlib import ExitStack
            with ExitStack() as rollback:
                herdr.start_record("d" * 32, "codex", workspace, config, LaunchOptions(host=True), ["resume", session], "", created_ms=123)
                herdr.confirmed_start("codex", rollback)
        def changed_permissions(*args):
            with mock.patch.object(config.agents.claude, "bypass_permissions", not config.agents.claude.bypass_permissions):
                launch(*args)
        with mock.patch.object(runtime, "host_main", side_effect=changed_permissions), self.assertRaisesRegex(AgentBoxError, "effective launch settings changed"):
            herdr.restore(key)
        self.assertEqual(receipt.read_bytes(), original)
        native = runtime.CODEX_HOME / "config.toml"
        native.write_text('model_provider = "alternate"\n')
        with mock.patch.object(runtime, "host_main", side_effect=launch), self.assertRaisesRegex(AgentBoxError, "native provider settings changed"):
            herdr.restore(key)
        native.unlink()
        with (mock.patch.object(runtime, "host_main", side_effect=launch),
              mock.patch.object(herdr, "terminal_created", side_effect=[123, None]),
              self.assertRaisesRegex(AgentBoxError, "terminal changed during recovery")):
            herdr.restore(key)
        def changed_route(*args):
            herdr.start_record("d" * 32, "codex", workspace, config, LaunchOptions(host=True), ["resume", session],
                               "", created_ms=123, route_env={"OPENAI_BASE_URL": "https://changed.invalid"})
        with mock.patch.object(runtime, "host_main", side_effect=changed_route), \
                self.assertRaisesRegex(AgentBoxError, "provider routing changed"):
            herdr.restore(key)
        self.assertFalse((herdr.private_root() / ("d" * 32)).exists())
        status_file.write_bytes(b"")
        with (mock.patch.object(runtime, "HOST_SESSIONS_ROOT", status_dir.parent),
              mock.patch.object(runtime, "host_main", return_value=42)):
            self.assertEqual(herdr.restore(key), 42)
        status_file.write_bytes(b"137")
        with (mock.patch.object(runtime, "HOST_SESSIONS_ROOT", status_dir.parent),
              mock.patch("agent_box.sessions.tmux_sessions", side_effect=[["codex-" + key], [], []]),
              mock.patch("subprocess.run", return_value=subprocess.CompletedProcess([], 1, b"", b"")),
              mock.patch.object(runtime, "host_session_main", side_effect=AgentBoxError("pane gone")),
              mock.patch("agent_box.runtime.host_main", side_effect=launch) as execute):
            herdr.restore(key)
        self.assertEqual(execute.call_args.args, ("codex", ["resume", session], LaunchOptions(host=True)))
        self.assertFalse(status_file.exists())
        with mock.patch("agent_box.upgrades.before_launch") as apply, self.assertRaisesRegex(AgentBoxError, "expired"):
            herdr.restore(key)
        apply.assert_not_called()

    def test_close_during_recovery_keeps_helper_dependencies_reserved_until_return(self):
        """Revoking the plan cannot expose a command directory still in use by recovery."""
        from agent_box.workspace import Workspace
        self.enterContext(mock.patch.object(paths, "STATE_ROOT", self.root))
        self.enterContext(mock.patch.dict(os.environ, {"HERDR_APP_HOME": str(self.root / "app"),
                                                     "HC_TERMINAL_SOCKET": "/core.sock", "HC_TERMINAL_ID": "t1"}))
        key = "c" * 32
        workspace = Workspace(self.root, self.root)
        location = self.root.stat()
        config = Config()
        record = dict(agent="codex", host=True, workspace=runtime.workspace_identity(workspace),
                      cwd=str(self.root), root=str(self.root), workspace_arg=False,
                      location=[location.st_dev, location.st_ino], socket="/core.sock", terminal="t1",
                      created_ms=123, api_provider="", policy=herdr.policy(config))
        herdr.private_root().mkdir(parents=True)
        receipt = herdr.private_root() / key
        receipt.write_text(json.dumps(record))
        receipt.chmod(0o600)
        scope = self.register_scope(record, key)
        tools = self.root / "restore-tools"
        scope.write_text(json.dumps([str(tools)]))
        binds = {"/tools": (tools, False)}

        def list_panes(*args, **kwargs):
            herdr.retire("codex", key, scope=scope)
            self.assertFalse(scope.exists())
            with runtime.mount_admission_lock(timeout=0), self.assertRaisesRegex(
                    AgentBoxError, "overlaps a host recovery executable"):
                runtime.protect_mounts(binds)
            raise AgentBoxError("original pane closed")

        with (mock.patch.object(herdr, "terminal_created", return_value=123),
              mock.patch.object(runtime, "resolved_workspace", return_value=workspace),
              mock.patch.object(runtime, "launch_config", return_value=config),
              mock.patch("agent_box.sessions.tmux_sessions", side_effect=list_panes),
              self.assertRaisesRegex(AgentBoxError, "original pane closed")):
            herdr._restore_record(key, True, None)
        with runtime.mount_admission_lock(timeout=0):
            abandoned = paths.HOST_LOCK_ROOT / "mount-reservation-abandoned"
            abandoned.write_text(json.dumps([str(tools)]))
            runtime.protect_mounts(binds)
            self.assertFalse(abandoned.exists())

    def test_hook_installation_preserves_sibling_handlers_and_disabled_invalid_files(self):
        """Shared native settings and an unrelated broken profile must survive a configuration apply."""
        codex, claude = self.root / "codex", self.root / "claude"
        codex.mkdir()
        claude.mkdir()
        hookfile = codex / "hooks.json"
        hookfile.write_text("{invalid")
        self.assertIn(f"preserved {hookfile}", herdr.reconcile_codex_hooks(False, codex)[0][0])
        self.assertEqual(hookfile.read_text(), "{invalid")
        user = {"hooks": {"SessionStart": [{"hooks": [{"type": "command", "command": "original"}]}]}}
        hookfile.write_text(json.dumps(user))
        herdr.reconcile_codex_hooks(True, codex)
        before = hookfile.stat().st_ino
        self.assertEqual(herdr.reconcile_codex_hooks(True, codex), ([], None))
        self.assertEqual(before, hookfile.stat().st_ino)
        hookfile.write_text(hookfile.read_text().replace("agent-box _herdr-identity", r"agent-box\u0020_herdr-identity"))
        herdr.reconcile_codex_hooks(False, codex)
        self.assertEqual(json.loads(hookfile.read_bytes()), user)

    def test_cleanup_preserves_customized_identity_hooks_in_both_provider_files(self):
        """Modified conditions and handler options belong to the user, even when they keep our command."""
        from agent_box import claude_settings
        handler = {"type": "command", "command": herdr.HOOK}
        custom = [{"matcher": "resume", "hooks": [handler]}, {"hooks": [{**handler, "timeout": 7}]}]
        other = {"type": "command", "command": "personal-hook"}
        for provider in ("claude", "codex"):
            path = self.root / ("settings.json" if provider == "claude" else "hooks.json")
            events = {"SessionStart": [*custom, {"hooks": [handler, other]}], "UserPromptSubmit": [{"hooks": [handler]}]}
            malformed = json.dumps({"hooks": dict(events, SessionStart={"hooks": [handler]})}).encode()
            path.write_bytes(malformed)
            if provider == "claude":
                with self.assertRaisesRegex(ValueError, "SessionStart must be a list"):
                    claude_settings.reconcile_claude_settings(path, notifications=False, statusline=None, herdr_desktop=False)
            else:
                self.assertIn("SessionStart must be a list", herdr.reconcile_codex_hooks(False, self.root)[0][0])
            self.assertEqual(path.read_bytes(), malformed)
            path.write_text(json.dumps({"hooks": events}))
            if provider == "claude":
                report = []
                claude_settings.reconcile_claude_settings(path, notifications=False, statusline=None, herdr_desktop=False, report=report)
            else:
                report, _ = herdr.reconcile_codex_hooks(False, self.root)
            self.assertEqual(json.loads(path.read_bytes())["hooks"], {"SessionStart": [*custom, {"hooks": [other]}]})
            self.assertTrue(any("preserved customized SessionStart" in line and str(path) in line for line in report))

    def test_minimax_restores_the_recorded_profile_and_id_in_both_modes(self):
        """A verified replacement must not pick the most recent conversation or replay its prompt."""
        from agent_box import sessions
        from agent_box.workspace import Workspace
        workspace = Workspace(self.root, self.root)
        workspace_id = runtime.workspace_identity(workspace)
        config = Config()
        self.enterContext(mock.patch.object(paths, "STATE_ROOT", self.root))
        self.enterContext(mock.patch.object(runtime, "STATE_ROOT", self.root))
        self.enterContext(mock.patch.object(runtime, "inside_box", return_value=False))
        self.enterContext(mock.patch.object(runtime, "resolved_workspace", return_value=workspace))
        self.enterContext(mock.patch.object(runtime, "launch_config", return_value=config))
        self.enterContext(mock.patch.object(runtime.host_podman, "require"))
        self.enterContext(mock.patch.object(runtime, "inspect_workspace_container", return_value=None))
        self.enterContext(mock.patch.object(sessions, "tmux_sessions", return_value=[]))
        self.enterContext(mock.patch.object(herdr, "original_exited", return_value=True))
        self.enterContext(mock.patch.object(herdr, "terminal", return_value=True))
        self.enterContext(mock.patch.object(herdr, "terminal_created", return_value=123))
        self.enterContext(mock.patch.dict(os.environ, {"HC_TERMINAL_ID": "t1", "HC_TERMINAL_SOCKET": "/core/socket"}))
        for stream in ("stdin", "stdout"):
            self.enterContext(mock.patch(f"sys.{stream}.isatty", return_value=True))
        herdr.private_root().mkdir(parents=True)
        location = self.root.stat()
        session = "mvs_" + "c" * 32
        for host, key in ((True, "a" * 32), (False, "b" * 32)):
            record = dict(agent="mcode", host=host, workspace_arg=False, workspace=workspace_id,
                          cwd=str(self.root), root=str(self.root), extra_mounts=False, api_provider="",
                          location=[location.st_dev, location.st_ino], box_shape=[None, None],
                          mcode_profile="research", terminal="t1", socket="/core/socket",
                          created_ms=123, container=None if host else "box", policy=herdr.policy(config), cold=True)
            receipt = herdr.private_root() / key
            receipt.write_text(json.dumps(record))
            receipt.chmod(0o600)
            self.register_scope(record, key)
            path = herdr.identity_path("mcode", key)
            with mock.patch.object(runtime, "host_main" if host else "runtime_main", return_value=0) as launch:
                for bad in (b"", b"!", herdr.identity_bytes("12345678-abcd-1234-abcd-123456789012", "1" * 64)):
                    path.write_bytes(bad)
                    with self.assertRaisesRegex(AgentBoxError, "cannot safely restore.*mcode --profile research --session"):
                        herdr.restore(key)
                    launch.assert_not_called()
                path.write_bytes(herdr.identity_bytes(session, "1" * 64))
                herdr.restore(key)
                args = launch.call_args.args
                expected = ["--profile", "research", "--session", session]
                self.assertEqual(args[1] if host else args[0], expected if host else ["mcode", *expected])

    def test_uncertain_tmux_connection_never_authorizes_cold_start(self):
        """Only confirmed absence permits a replacement provider after an interrupted terminal."""
        from agent_box.sessions import tmux_sessions
        with mock.patch("subprocess.run", return_value=subprocess.CompletedProcess([], 1, "", "error connecting: Permission denied")):
            with self.assertRaises(AgentBoxError):
                tmux_sessions("box", strict=True)
        with mock.patch("subprocess.run", return_value=subprocess.CompletedProcess([], 1, "", "error connecting: No such file or directory")):
            self.assertEqual(tmux_sessions("box", strict=True), [])

    def test_box_disappearing_during_tmux_discovery_allows_cold_recovery_after_recheck(self):
        """A missed exec can prove loss only after Podman independently confirms absence."""
        from agent_box import sessions, upgrades
        from agent_box.workspace import Workspace
        workspace = Workspace(self.root, self.root)
        workspace_id = runtime.workspace_identity(workspace)
        cfg = Config()
        self.enterContext(mock.patch.object(paths, "STATE_ROOT", self.root))
        self.enterContext(mock.patch.object(runtime, "STATE_ROOT", self.root))
        self.enterContext(mock.patch.object(runtime, "inside_box", return_value=False))
        self.enterContext(mock.patch.object(runtime, "resolved_workspace", return_value=workspace))
        self.enterContext(mock.patch.object(runtime, "launch_config", return_value=cfg))
        self.enterContext(mock.patch.object(runtime.host_podman, "require"))
        self.enterContext(mock.patch.object(upgrades, "before_launch"))
        self.enterContext(mock.patch.object(herdr, "terminal", return_value=True))
        self.enterContext(mock.patch.object(herdr, "terminal_created", return_value=123))
        self.enterContext(mock.patch.dict(os.environ, {"HC_TERMINAL_ID": "t1", "HC_TERMINAL_SOCKET": "/core/socket"}))
        for stream in ("stdin", "stdout"):
            self.enterContext(mock.patch(f"sys.{stream}.isatty", return_value=True))
        running = {"Id": "original", "State": {"Status": "running"}, "Config": {"Labels": {
            runtime.WORKSPACE_CONTAINER_WORKSPACE_LABEL: workspace_id, runtime.WORKSPACE_CONTAINER_LABEL: "true",
            runtime.WORKSPACE_CONTAINER_RECOVERY_CONFIG_LABEL: "stable",
        }}}
        key = "a" * 32
        receipt = herdr.private_root() / key
        receipt.parent.mkdir(parents=True)
        location = self.root.stat()
        receipt.write_text(json.dumps(dict(agent="codex", host=False, workspace_arg=False, workspace=workspace_id,
                                           cwd=str(self.root), root=str(self.root), extra_mounts=False, api_provider="",
                                           location=[location.st_dev, location.st_ino], box_shape=[None, None],
                                           recovery_config_hash="stable",
                                           terminal="t1", socket="/core/socket", created_ms=123, container="original",
                                           policy=herdr.policy(cfg), cold=True)))
        receipt.chmod(0o600)
        conversation = "12345678-abcd-1234-abcd-123456789012"
        self.register_scope(herdr.read_receipt(receipt), key)
        herdr.identity_path("codex", key).write_bytes(herdr.identity_bytes(conversation, "1" * 64))
        for current in (None, running, AgentBoxError("Podman is unavailable")):
            with (mock.patch.object(runtime, "inspect_workspace_container", side_effect=[running, current, None]),
                  mock.patch.object(sessions, "tmux_sessions", side_effect=AgentBoxError("Podman exec failed")),
                  mock.patch.object(runtime, "runtime_main", side_effect=SystemExit(0)) as launch):
                if current is None:
                    with self.assertRaises(SystemExit) as result:
                        herdr.restore(key)
                    self.assertEqual(result.exception.code, 0)
                    self.assertEqual(launch.call_args.args[0], ["codex", "resume", conversation])
                else:
                    with self.assertRaisesRegex(AgentBoxError, "could not verify the live pane"):
                        herdr.restore(key)
                    launch.assert_not_called()
        replacement = {**running, "Id": "replacement"}
        with (mock.patch.object(runtime, "inspect_workspace_container", side_effect=[replacement, None]),
              mock.patch.object(sessions, "tmux_sessions", return_value=["codex-" + key]) as discover,
              mock.patch.object(runtime, "attach_main") as attach,
              mock.patch.object(runtime, "runtime_main", side_effect=SystemExit(0)) as launch,
              self.assertRaises(SystemExit)):
            herdr.restore(key)
        discover.assert_not_called()
        attach.assert_not_called()
        self.assertEqual(launch.call_args.args[0], ["codex", "resume", conversation])

    def test_hot_reattachment_returns_the_provider_exit_even_after_retiring_the_plan(self):
        """Without an identity hook a nonzero exit is final, even when tmux returns zero."""
        from contextlib import redirect_stderr
        from io import StringIO
        from agent_box import sessions, upgrades
        from agent_box.workspace import Workspace
        workspace = Workspace(self.root, self.root)
        workspace_id = runtime.workspace_identity(workspace)
        self.enterContext(mock.patch.object(paths, "STATE_ROOT", self.root))
        self.enterContext(mock.patch.object(runtime, "STATE_ROOT", self.root))
        self.enterContext(mock.patch.object(runtime, "HOST_SESSIONS_ROOT", self.root / "host"))
        self.enterContext(mock.patch.object(runtime, "inside_box", return_value=False))
        self.enterContext(mock.patch.object(runtime, "resolved_workspace", return_value=workspace))
        self.enterContext(mock.patch.object(runtime, "launch_config", return_value=Config()))
        self.enterContext(mock.patch.object(runtime.host_podman, "require"))
        self.enterContext(mock.patch.object(upgrades, "before_launch"))
        self.enterContext(mock.patch.object(herdr, "terminal", return_value=True))
        self.enterContext(mock.patch.object(herdr, "terminal_created", return_value=123))
        self.enterContext(mock.patch.object(herdr, "observe"))
        self.enterContext(mock.patch.object(paths, "public_launcher", side_effect=AgentBoxError("missing launcher")))
        self.enterContext(mock.patch.dict(os.environ, {"HC_TERMINAL_ID": "t1", "HC_TERMINAL_SOCKET": "/core/socket"}))
        for stream in ("stdin", "stdout"):
            self.enterContext(mock.patch(f"sys.{stream}.isatty", return_value=True))
        self.enterContext(mock.patch.object(runtime, "inspect_workspace_container", return_value={
            "Id": "original",
            "State": {"Status": "running"}, "Config": {"Labels": {
                runtime.WORKSPACE_CONTAINER_WORKSPACE_LABEL: workspace_id,
                runtime.WORKSPACE_CONTAINER_LABEL: "true",
            }},
        }))
        herdr.private_root().mkdir(parents=True)
        for agent, mode, result, provider, key in (
            ("codex", True, 7, "", "a" * 32), ("codex", False, 7, "", "b" * 32),
            ("codex", False, 0, "", "c" * 32), ("mcode", True, 7, "", "d" * 32),
            ("mcode", False, 7, "", "e" * 32), ("codex", True, 1, "custom", "f" * 32),
            ("codex", False, 1, "custom", "1" * 32),
        ):
            with self.subTest(agent=agent, host=mode, result=result, provider=provider):
                name = agent + "-" + key
                directory = (runtime.HOST_SESSIONS_ROOT / workspace_id if mode else
                             runtime.workspace_runtime_state(workspace).root / "sessions")
                directory.mkdir(parents=True, exist_ok=True)
                status = directory / (name + ".status")
                location = self.root.stat()
                receipt = herdr.private_root() / key
                receipt.write_text(json.dumps(dict(agent=agent, host=mode, workspace_arg=False, api_provider=provider,
                                                   container=None if mode else "original",
                                                   workspace=workspace_id, cwd=str(self.root), root=str(self.root),
                                                   location=[location.st_dev, location.st_ino], box_shape=[None, None],
                                                   terminal="t1", socket="/core/socket", created_ms=123)))
                receipt.chmod(0o600)
                with self.assertRaisesRegex(AgentBoxError, "recovery scope is unavailable"):
                    herdr.restore(key)
                scope = self.register_scope(herdr.read_receipt(receipt), key)

                def attached(*args, **kwargs):
                    status.write_text(str(result))
                    if provider:
                        # The detached observer can remove the plan without reporting to this terminal.
                        self.assertTrue(herdr.retire_after_exit(agent, key, result, scope=scope))
                    return 0

                method = "host_session_main" if mode else "attach_main"
                with (mock.patch.object(sessions, "tmux_sessions", return_value=[name]) as discover,
                      mock.patch.object(runtime, method, side_effect=attached) as attach, redirect_stderr(StringIO()) as output):
                    self.assertEqual(herdr.restore(key), result)
                if not mode:
                    self.assertEqual(discover.call_args.args[0], "original")
                    attach.assert_called_once_with([name], "", observe_desktop=False, container_id="original", recovery_scope=scope)
                self.assertFalse(receipt.exists())
                self.assertFalse(status.exists())
                if result:
                    selector = ("ext", provider, agent) if provider else (agent,)
                    hint = herdr.launcher_hint(mode, str(self.root), "--no-tmux", *selector)
                    self.assertIn(hint, output.getvalue())
                    self.assertIn(f"status {result}", output.getvalue())
                    self.assertNotIn("select the original conversation", output.getvalue())
                else:
                    self.assertEqual(output.getvalue(), "")

    def test_explicit_stop_revokes_only_the_selected_workspace_and_mode(self):
        """Even a parked provider whose server disappeared must not come back after an explicit stop."""
        self.enterContext(mock.patch.object(paths, "STATE_ROOT", self.root))
        self.enterContext(mock.patch.object(runtime, "CODEX_HOME", self.root))
        herdr.private_root().mkdir(parents=True)
        keys = ["a" * 32, "b" * 32, "c" * 32]
        for key, workspace, host in zip(keys, ("1" * 16, "1" * 16, "2" * 16), (False, True, False)):
            herdr.identity_path("codex", key).touch()
            receipt = herdr.private_root() / key
            record = dict(agent="codex", workspace=workspace, host=host)
            receipt.write_text(json.dumps(record))
            receipt.chmod(0)
            self.register_scope(record, key)
        with mock.patch.object(herdr, "read_receipt", side_effect=AssertionError("stop read an opaque receipt")):
            herdr.retire_records("1" * 16, host=False)
        for key in keys:
            self.assertEqual((herdr.private_root() / key).exists(), key != keys[0])
            self.assertEqual(herdr.identity_path("codex", key).exists(), key != keys[0])

    def test_host_recovery_grant_is_serialized_with_stop(self):
        """A replacement already waiting for a grant cannot start after stop revoked it."""
        from contextlib import contextmanager, nullcontext, redirect_stderr
        from io import StringIO
        from agent_box.workspace import Workspace
        workspace = Workspace(self.root, self.root)
        self.enterContext(mock.patch.object(paths, "STATE_ROOT", self.root))
        self.enterContext(mock.patch.object(runtime, "HOST_SESSIONS_ROOT", self.root / "host"))
        directory = herdr.private_root()
        directory.mkdir(parents=True)
        old, new = "1" * 32, "2" * 32
        identity = herdr.identity_path("codex", new)
        grant = identity.with_suffix(".grant")
        process = mock.Mock(poll=mock.Mock(return_value=None))
        record = {"agent": "codex", "host": True, "workspace": runtime.workspace_identity(workspace)}
        token = herdr._replacing.set({"key": old, "scope": herdr.recovery_scope(record, old)})
        self.addCleanup(herdr._replacing.reset, token)
        unlink = Path.unlink

        def inaccessible(path, *args, **kwargs):
            if path.parent == directory:
                raise PermissionError("receipt storage unavailable")
            return unlink(path, *args, **kwargs)

        for stopped in (False, True):
            for key in (old, new):
                (directory / key).write_text(json.dumps(record))
                self.register_scope(record, key)
            identity.write_bytes(herdr.identity_bytes("12345678-abcd-1234-abcd-123456789012", "1" * 64)
                                 + herdr.process_stamp(os.getpid()))
            held = []

            @contextmanager
            def workspace_lock(requested):
                self.assertEqual(requested, workspace)
                if stopped:
                    with mock.patch.object(Path, "unlink", inaccessible), redirect_stderr(StringIO()):
                        herdr.retire_records(record["workspace"], host=True)
                    self.assertTrue((directory / old).is_file())
                    self.assertFalse(herdr.recovery_scope(record, old).exists())
                held.append(True)
                try:
                    yield
                    self.assertTrue(grant.exists())
                finally:
                    held.pop()

            def publish(*_args):
                self.assertTrue(held)
                return True

            with (self.subTest(stopped=stopped),
                  mock.patch.object(runtime.host_k3s, "admission_lock", side_effect=nullcontext),
                  mock.patch.object(runtime, "workspace_transition_lock", side_effect=workspace_lock),
                  mock.patch.object(herdr, "publish", side_effect=publish) as announce):
                if stopped:
                    with self.assertRaisesRegex(AgentBoxError, "stopped"):
                        herdr.admit_host_replacement(process, "codex", new, workspace)
                    announce.assert_not_called()
                else:
                    herdr.admit_host_replacement(process, "codex", new, workspace)
                    announce.assert_called_once_with(new, workspace.cwd)
            self.assertEqual(grant.exists(), not stopped)
            herdr.retire_records(record["workspace"], host=True)

    def test_stopping_before_the_first_host_replacement_poll_cannot_authorize_it(self):
        """The scope can be revoked after pane creation and before its first identity read."""
        from agent_box.workspace import Workspace

        key = "a" * 32
        workspace = Workspace(self.root, self.root)
        identity = herdr.identity_path("codex", key)
        identity.parent.mkdir(parents=True)
        identity.touch()
        identity.unlink()
        process = mock.Mock(poll=mock.Mock(return_value=None))
        with mock.patch.object(herdr, "publish") as publish, \
             self.assertRaisesRegex(AgentBoxError, "identity was removed before the provider started"):
            herdr.admit_host_replacement(process, "codex", key, workspace)
        publish.assert_not_called()
        self.assertFalse(identity.with_suffix(".grant").exists())

    def test_unreadable_settings_allow_manual_attachment_in_both_modes(self):
        """An unreadable config disables ownership transfer without stranding the pane."""
        from contextlib import redirect_stderr
        from io import StringIO
        signal = mock.Mock()
        output = StringIO()
        command = ["tmux", "attach-session"]
        name = "codex-" + "1" * 32
        with (mock.patch.object(runtime, "inside_box", return_value=False),
              mock.patch.object(herdr, "terminal", return_value=True),
              mock.patch.object(herdr, "terminal_created", return_value=123),
              mock.patch.object(runtime, "load_config", side_effect=AgentBoxError("invalid config.json")),
              mock.patch.object(runtime, "inspect_workspace_container", return_value={"Id": "original"}),
              mock.patch.object(herdr, "observe") as observe,
              mock.patch.object(herdr, "publish") as publish, redirect_stderr(output)):
            self.assertIs(herdr.start_attachment(signal, command, name, "workspace", host=True), signal.return_value)
            self.assertIs(herdr.start_attachment(signal, command, name, "workspace", host=False, container="original"),
                          signal.return_value)
        self.assertEqual(signal.call_args_list, [mock.call(command), mock.call(command)])
        self.assertIn("invalid config.json", output.getvalue())
        observe.assert_not_called()
        publish.assert_not_called()

    def test_unreadable_settings_in_automatic_recovery_name_the_actual_manual_attach_command(self):
        """Even a launch without an explicit workspace option needs a complete manual command."""
        from agent_box.workspace import Workspace
        project = self.root / "project with spaces"
        project.mkdir()
        workspace = Workspace(project, project)
        key = "b" * 32
        receipt = herdr.private_root() / key
        receipt.parent.mkdir(parents=True)
        endpoint = "/core/socket"
        with (mock.patch.dict(os.environ, {"HC_TERMINAL_SOCKET": endpoint, "HC_TERMINAL_ID": "t1"}),
              mock.patch.object(herdr, "terminal", return_value=True),
              mock.patch.object(herdr, "terminal_created", return_value=123),
              mock.patch.object(paths, "public_launcher", return_value=Path("/usr/bin/agent-box")),
              mock.patch.object(runtime, "inside_box", return_value=False),
              mock.patch.object(runtime, "resolved_workspace", return_value=workspace),
              mock.patch.object(runtime, "launch_config", side_effect=AgentBoxError("unreadable config.json")),
              mock.patch.object(runtime.sys, "stdin", mock.Mock(isatty=lambda: True)),
              mock.patch.object(runtime.sys, "stdout", mock.Mock(isatty=lambda: True))):
            for host in (True, False):
                with self.subTest(host=host):
                    info = project.stat()
                    record = dict(agent="codex", host=host, workspace=runtime.workspace_identity(workspace),
                                  root=str(project), cwd=str(project), workspace_arg=False,
                                  socket=endpoint, terminal="t1", created_ms=123, api_provider="",
                                  location=[info.st_dev, info.st_ino])
                    receipt.write_text(json.dumps(record))
                    receipt.chmod(0o600)
                    self.register_scope(record, key)
                    with self.assertRaises(AgentBoxError) as failed:
                        herdr.restore(key)
                    name = "codex-" + key
                    self.assertIn("unreadable config.json", str(failed.exception))
                    self.assertIn(herdr.launcher_command(host, str(project), "attach", name), str(failed.exception))
                    self.assertIn(herdr.launcher_command(host, str(project), "codex", "resume"), str(failed.exception))

    def test_changed_launch_settings_after_exit_offer_resume_in_the_recorded_mode(self):
        """Once the pane is gone a refused relaunch needs the original resume picker."""
        from agent_box.workspace import Workspace

        project = self.root / "project with spaces"
        project.mkdir()
        workspace = Workspace(project, project)
        config = Config()
        saved_policy = herdr.policy(config)
        config.workflow.enabled = not config.workflow.enabled
        location = project.stat()
        key = "c" * 32
        receipt = herdr.private_root() / key
        receipt.parent.mkdir(parents=True)
        with (mock.patch.dict(os.environ, {"HC_TERMINAL_SOCKET": "/core.sock", "HC_TERMINAL_ID": "t1"}),
              mock.patch.object(herdr, "terminal", return_value=True),
              mock.patch.object(herdr, "terminal_created", return_value=123),
              mock.patch.object(paths, "public_launcher", return_value=Path("/usr/bin/agent-box")),
              mock.patch.object(runtime, "inside_box", return_value=False),
              mock.patch.object(runtime, "resolved_workspace", return_value=workspace),
              mock.patch.object(runtime, "launch_config", return_value=config),
              mock.patch.object(runtime.host_podman, "require"),
              mock.patch.object(runtime, "inspect_workspace_container", return_value=None),
              mock.patch.object(runtime, "host_main") as host_launch,
              mock.patch.object(runtime, "runtime_main") as box_launch,
              mock.patch("agent_box.sessions.tmux_sessions", return_value=[]),
              mock.patch.object(runtime.sys, "stdin", mock.Mock(isatty=lambda: True)),
              mock.patch.object(runtime.sys, "stdout", mock.Mock(isatty=lambda: True))):
            for host, agent, flag in ((True, "codex", "resume"), (False, "claude", "--resume")):
                with self.subTest(host=host):
                    record = dict(agent=agent, host=host, workspace=runtime.workspace_identity(workspace),
                                  root=str(project), cwd=str(project), workspace_arg=False,
                                  socket="/core.sock", terminal="t1", created_ms=123, api_provider="",
                                  location=[location.st_dev, location.st_ino], container=None if host else "box",
                                  policy=saved_policy)
                    receipt.write_text(json.dumps(record))
                    receipt.chmod(0o600)
                    scope = self.register_scope(record, key)
                    with self.assertRaisesRegex(AgentBoxError, "launch settings changed") as refusal:
                        herdr.restore(key)
                    self.assertIn(herdr.launcher_command(host, str(project), agent, flag), str(refusal.exception))
                    self.assertIn(herdr.launcher_command(host, str(project), "attach", f"{agent}-{key}"),
                                  str(refusal.exception))
                    self.assertIn("After confirming that the original process exited", str(refusal.exception))
                    self.assertTrue(scope.is_file())
            host_launch.assert_not_called()
            box_launch.assert_not_called()

    def test_unreadable_recovery_metadata_leaves_manual_clients_and_box_checks_available(self):
        """A damaged receipt or owner must permit an ordinary client but cannot bypass mount admission."""
        key, workspace = "a" * 32, "1" * 16
        self.enterContext(mock.patch.object(paths, "STATE_ROOT", self.root))
        self.enterContext(mock.patch.object(runtime, "inside_box", return_value=False))
        self.enterContext(mock.patch.object(runtime, "load_config", return_value=Config()))
        self.enterContext(mock.patch.object(herdr, "terminal", return_value=True))
        self.enterContext(mock.patch.object(herdr, "terminal_created", return_value=123))
        self.enterContext(mock.patch.dict(os.environ, {"HC_TERMINAL_SOCKET": "/core/socket", "HC_TERMINAL_ID": "t2"}))
        inspect = self.enterContext(mock.patch.object(runtime, "inspect_workspace_container", return_value={"Id": "original"}))
        publish = self.enterContext(mock.patch.object(herdr, "publish"))
        self.enterContext(mock.patch.object(herdr, "observe", side_effect=AssertionError("transferred ownership")))
        receipt = herdr.private_root() / key
        receipt.parent.mkdir(parents=True)
        owner = {"socket": "/core/socket", "terminal": "t1", "created_ms": 10}
        command = ["tmux", "attach"]
        real_open = os.open
        for host in (True, False):
            record = {**owner, "host": host, "agent": "codex", "workspace": workspace,
                      "cwd": str(self.root), "container": None if host else "original"}
            owner_file = self.register_scope(record, key).with_suffix(".terminal")
            owner_file.write_text(json.dumps(owner))
            receipt.write_text(json.dumps(record))
            receipt.chmod(0o600)
            for inaccessible in (receipt, owner_file):
                def open_file(path, *args, **kwargs):
                    if path == inaccessible:
                        raise PermissionError("fixture cannot read metadata")
                    return real_open(path, *args, **kwargs)

                start = mock.Mock()
                with (self.subTest(host=host, inaccessible=inaccessible.suffix),
                      mock.patch.object(os, "open", side_effect=open_file), mock.patch.object(runtime, "warn") as warn):
                    self.assertIs(herdr.start_attachment(start, command, "codex-" + key, workspace,
                                                         host=host, container=record["container"]), start.return_value)
                start.assert_called_once_with(command)
                self.assertIn("ownership transfer is unavailable", warn.call_args.args[0])
                self.assertEqual(json.loads(owner_file.read_bytes()), owner)
        publish.assert_not_called()
        inspect.return_value["Mounts"] = [{"Type": "bind", "Destination": "/mnt", "Source": "/core"}]
        start = mock.Mock()
        with self.assertRaisesRegex(AgentBoxError, "private host state"):
            herdr.start_attachment(start, command, "codex-" + key, workspace, host=False, container="original")
        start.assert_not_called()

    def test_host_creation_and_stop_share_admission_until_tmux_acknowledges_the_pane(self):
        """Stop must observe an admitted pane, including before the original client attaches."""
        import fcntl
        from agent_box.workspace import Workspace
        workspace = Workspace(self.root, self.root)
        self.enterContext(mock.patch.object(runtime, "STATE_ROOT", self.root))
        self.enterContext(mock.patch.object(runtime, "HOST_SESSIONS_ROOT", self.root / "host"))
        self.enterContext(mock.patch.object(runtime, "resolved_workspace", return_value=workspace))
        self.enterContext(mock.patch.object(runtime, "tmux_sessions", return_value=[]))
        self.enterContext(mock.patch.object(runtime.host_k3s, "stop", return_value=[]))
        self.enterContext(mock.patch("shutil.which", return_value="/usr/bin/true"))

        def locked():
            with runtime.workspace_lock_path(workspace).open() as probe:
                try:
                    fcntl.flock(probe, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    return True
                return False

        def tmux(argv, **kwargs):
            if "new-session" in argv:
                self.assertIn("-d", argv)
                self.assertTrue(locked())
            else:
                self.assertIn("attach-session", argv)
                self.assertFalse(locked())
            return 0

        with (mock.patch("subprocess.call", side_effect=tmux),
              mock.patch.object(runtime.TmuxSession, "finish", return_value=0) as finish):
            runtime.host_tmux_launch(workspace, "codex", ["codex"], {}, "/usr/bin/true",
                                     herdr_key="a" * 32, before_start=lambda: self.assertTrue(locked()),
                                     on_started=lambda: self.assertTrue(locked()), api_provider="fixture-api")
        self.assertEqual(finish.call_args.kwargs["api_provider"], "fixture-api")
        def stopping(root, *, previously_stopped):
            self.assertTrue(locked())
            self.assertEqual(previously_stopped, [])
            return []
        with mock.patch.object(runtime, "stop_host_sessions", side_effect=stopping):
            runtime.host_session_main([], stop=True)

    def test_host_stop_releases_the_workspace_lock_for_the_runner_before_waiting(self):
        """After socket loss the supervised runner must release its reservation before recorder exit."""
        import select
        import sys
        from agent_box.workspace import Workspace
        workspace = Workspace(self.root, self.root)
        workspace_id = runtime.workspace_identity(workspace)
        key = "a" * 32
        name = "codex-" + key
        self.enterContext(mock.patch.object(runtime, "STATE_ROOT", self.root))
        self.enterContext(mock.patch.object(paths, "STATE_ROOT", self.root))
        self.enterContext(mock.patch.object(runtime, "HOST_SESSIONS_ROOT", self.root / "host"))
        self.enterContext(mock.patch.object(runtime, "resolved_workspace", return_value=workspace))
        self.enterContext(mock.patch.object(runtime, "tmux_sessions", return_value=[]))
        self.enterContext(mock.patch("shutil.which", return_value="/usr/bin/true"))
        herdr.private_root().mkdir(parents=True)
        receipt = herdr.private_root() / key
        record = dict(agent="codex", workspace=workspace_id, host=True)
        receipt.write_text(json.dumps(record))
        self.register_scope(record, key)
        directory = runtime.HOST_SESSIONS_ROOT / workspace_id
        directory.mkdir(parents=True, exist_ok=True)
        status = directory / (name + ".status")
        state = runtime.workspace_runtime_state(workspace).root
        token = "b" * 32
        runtime.host_k3s.save(state, {"box": {"k3s": {"enabled": False}}, "runtime": "test", "project": str(self.root),
                                      "owners": {token: {"process": runtime.host_k3s.identity(), "pending": True}}})
        env = os.environ | {runtime.host_k3s.ENV: json.dumps([str(state), token])}
        # Only SIGTERM succeeds. On failure the recorder's context closes the pipe to release the child.
        with subprocess.Popen([sys.executable, "-c", "from agent_box.herdr_pane import record; import sys; "
                               "record(sys.argv[1], sys.argv[2:])", str(status), sys.executable, "-c",
                               "from pathlib import Path; from agent_box import paths; from agent_box.host_k3s import run; "
                               "import os, sys; paths.HOST_LOCK_ROOT = Path(sys.argv[1]); "
                               "raise SystemExit(run(sys.argv[2:], dict(os.environ)))", str(paths.HOST_LOCK_ROOT),
                               sys.executable, "-c", "import signal, sys; "
                               "signal.signal(signal.SIGTERM, lambda *_: sys.exit(0)); print('ready', flush=True); "
                               "sys.stdin.read(); sys.exit(1)"],
                              env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE) as recorder:
            self.assertTrue(select.select([recorder.stdout], [], [], 5)[0])
            self.assertEqual(recorder.stdout.readline(), b"ready\n")
            with status.open("rb") as result:
                self.assertEqual(runtime.host_session_main([], stop=True), 0)
                self.assertEqual(recorder.wait(timeout=30), 0)
                self.assertEqual(result.read(), b"0")
        self.assertEqual(runtime.host_k3s.load(state)["owners"], {})
        self.assertFalse(receipt.exists())
        self.assertFalse(status.exists())
        self.assertFalse(status.with_suffix(".stop").exists())

    def test_clean_quit_retires_recovery_while_crash_keeps_the_conversation(self):
        """A provider failure in a surviving wrapper allows one recovery without a crash loop."""
        key = "f" * 32
        self.enterContext(mock.patch.object(paths, "STATE_ROOT", self.root))
        herdr.private_root().mkdir(parents=True)
        receipt = herdr.private_root() / key
        receipt.touch()
        session = runtime.TmuxSession("codex-" + key, self.root / "status")
        session.status_path.write_text("2")
        self.assertEqual(session.finish(None, 0, host_root=self.root), 2)
        self.assertFalse(receipt.exists())
        receipt.write_text('{"cold":true}')
        herdr.identity_path("codex", key).write_bytes(
            herdr.identity_bytes("12345678-abcd-1234-abcd-123456789012", "1" * 64))
        session.status_path.write_text("137")
        self.assertEqual(session.finish(None, 0, host_root=self.root), 137)
        self.assertTrue(receipt.exists())
        with mock.patch.object(herdr, "restore", side_effect=[3, AgentBoxError("resume manually")]) as restore:
            self.assertEqual(herdr.recover_crash(key, 137), 3)
            token = herdr._replacing.set({"key": key, "workflow_dirs": []})
            try:
                self.assertEqual(herdr.recover_crash(key, 137), 137)
            finally:
                herdr._replacing.reset(token)
            self.assertEqual(restore.call_args_list, [mock.call(key, allow_cold=True, attachment=None),
                                                     mock.call(key, allow_cold=False, attachment=None)])
        session.status_path.write_text("0")
        self.assertEqual(session.finish(None, 0, host_root=self.root), 0)
        self.assertFalse(receipt.exists())

    def test_detached_hint_includes_the_selected_workspace_in_both_modes(self):
        """A client launched in a nested Git checkout still needs the outer workspace."""
        from contextlib import redirect_stderr
        from io import StringIO
        root = str(self.root / "outer workspace")
        name = "codex-" + "f" * 32
        session = runtime.TmuxSession(name, self.root / "status")
        with (mock.patch.object(runtime, "tmux_session_exists", return_value=True),
              mock.patch.object(paths, "public_launcher", return_value=Path("/bin/agent-box"))):
            for mode in (True, False):
                output = StringIO()
                with redirect_stderr(output):
                    self.assertEqual(session.finish(None if mode else "box", 0,
                                                    host_root=self.root if mode else None, workspace_root=root), 0)
                self.assertIn(herdr.launcher_command(mode, root, "attach", name), output.getvalue())

    def test_an_unrelated_pane_exit_cannot_consume_a_matching_receipt_name(self):
        """A boxed status file must only finalize the plan for its own workspace and mode."""
        self.enterContext(mock.patch.object(paths, "STATE_ROOT", self.root))
        self.enterContext(mock.patch.object(runtime, "HOST_SESSIONS_ROOT", self.root / "host"))
        key, workspace_id = "a" * 32, "1" * 16
        record = {"agent": "codex", "workspace": workspace_id, "host": True, "cold": True}
        receipt = herdr.private_root() / key
        receipt.parent.mkdir(parents=True)
        receipt.write_text(json.dumps(record))
        identity = herdr.identity_path("codex", key)
        identity.write_bytes(b"original")
        scope = self.register_scope(record, key)
        owner = scope.with_suffix(".terminal")
        owner.write_bytes(b"original")
        for selected, host in ((workspace_id, False), ("2" * 16, True)):
            status_file = self.root / "workspaces" / selected / "sessions" / f"codex-{key}.status"
            status_file.parent.mkdir(parents=True)
            session = runtime.TmuxSession("codex-" + key, status_file, selected)
            for status in (0, 7):
                with self.subTest(selected=selected, host=host, status=status):
                    status_file.write_text(str(status))
                    with mock.patch.object(herdr, "read_receipt", side_effect=AssertionError("read another receipt")):
                        self.assertEqual(session.recorded_status(host=host), status)
                    self.assertFalse(status_file.exists())
                    self.assertTrue(scope.is_file())
                    self.assertEqual(json.loads(receipt.read_text()), record)
                    self.assertEqual(identity.read_bytes(), b"original")
                    self.assertEqual(owner.read_bytes(), b"original")

    def test_attachment_only_recovers_the_selected_workspace_mode_and_container(self):
        """Matching names or terminal owners cannot redirect a failed attach to another launch."""
        self.enterContext(mock.patch.object(paths, "STATE_ROOT", self.root))
        self.enterContext(mock.patch.object(runtime, "HOST_SESSIONS_ROOT", self.root / "host"))
        self.enterContext(mock.patch.object(herdr, "terminal", return_value=True))
        os.environ.update(HC_TERMINAL_SOCKET="/core.sock", HC_TERMINAL_ID="t1")
        key, workspace_id = "a" * 32, "1" * 16
        name = f"codex-{key}"
        record = {"agent": "codex", "workspace": workspace_id, "host": False, "container": "box-a",
                  "cwd": str(self.root), "socket": "/core.sock", "terminal": "t1", "created_ms": 1}
        receipt = herdr.private_root() / key
        receipt.parent.mkdir(parents=True)
        receipt.write_text(json.dumps(record))
        scope = self.register_scope(record, key)
        with mock.patch.object(herdr, "restore", return_value=0) as restore:
            self.assertEqual(herdr.recover_attachment(name, 7, workspace_id=workspace_id, host=True), 7)
            self.assertEqual(herdr.recover_attachment(name, 7, workspace_id="2" * 16, host=False, container="box-a"), 7)
            self.assertEqual(herdr.recover_attachment(name, 7, workspace_id=workspace_id, host=False, container="box-b"), 7)
            restore.assert_not_called()
            self.assertEqual(herdr.recover_attachment(name, 7, workspace_id=workspace_id, host=False, container="box-a"), 0)
        restore.assert_called_once_with(key, allow_cold=True, attachment=(scope, "box-a"))

    def test_crash_with_inaccessible_receipt_preserves_the_providers_failure(self):
        """Permission failures must give manual instructions and keep the original status."""
        from contextlib import redirect_stderr
        from io import StringIO
        with (mock.patch.object(Path, "lstat", side_effect=PermissionError("receipt unavailable")),
              mock.patch.object(paths, "public_launcher", return_value=Path("/bin/agent-box")),
              mock.patch.object(herdr, "restore") as restore, redirect_stderr(StringIO()) as stderr):
            self.assertEqual(herdr.recover_crash("a" * 32, 17), 17)
        restore.assert_not_called()
        self.assertIn("agent-box attach", stderr.getvalue())
        self.assertIn("agent-box --host attach", stderr.getvalue())

    def test_observer_retires_a_failed_session_even_with_a_known_manual_only_identity(self):
        """An identity alone cannot keep a record whose launch permanently excludes cold recovery."""
        key, workspace = "a" * 32, "1" * 16
        self.enterContext(mock.patch.object(paths, "STATE_ROOT", self.root))
        self.enterContext(mock.patch.object(runtime, "HOST_SESSIONS_ROOT", self.root / "host"))
        self.enterContext(mock.patch.object(runtime, "inside_box", return_value=False))
        directory = runtime.HOST_SESSIONS_ROOT / workspace
        directory.mkdir(parents=True)
        status = directory / ("codex-" + key + ".status")
        status.write_text("7")
        herdr.private_root().mkdir(parents=True)
        receipt = herdr.private_root() / key
        record = dict(agent="codex", host=True, workspace=workspace, cold=False)
        receipt.write_text(json.dumps(record))
        self.register_scope(record, key)
        identity = herdr.identity_path("codex", key)
        identity.write_bytes(herdr.identity_bytes("12345678-abcd-1234-abcd-123456789012", "1" * 64))
        with (mock.patch("select.poll"),
              mock.patch.object(herdr, "terminal_info", side_effect=AssertionError("kept polling Core"))):
            herdr.watch_exit(key)
        self.assertFalse(receipt.exists())
        self.assertFalse(identity.exists())
        self.assertEqual(status.read_text(), "7")

    def test_external_exit_keeps_manual_guidance_after_silent_observer_cleanup(self):
        """An attached client must diagnose an early external exit even after its receipt is gone."""
        from contextlib import redirect_stderr
        from io import StringIO

        workspace_id = "b" * 16
        project = self.root / "project with spaces"
        project.mkdir()
        self.enterContext(mock.patch.object(paths, "STATE_ROOT", self.root))
        self.enterContext(mock.patch.object(runtime, "STATE_ROOT", self.root))
        self.enterContext(mock.patch.object(runtime, "HOST_SESSIONS_ROOT", self.root / "host"))
        self.enterContext(mock.patch.object(runtime, "inside_box", return_value=False))
        self.enterContext(mock.patch.object(paths, "public_launcher", return_value=Path("/usr/bin/agent-box")))
        herdr.private_root().mkdir(parents=True)
        cases = ((True, True, False), (False, True, True), (False, False, False), (True, False, True))
        for index, (host, observer_first, finish) in enumerate(cases, 1):
            with self.subTest(host=host, observer_first=observer_first, finish=finish):
                key = str(index) * 32
                name = f"codex-{key}"
                directory = (runtime.HOST_SESSIONS_ROOT / workspace_id if host else
                             runtime.workspace_state_root(workspace_id) / "sessions")
                directory.mkdir(parents=True, exist_ok=True)
                status = directory / f"{name}.status"
                status.write_text("7")
                record = {"agent": "codex", "host": host, "workspace": workspace_id, "cold": False,
                          "root": str(project), "container": None if host else "box", "api_provider": "fixture-api"}
                receipt = herdr.private_root() / key
                receipt.write_text(json.dumps(record))
                receipt.chmod(0o600)
                scope = self.register_scope(record, key)
                if observer_first:
                    with mock.patch("select.poll"), redirect_stderr(StringIO()) as silent:
                        herdr.watch_exit(key)
                    self.assertEqual(silent.getvalue(), "")
                    self.assertFalse(receipt.exists())
                session = runtime.TmuxSession(name, status, workspace_id)
                with redirect_stderr(StringIO()) as output:
                    if finish:
                        rc = session.finish(None if host else "box", 0, host_root=directory if host else None,
                                            workspace_root=str(project))
                    else:
                        rc = session.recorded_status(host=host, workspace_root=str(project))
                self.assertEqual(rc, 7)
                picker = "NAME" if observer_first else "fixture-api"
                hint = herdr.launcher_command(host, str(project), "--no-tmux", "ext", picker, "codex")
                self.assertEqual(output.getvalue().count(hint), 1)
                self.assertEqual(output.getvalue().count("exit status 7"), 1)
                self.assertNotIn("resume", output.getvalue())
                self.assertFalse(scope.exists())
                self.assertFalse(receipt.exists())
                with self.assertRaisesRegex(AgentBoxError, "recovery record expired") as expired:
                    herdr._restore_record(key, True, None)
                for mode in (False, True):
                    hint = herdr.launcher_command(mode, "", "--no-tmux", "ext", "NAME", "PROVIDER")
                    self.assertIn(hint, str(expired.exception))

    def test_host_pane_exits_when_the_initial_tmux_client_never_attaches(self):
        """The recorder must see a failure when a detached pane loses its startup client."""
        from agent_box import herdr_pane

        key = "a" * 32
        command = ["/real/tmux", "wait-for", "agent-box-ready-" + key]
        environment = {"TMUX_PANE": "%2", herdr.RUN_ENV: f"codex/{key}", herdr.HELPERS_ENV: "/real/tmux"}
        with (mock.patch.dict(os.environ, environment), mock.patch.object(runtime, "inside_box", return_value=False),
              mock.patch.object(herdr_pane.subprocess, "run", side_effect=subprocess.TimeoutExpired(command, 15)) as run,
              mock.patch.object(herdr_pane, "TerminalProxy") as proxy,
              self.assertRaisesRegex(AgentBoxError, "lost its tmux client before startup.*Relaunch")):
            herdr_pane.run("codex", ["/real/codex"])
        run.assert_called_once_with(command, timeout=15)
        proxy.assert_not_called()

    def test_manual_attachment_only_transfers_ownership_after_tmux_acknowledges_the_client(self):
        """A failed connection must leave the previous terminal responsible for the session."""
        key, workspace = "a" * 32, "1" * 16
        self.enterContext(mock.patch.object(paths, "STATE_ROOT", self.root))
        self.enterContext(mock.patch.object(runtime, "inside_box", return_value=False))
        self.enterContext(mock.patch.object(herdr, "terminal", return_value=True))
        self.enterContext(mock.patch.object(herdr, "terminal_created", return_value=20))
        config = Config()
        self.enterContext(mock.patch.object(runtime, "load_config", return_value=config))
        owner = {"terminal": "t2", "socket": "/core/socket", "created_ms": 20}
        self.enterContext(mock.patch.dict(os.environ, {"HC_TERMINAL_ID": "t2", "HC_TERMINAL_SOCKET": "/core/socket"}))
        observe = self.enterContext(mock.patch.object(herdr, "observe"))
        publish = self.enterContext(mock.patch.object(herdr, "publish", return_value=True))
        herdr.private_root().mkdir(parents=True)
        record = {"agent": "codex", "host": True, "workspace": workspace, "cwd": str(self.root),
                  "terminal": "t1", "socket": "/core/socket", "created_ms": 10}
        receipt = herdr.private_root() / key
        receipt.write_text(json.dumps(record))
        receipt.chmod(0o600)
        scope = self.register_scope(record, key)
        process = mock.Mock()
        start = mock.Mock(return_value=process)
        config.host.herdr_desktop = False
        with mock.patch("subprocess.run", side_effect=AssertionError("started Desktop admission")):
            self.assertIs(herdr.start_attachment(start, ["tmux", "attach"], "codex-" + key, workspace, host=True), process)
        start.assert_called_once_with(["tmux", "attach"])
        self.assertEqual(herdr.attachment_owner(key, record)["terminal"], "t1")
        observe.assert_not_called()
        publish.assert_not_called()
        config.host.herdr_desktop = True
        with mock.patch("subprocess.run", side_effect=subprocess.TimeoutExpired("tmux wait-for", 1)):
            self.assertIs(herdr.start_attachment(start, ["tmux", "attach"], "codex-" + key, workspace, host=True), process)
        self.assertEqual(herdr.attachment_owner(key, record)["terminal"], "t1")
        observe.assert_not_called()
        publish.assert_not_called()
        from errno import ENOSPC
        with (mock.patch("subprocess.run", return_value=subprocess.CompletedProcess([], 0)),
              mock.patch.object(herdr, "atomic_write_json", side_effect=OSError(ENOSPC, "fixture full")),
              mock.patch.object(runtime, "warn") as warn):
            self.assertIs(herdr.start_attachment(start, ["tmux", "attach"], "codex-" + key, workspace, host=True), process)
            self.assertIn("previous terminal still owns", warn.call_args.args[0])
        self.assertEqual(herdr.attachment_owner(key, record)["terminal"], "t1")
        publish.assert_not_called()
        with (mock.patch("subprocess.run", return_value=subprocess.CompletedProcess([], 0)),
              mock.patch.object(herdr, "observe", side_effect=OSError("fixture cannot start the observer")),
              mock.patch.object(runtime, "warn") as warn):
            self.assertIs(herdr.start_attachment(start, ["tmux", "attach"], "codex-" + key, workspace, host=True), process)
            self.assertIn("previous terminal still owns", warn.call_args.args[0])
        self.assertEqual(herdr.attachment_owner(key, record)["terminal"], "t1")
        publish.assert_not_called()
        with mock.patch("subprocess.run", return_value=subprocess.CompletedProcess([], 0)) as acknowledged:
            self.assertIs(herdr.start_attachment(start, ["tmux", "attach"], "codex-" + key, workspace, host=True), process)
        self.assertEqual(acknowledged.call_args.args[0][-1], start.call_args.args[0][-1])
        self.assertEqual(herdr.attachment_owner(key, record), owner)
        self.assertEqual(json.loads(receipt.read_bytes()), record)
        publish.assert_called_once_with(key, self.root)
        herdr.retire("codex", key)
        self.assertFalse(scope.with_suffix(".terminal").exists())

    def test_watch_retries_transient_loss_and_kills_only_the_confirmed_pane(self):
        """A lost socket is not a terminal kill; the same Core terminal must confirm the reason."""
        from types import SimpleNamespace
        self.enterContext(mock.patch.object(paths, "STATE_ROOT", self.root))
        self.enterContext(mock.patch.object(runtime, "CODEX_HOME", self.root))
        self.enterContext(mock.patch.object(runtime, "inside_box", return_value=False))
        self.enterContext(mock.patch("select.poll"))
        self.enterContext(mock.patch("time.sleep"))
        key = "f" * 32
        herdr.private_root().mkdir(parents=True)
        path = herdr.private_root() / key
        record = dict(agent="codex", host=True, cwd=str(self.root), root=str(self.root),
                      workspace="1" * 16, workspace_arg=False, created_ms=10, socket="/unused", terminal="t1")
        path.write_text(json.dumps(record))
        self.register_scope(record, key)
        self.enterContext(mock.patch.object(runtime, "resolved_workspace", return_value=SimpleNamespace(
            cwd=self.root, host_root=self.root)))
        with (mock.patch.object(herdr, "terminal_info", return_value={"created_ms": 10, "reason": "server_stop"}),
              mock.patch("subprocess.run") as kill):
            herdr.watch_exit(key)
            kill.assert_not_called()
        with (mock.patch.object(herdr, "terminal_info", side_effect=[{}, *[{"created_ms": 10, "state": "live"}] * 40, {"created_ms": 10, "reason": "killed"}]),
              mock.patch("subprocess.run", return_value=subprocess.CompletedProcess([], 0)) as kill):
            herdr.watch_exit(key)
            self.assertEqual(kill.call_args.args[0][-3:], ["kill-session", "-t", "=codex-" + key])
            self.assertFalse(path.exists())

    def test_watcher_retries_unreadable_owner_and_never_guesses_from_original_receipt(self):
        """The watcher survives missing storage and waits until it can verify the current owner."""
        self.enterContext(mock.patch.object(paths, "STATE_ROOT", self.root))
        self.enterContext(mock.patch.object(runtime, "inside_box", return_value=False))
        key = "a" * 32
        path = herdr.private_root() / key
        path.parent.mkdir(parents=True)
        record = dict(agent="codex", host=True, cwd=str(self.root), workspace="1" * 16,
                      created_ms=10, socket="/old", terminal="t1")
        path.write_text(json.dumps(record))
        self.register_scope(record, key)
        owner = {"socket": "/new", "terminal": "t2", "created_ms": 20}
        with (mock.patch("select.poll"), mock.patch("time.sleep"),
              mock.patch.object(herdr, "recorded_exit", return_value=None),
              mock.patch.object(herdr, "attachment_owner", side_effect=[PermissionError(), owner, owner]),
              mock.patch.object(herdr, "terminal_info", return_value={"created_ms": 20, "reason": "killed"}) as info,
              mock.patch.object(runtime, "stop_detachable_session") as stop):
            herdr.watch_exit(key)
        info.assert_called_once_with("/new", "t2")
        stop.assert_called_once_with("codex-" + key, runtime.HOST_SESSIONS_ROOT / record["workspace"], container=None)

    def test_core_close_revokes_the_session_while_the_receipt_stays_inaccessible(self):
        """A transferred pane closes on its current owner's request during a receipt outage."""
        key = "a" * 32
        self.enterContext(mock.patch.object(paths, "STATE_ROOT", self.root))
        self.enterContext(mock.patch.object(runtime, "inside_box", return_value=False))
        receipt = herdr.private_root() / key
        receipt.parent.mkdir(parents=True)
        record = {"agent": "codex", "host": True, "workspace": "1" * 16,
                  "created_ms": 10, "socket": "/old", "terminal": "t1"}
        receipt.write_text(json.dumps(record))
        scope = self.register_scope(record, key)
        owner = scope.with_suffix(".terminal")
        owner.write_text(json.dumps({"socket": "/new", "terminal": "t2", "created_ms": 20}))
        unlink = Path.unlink

        def denied(path, **kwargs):
            if path.parent == receipt.parent:
                raise PermissionError("receipt directory unavailable")
            unlink(path, **kwargs)

        with (mock.patch("select.poll"), mock.patch.object(Path, "unlink", denied),
              mock.patch("time.sleep", side_effect=AssertionError("missed the confirmed close")),
              mock.patch.object(herdr, "terminal_info", return_value={"created_ms": 20, "reason": "killed"}) as info,
              mock.patch.object(Path, "is_file", autospec=True, side_effect=lambda path: path == scope),
              mock.patch("subprocess.run", return_value=subprocess.CompletedProcess([], 0)) as kill):
            herdr.watch_exit(key)
        info.assert_called_once_with("/new", "t2")
        self.assertEqual(kill.call_args.args[0][-3:], ["kill-session", "-t", "=codex-" + key])
        self.assertFalse(scope.exists())
        self.assertFalse(owner.exists())
        self.assertTrue(receipt.exists())

    def test_core_close_notifies_a_live_box_recorder_without_running_podman(self):
        """A paused or responsive recorder can receive stop while Podman cannot inspect or exec."""
        import fcntl
        key, workspace = "a" * 32, "1" * 16
        self.enterContext(mock.patch.object(paths, "STATE_ROOT", self.root))
        self.enterContext(mock.patch.object(runtime, "STATE_ROOT", self.root))
        herdr.private_root().mkdir(parents=True)
        receipt = herdr.private_root() / key
        record = dict(agent="codex", host=False, workspace=workspace, terminal="t1",
                      created_ms=1, socket="/unused", container="original")
        receipt.write_text(json.dumps(record))
        scope = self.register_scope(record, key)
        directory = runtime.workspace_state_root(workspace) / "sessions"
        directory.mkdir(parents=True)
        name = "codex-" + key
        with ((directory / (name + ".status")).open("wb") as status,
              receipt.open("rb") as restore,
              mock.patch.object(runtime, "inside_box", return_value=False), mock.patch("select.poll") as poll,
              mock.patch.object(herdr, "terminal_info", return_value={"created_ms": 1, "reason": "killed"}),
              mock.patch("subprocess.run", side_effect=AssertionError("the pane stop must bypass Podman"))):
            fcntl.flock(status, fcntl.LOCK_EX)
            fcntl.flock(restore, fcntl.LOCK_EX)
            poll.return_value.poll.return_value = []
            herdr.watch_exit(key)
        poll.return_value.poll.assert_called_once_with(0)
        self.assertFalse(receipt.exists())
        self.assertFalse(scope.exists())
        self.assertTrue((directory / (name + ".stop")).is_file())

    def test_direct_external_launch_keeps_the_original_api_mode_and_workspace(self):
        """After loss of a direct PTY, the hint must start a new session on the same route."""
        with mock.patch.object(paths, "public_launcher"):
            for host in (False, True):
                with self.subTest(host=host):
                    notice = herdr.direct_notice("codex", host, "cloud", "/original worktree")
                    mode = " --host" if host else ""
                    self.assertIn(f"start a new session with agent-box{mode} --workspace '/original worktree' ext cloud codex", notice)

    def test_unresponsive_box_tmux_uses_the_existing_pane_stop_marker(self):
        """Signal the recorder and block new binds until the fallback command has finished."""
        key, workspace = "a" * 32, "1" * 16
        self.enterContext(mock.patch.dict(os.environ, {"HERDR_APP_HOME": str(self.root / "app")}))
        self.enterContext(mock.patch.object(paths, "STATE_ROOT", self.root))
        self.enterContext(mock.patch.object(runtime, "STATE_ROOT", self.root))
        directory = runtime.workspace_state_root(workspace) / "sessions"
        directory.mkdir(parents=True)
        # An unreadable exit status must leave the explicit Core kill observable.
        os.mkfifo(directory / ("codex-" + key + ".status"))
        herdr.private_root().mkdir(parents=True)
        receipt = herdr.private_root() / key
        record = dict(agent="codex", host=False, workspace=workspace, terminal="t1",
                      created_ms=1, socket="/unused", container="original")
        receipt.write_text(json.dumps(record))
        scope = self.register_scope(record, key)
        tools = self.root / "stop-tools"
        scope.write_text(json.dumps([str(tools)]))
        binds = {"/tools": (tools, False)}

        def blocked(argv, **kwargs):
            self.assertTrue((directory / ("codex-" + key + ".stop")).is_file())
            self.assertEqual(argv[:3], ["podman", "exec", "original"])
            self.assertFalse(scope.exists())
            with runtime.mount_admission_lock(timeout=0):
                runtime.protect_mounts({"/project": (self.root / "project", False)})
                with self.assertRaisesRegex(AgentBoxError, "overlaps a host recovery executable"):
                    runtime.protect_mounts(binds)
            raise subprocess.TimeoutExpired("tmux", kwargs["timeout"])

        with (mock.patch.object(runtime, "inside_box", return_value=False), mock.patch("select.poll"),
              mock.patch.object(herdr, "terminal_info", return_value={"created_ms": 1, "reason": "killed"}),
              mock.patch("subprocess.run", side_effect=blocked)):
            herdr.watch_exit(key)
        self.assertFalse(receipt.exists())
        self.assertTrue((directory / ("codex-" + key + ".stop")).is_file())
        with runtime.mount_admission_lock(timeout=0):
            runtime.protect_mounts(binds)

    def test_pane_stop_marker_is_not_resolved_through_a_link(self):
        """An existing reserved marker still stops the pane when its target is missing."""
        from agent_box import herdr_pane, sessions
        status = self.root / "codex-pane.status"
        marker = status.with_suffix(".stop")
        marker.symlink_to(self.root / "missing")
        self.assertTrue(sessions.request_pane_stop(self.root, "codex-pane"))
        with mock.patch.object(herdr_pane, "wait_for_provider", side_effect=AssertionError("provider started")):
            self.assertEqual(herdr_pane.record(status, ["/bin/false"]), 0)
        self.assertFalse(marker.is_symlink())

    def test_pane_recorder_keeps_startup_failure_when_tmux_returns_success(self):
        """A failed spawn must cross the recorder boundary as a nonzero launcher exit."""
        from errno import EAGAIN
        from agent_box import herdr_pane
        key = "d" * 32
        self.enterContext(mock.patch.object(paths, "STATE_ROOT", self.root))
        for host in (False, True):
            with self.subTest(host=host):
                root = self.root / ("host" if host else "box") / "sessions"
                root.mkdir(parents=True)
                status = root / f"codex-{key}.status"
                session = runtime.TmuxSession(f"codex-{key}", status, "1" * 16)
                with (mock.patch("subprocess.Popen", side_effect=BlockingIOError(EAGAIN, "process limit")),
                      self.assertRaisesRegex(BlockingIOError, "process limit")):
                    herdr_pane.record(status, ["/bin/false"])
                self.assertEqual(herdr.recorded_exit(status), 1)
                with mock.patch.object(runtime, "tmux_session_exists") as active:
                    rc = session.finish(None if host else "box", 0, host_root=root if host else None)
                self.assertEqual(rc, 1)
                self.assertEqual(herdr.recover_crash(key, rc), 1)
                active.assert_not_called()

    def test_oversized_unterminated_record_is_dropped_through_split_terminator(self):
        """Untrusted status bytes cannot turn into terminal text or consume the next valid report."""
        from agent_box.herdr_pane import Reports, END, OPEN
        reports = Reports("codex")
        incoming = bytearray()
        self.assertEqual(reports.feed(b"before" + OPEN + b"x" * 9000, incoming), b"before")
        self.assertEqual(reports.feed(b"tail\x1b", incoming), b"")
        self.assertEqual(reports.feed(b"\\after", incoming), b"after")
        self.assertIn(b"state=done", reports.feed(OPEN + b"state=done" + END, incoming))

    def test_piped_host_provider_does_not_inherit_core_variables(self):
        """Batch and nested host clients cannot publish their own signed recovery command."""
        from agent_box.launch_options import LaunchOptions
        from agent_box.workspace import Workspace
        config = Config()
        config.host.herdr_desktop = True
        config.box.env.set = {"HC_TERMINAL_SOCKET": "/other"}
        self.enterContext(mock.patch.dict(os.environ, {key: "test" for key in herdr.PRIVATE_ENV}))
        self.enterContext(mock.patch("sys.stdin.isatty", return_value=False))
        self.enterContext(mock.patch.object(runtime, "resolved_workspace", return_value=Workspace(self.root, self.root)))
        self.enterContext(mock.patch.object(runtime, "launch_config", return_value=config))
        self.enterContext(mock.patch.object(runtime, "prepare_repository_guidance"))
        self.enterContext(mock.patch.object(runtime, "session_runtime", return_value=self.root / "session"))
        self.enterContext(mock.patch("shutil.which", return_value="/bin/true"))
        self.enterContext(mock.patch.object(runtime, "codex_workflow_storage", return_value=[]))
        with mock.patch("subprocess.call", return_value=3) as call:
            self.assertEqual(runtime.host_main("codex", ["exec", "ok"], LaunchOptions(host=True)), 3)
            self.assertTrue(herdr.PRIVATE_ENV.isdisjoint(call.call_args.kwargs["env"]))

    def test_standalone_interactive_launcher_needs_no_desktop_for_either_setting(self):
        """Enabling the menu must not make ordinary interactive host launches depend on a Core."""
        from agent_box.launch_options import LaunchOptions
        from agent_box.workspace import Workspace
        config = Config()
        self.enterContext(mock.patch("sys.stdin.isatty", return_value=True))
        self.enterContext(mock.patch("sys.stdout.isatty", return_value=True))
        self.enterContext(mock.patch.object(runtime, "resolved_workspace", return_value=Workspace(self.root, self.root)))
        self.enterContext(mock.patch.object(runtime, "launch_config", return_value=config))
        self.enterContext(mock.patch.object(runtime, "prepare_repository_guidance"))
        self.enterContext(mock.patch.object(runtime.host_k3s, "reserve", return_value=None))
        self.enterContext(mock.patch.object(runtime, "session_runtime", return_value=self.root / "session"))
        self.enterContext(mock.patch("shutil.which", side_effect=lambda cmd: "/bin/" + cmd if cmd in {"codex", "tmux"} else None))
        self.enterContext(mock.patch.object(runtime, "codex_workflow_storage", return_value=[]))
        with (mock.patch.object(runtime, "host_tmux_launch", return_value=0) as launch,
              mock.patch.object(herdr, "terminal_info", side_effect=AssertionError("unexpected Core request"))):
            for config.host.herdr_desktop in (False, True):
                self.assertEqual(runtime.host_main("codex", [], LaunchOptions(host=True)), 0)
                self.assertEqual(launch.call_args.args[2][0], "/bin/codex")
                self.assertNotIn("_herdr-pane", launch.call_args.args[2])
                self.assertNotIn("herdr_key", launch.call_args.kwargs)
