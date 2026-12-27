"""``agent-box uninstall``: a way back out.

agent-box reconciles the user's Claude settings, installs skills into a shared
tree and renders credential files. Deleting the program without undoing any of
that leaves a ``statusLine`` pointing at a command that no longer exists, hooks
that fail on every turn, and skill symlinks dangling in a directory Claude
still reads. So the removal has to be a command, and it has to be as careful
about ownership as the installs were: only what agent-box put there.

``--purge`` is the separate, irreversible decision -- it deletes the config
file, which is where the Telegram and Vikunja tokens live.
"""
import contextlib
import errno
import fcntl
import io
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from agent_box import (
    agy_bridge, agy_settings, aws_cloud, claude_settings, cloud, host_k3s, kubeconfigs, mcode_account, paths, registries,
    runtime, upgrades,
)
from agent_box.config import Config
from agent_box.errors import AgentBoxError


class UninstallTestCase(unittest.TestCase):
    """Shared sandbox: nothing here may touch the developer's real home."""

    def setUp(self):
        self.enterContext(mock.patch.object(runtime, "inside_box", return_value=False))
        self.enterContext(mock.patch.object(runtime.host_podman, "_run", return_value=subprocess.CompletedProcess(
            [], 0, '{"host":{"serviceIsRemote":false,"security":{"rootless":true}}}', "")))
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.claude = self.root / "home/.claude"
        self.agy = self.root / "home/.gemini"
        self.enterContext(mock.patch.object(paths, "CONTAINER_AGY_ROOT", self.agy))
        self.enterContext(mock.patch.object(paths, "FREEHAND_HOME", self.root / "home/.freehand"))
        self.shared = self.root / "home/.agents/skills"
        self.shipped = self.root / "shipped"
        self.state = self.root / "state"
        self.enterContext(mock.patch.object(runtime.herdr.paths, "STATE_ROOT", self.state))
        self.enterContext(mock.patch.object(runtime.herdr.paths, "HOST_PRIVATE_STATE_ROOT", self.root / "private-host-state"))
        self.enterContext(mock.patch.object(runtime.herdr.paths, "HOST_LOCK_ROOT", self.root / "host-locks"))
        runtime.herdr.paths.HOST_LOCK_ROOT.mkdir(mode=0o700)
        self.config_root = self.root / "config"
        self.enterContext(mock.patch.multiple(paths, CONFIG_ROOT=self.config_root,
                                              DEFAULT_FUNES_HOME=self.root / "home/.funes",
                                              FUNES_HOME=self.root / "home/.funes"))
        self.credentials = self.state / "runtime/tracker"
        self.notify_credentials = self.state / "runtime/notify.json"
        self.shared.mkdir(parents=True)
        self.shipped.mkdir()
        (self.shipped / "ab-tracker/scripts").mkdir(parents=True)
        (self.shipped / "ab-tracker/SKILL.md").write_text("# vikunja\n")
        (self.shipped / "ab-setup").mkdir()
        (self.shipped / "ab-setup/SKILL.md").write_text("# setup\n")
        self.patches = mock.patch.multiple(
            runtime,
            CLAUDE_HOME=self.claude,
            CODEX_HOME=self.root / "home/.codex",
            AGENT_SKILLS_DIR=self.shared,
            MANAGED_SKILLS_SOURCE=self.shipped,
            STATE_ROOT=self.state,
            CONFIG_ROOT=self.config_root,
            TRACKER_RUNTIME_DIR=self.credentials,
            POLICY_RUNTIME_DIR=self.state / "runtime/policy",
            NOTIFY_CREDENTIALS=self.notify_credentials,
        )
        self.patches.start()
        self.addCleanup(self.patches.stop)
        self.registry_copies = self.state / "runtime/registries"
        registry_patch = mock.patch.object(registries, "REGISTRY_RUNTIME_DIR", self.registry_copies)
        registry_patch.start()
        self.addCleanup(registry_patch.stop)
        self.kubeconfig_copies = self.state / "runtime/kubeconfigs"
        kubeconfig_patch = mock.patch.object(kubeconfigs, "KUBECONFIG_RUNTIME_DIR", self.kubeconfig_copies)
        kubeconfig_patch.start()
        self.addCleanup(kubeconfig_patch.stop)
        self.cloud_copies = self.state / "runtime/cloud"
        cloud_patch = mock.patch.object(cloud, "CLOUD_RUNTIME_DIR", self.cloud_copies)
        cloud_patch.start()
        self.addCleanup(cloud_patch.stop)
        # uninstall removes every k3s sidecar Podman lists; the developer's
        # own clusters must never be in reach of the suite.
        self.remove_cluster = runtime.k3s.remove
        self.clusters = mock.patch.multiple(runtime.k3s, all_workspaces=mock.Mock(return_value=[]),
                                            remove=mock.Mock(return_value=None), has_volume=mock.Mock(return_value=True))
        self.clusters.start()
        self.addCleanup(self.clusters.stop)
        # The same for nested Podman volumes: purge deletes every one Podman lists.
        self.podman_data = mock.patch.multiple(runtime, nested_podman_workspaces=mock.Mock(return_value=[]),
                                               remove_nested_podman_volume=mock.Mock())
        self.podman_data.start()
        self.addCleanup(self.podman_data.stop)
    def _installed_state(self):
        """Everything agent-box would have created on a normal install."""
        settings = self.claude / "settings.json"
        settings.parent.mkdir(parents=True, exist_ok=True)
        claude_settings.reconcile_statusline(settings, True)
        enabled = Config()
        enabled.tracker.enabled = True
        runtime.sync_managed_skills(enabled)
        runtime.claude_skill_links(enabled)
        self.credentials.mkdir(parents=True, exist_ok=True)
        (self.credentials / "token").write_text("tk\n")
        self.notify_credentials.parent.mkdir(parents=True, exist_ok=True)
        self.notify_credentials.write_text("{}")
        (self.registry_copies / "workspaces/ws").mkdir(parents=True)
        (self.registry_copies / "workspaces/ws/auth.json").write_text("{}")
        (self.kubeconfig_copies / "workspaces/ws").mkdir(parents=True)
        (self.kubeconfig_copies / "workspaces/ws/config").write_text("kind: Config\n")
        (self.cloud_copies / "workspaces/ws/yc/credentials").mkdir(parents=True)
        (self.cloud_copies / "workspaces/ws/yc/credentials/dixy").write_text("{}")
        self.config_root.mkdir(parents=True, exist_ok=True)
        (self.config_root / "config.json").write_text("{}")
        return settings

    def _uninstall(self, *args, podman: str | None = None):
        """Run the command with every path it touches pointed at the sandbox.

        ``podman`` is what ``shutil.which`` reports, since finding it is what
        decides whether the workspace boxes are removed at all.
        """
        with mock.patch.object(runtime.shutil, "which", return_value=podman):
            return runtime.uninstall_main(list(args))

class UninstallTests(UninstallTestCase):
    def test_freehand_refresh_and_uninstall_leave_user_settings_instructions_and_skills_intact(self):
        """An existing native account opts in on the host, and only marked additions can be retired."""
        from agent_box.config import NotificationsConfig

        home = paths.FREEHAND_HOME
        skill = home / "skills/ab-tracker"
        setup = home / "skills/ab-setup"
        personal = home / "skills/my-skill/SKILL.md"
        personal.parent.mkdir(parents=True)
        personal.write_text("my skill")
        instructions = home / "AGENTS.md"
        instructions.write_bytes(b"my notes\r\n")
        user = {"hooks": {"post_turn": ["my hook", {"command": "another", "timeout_s": 3}],
                          "pre_bash": ["check"]},
                "mcp_servers": {"mine": {"url": "https://private.invalid", "headers": {"token": "mine"}}},
                "projects": {"/work": "trusted", "/elsewhere": "untrusted"}, "notify": "system",
                "instruction_fallbacks": ["CUSTOM.md"]}
        path = home / "config.json"
        path.write_text(json.dumps(user))
        saved = Config()
        saved.tracker.enabled = True
        saved.workflow.delegation_grant = True
        saved.host.notifications = NotificationsConfig(True, "bot-secret", "123")
        saved.box.browser.enabled = True
        with (mock.patch.multiple(runtime, BUILD_STATE=self.state / "build", XDG_CACHE_HOME=self.root / "cache"),
              mock.patch.object(runtime.host_podman, "mount_inspector", return_value=None)):
            runtime.apply_config(saved)
            current = json.loads(path.read_bytes())
            turns = current["hooks"]["post_turn"]
            self.assertEqual(turns[:-1], user["hooks"]["post_turn"])
            self.assertIn("/usr/local/bin/agent-box notify freehand", turns[-1])
            self.assertIn("exec agent-box notify freehand", turns[-1])
            self.assertIn("agent_box_browser", current["mcp_servers"])
            self.assertNotIn("bot-secret", path.read_text())
            self.assertEqual(current["notify"], "system")
            self.assertIn("BEGIN AGENT-BOX delegation", instructions.read_text())
            self.assertTrue((skill / runtime.MANAGED_SKILL_MARKER).is_file())
            self.assertTrue((setup / runtime.MANAGED_SKILL_MARKER).is_file())
            (self.shipped / "ab-tracker/SKILL.md").write_text("new package")
            current["projects"]["/new"] = user["projects"]["/new"] = "trusted"
            path.write_text(json.dumps(current))
            runtime.apply_config(saved)
            self.assertEqual((skill / "SKILL.md").read_text(), "new package")
            self.assertEqual(json.loads(path.read_bytes()), current)
            self.assertEqual(self._uninstall(), 0)
        self.assertEqual(json.loads(path.read_bytes()), user)
        self.assertEqual(instructions.read_bytes(), b"my notes\r\n")
        self.assertFalse(skill.exists())
        self.assertFalse(setup.exists())
        self.assertEqual(personal.read_text(), "my skill")

    def test_uninstall_revokes_only_managed_delegation_in_both_personal_files(self):
        """Revocation must work even when the saved configuration no longer requests a grant."""
        from agent_box.repo_binding import block_text

        self._installed_state()
        paths = (runtime.CODEX_HOME / "AGENTS.md", self.claude / "CLAUDE.md")
        before = b"I authorize agent-box to delegate reviews for this project.\r\n"
        after = b"\r\nPersonal notes"
        for path in paths:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(before + block_text("Older grant\n", "delegation").encode() + after)
        with contextlib.redirect_stdout(io.StringIO()) as report:
            self.assertEqual(self._uninstall(), 0)
        for path in paths:
            self.assertIn(str(path), report.getvalue())
            self.assertEqual(path.read_bytes(), before + after)

    def test_purge_ignores_non_utf8_personal_text_only_when_no_grant_may_remain(self):
        """A possible authorization needs manual cleanup, but unrelated file encodings must not block purge."""
        from agent_box.repo_binding import block_text

        self._installed_state()
        path = self.claude / "CLAUDE.md"
        personal = b"Personal notes: caf\xe9"
        marked = block_text("Older grant\n", "delegation").encode() + personal
        path.write_bytes(marked)
        with contextlib.redirect_stdout(io.StringIO()) as report:
            self.assertEqual(self._uninstall("--purge", "--yes"), 1)
        self.assertIn(f"grant unchanged in {path}", report.getvalue())
        self.assertEqual(path.read_bytes(), marked)
        self.assertTrue(self.config_root.exists())

        path.write_bytes(personal)
        with contextlib.redirect_stdout(io.StringIO()) as report:
            self.assertEqual(self._uninstall("--purge", "--yes"), 0)
        self.assertNotIn(str(path), report.getvalue())
        self.assertEqual(path.read_bytes(), personal)
        self.assertFalse(self.config_root.exists())

    def test_uninstall_flags_ambiguous_grants_and_still_cleans_independent_files(self):
        """An edited authorization may remain active and needs an explicit warning before purge."""
        from agent_box.repo_binding import block_text

        self._installed_state()
        codex = runtime.CODEX_HOME / "AGENTS.md"
        codex.parent.mkdir(parents=True, exist_ok=True)
        grant = block_text("Older grant\n", "delegation")
        codex.write_text(grant + grant)
        claude = self.claude / "CLAUDE.md"
        claude.write_text(grant + "user text")
        with contextlib.redirect_stdout(io.StringIO()) as report:
            self.assertEqual(self._uninstall("--purge", "--yes"), 1)
        self.assertIn(str(codex), report.getvalue())
        self.assertEqual(codex.read_text(), grant + grant)
        self.assertEqual(claude.read_text(), "user text")
        self.assertTrue(self.config_root.exists())

    def test_purge_on_a_lease_free_mount_reports_inactive_copies_and_removes_live_profiles(self):
        """A late editor write can survive purge in the provider home outside launcher state."""
        import fcntl
        from agent_box import agent_profiles
        self._installed_state()
        profile = self.claude / "agents/ab-worker.md"
        agent_profiles.reconcile_file(profile, "owned", [])
        control = fcntl.fcntl

        def unavailable(file, cmd, *args):
            if cmd == fcntl.F_SETLEASE:
                raise PermissionError("unsupported")
            return control(file, cmd, *args)

        with (profile.open("r+b") as editor, mock.patch.object(fcntl, "fcntl", unavailable),
              mock.patch("sys.stdout", new_callable=io.StringIO) as report):
            self.assertEqual(self._uninstall("--purge", "--yes"), 0)
            editor.write(b"finished")
        self.assertFalse(self.state.exists())
        self.assertFalse(self.config_root.exists())
        self.assertFalse(profile.exists())
        saved, = profile.parent.glob("*/ab-worker.md.saved")
        self.assertIn(str(saved), report.getvalue())
        self.assertEqual(saved.read_bytes(), b"finished")

    def test_open_native_profile_defers_purge_but_allows_independent_credential_cleanup(self):
        """A live editor needs a retry without keeping rendered credentials usable until then."""
        from agent_box import agent_profiles
        profile = runtime.CODEX_HOME / "agents/ab-scout.toml"
        for args in ((), ("--purge", "--yes")):
            with self.subTest(args=args):
                self._installed_state()
                agent_profiles.reconcile_file(profile, "owned", [])
                with profile.open("r+b"), mock.patch("sys.stdout", new_callable=io.StringIO) as report:
                    self.assertEqual(self._uninstall(*args), 1)
                    self.assertIn(str(profile), report.getvalue())
                    self.assertEqual(profile.read_text(), "owned")
                    self.assertTrue((self.config_root / "config.json").exists())
                    self.assertTrue(self.state.is_dir())
                    for path in (self.notify_credentials, self.credentials, self.registry_copies,
                                 self.kubeconfig_copies, self.cloud_copies):
                        self.assertFalse(path.exists(), path)
                self.assertEqual(self._uninstall(*args), 0)
                self.assertFalse(profile.exists())
                self.assertEqual(self.config_root.exists(), not args)

    def test_uninstall_cleans_antigravity_integrations_without_removing_workspace_accounts(self):
        """Verify private mounts before removing owned integrations while preserving both accounts."""
        workspace = paths.agy_state_root(self.state, "0123456789abcdef")
        for root in (self.agy, workspace):
            profile = paths.agy_settings_path(root)
            profile.parent.mkdir(parents=True)
            profile.write_text('{"permissions":{"deny":["command(git push)"]},"modelProvider":"gemini"}')
            (profile.parent / "fixture-login").write_text("login")
            agy_settings.reconcile_settings(root, workflow_permissions=True, statusline=True, container=root == workspace)
            agy_settings.reconcile_skills(root, self.shared)
            agy_settings.reconcile_hooks(root, notify=True, herdr_desktop=True)
            (paths.agy_config_dir(root) / agy_bridge.LOCK).touch()
            isolated, personal_browser = agy_bridge.server_names()
            preexisting_servers = {personal_browser: agy_bridge.server_entry(personal_browser)}
            paths.agy_mcp_path(root).write_text(json.dumps({"mcpServers": preexisting_servers}))
            agy_bridge.reconcile_servers(root, (isolated, personal_browser), False)
        linked = workspace.with_name("fedcba9876543210")
        personal = self.root / "personal"
        agy_settings.reconcile_hooks(personal, notify=True)
        linked.symlink_to(personal, target_is_directory=True)
        snapshots = {path: path.read_bytes() for root in (self.agy, workspace, personal)
                     for path in root.rglob("*") if path.is_file()}
        with (contextlib.redirect_stdout(io.StringIO()),
              mock.patch.object(runtime, "managed_container_names", return_value=[]) as boxes):
            with self.assertRaisesRegex(AgentBoxError, "cannot verify workspace agy directory") as refusal:
                self._uninstall(podman="/bin/true")
            self.assertIn(str(linked), str(refusal.exception))
            self.assertEqual(linked.readlink(), personal)
            for path, contents in snapshots.items():
                self.assertEqual(path.read_bytes(), contents, path)
            boxes.assert_not_called()

            linked.unlink()
            self.assertEqual(self._uninstall(podman="/bin/true"), 0)
            self.assertEqual(boxes.call_args_list,
                             [mock.call(strict=True), mock.call(strict=True, executable="/bin/true", local=True)])
        for root in (self.agy, workspace):
            profile = paths.agy_settings_path(root)
            self.assertEqual(json.loads(profile.read_text()),
                             {"permissions": {"deny": ["command(git push)"]}, "modelProvider": "gemini"})
            self.assertEqual((profile.parent / "fixture-login").read_text(), "login")
            self.assertEqual(json.loads(paths.agy_hooks_path(root).read_text()), {})
            self.assertEqual(json.loads(paths.agy_skills_config_path(root).read_text()), {})
            self.assertFalse(paths.agy_permissions_marker_path(root).exists())
            self.assertFalse(paths.agy_skills_marker_path(root).exists())
            registry = paths.agy_mcp_path(root)
            self.assertEqual(json.loads(registry.read_text()), {"mcpServers": preexisting_servers})
            self.assertFalse(os.path.lexists(agy_bridge.pending_registration(registry)))
        personal_hooks = paths.agy_hooks_path(personal)
        self.assertEqual(personal_hooks.read_bytes(), snapshots[personal_hooks])

    def test_uninstall_ignores_antigravity_profiles_without_receipts(self):
        """A malformed native profile and its directory links cannot block uninstall or purge."""
        self._installed_state()
        native = (paths.agy_settings_path(), paths.agy_hooks_path(), paths.agy_skills_config_path(),
                  paths.agy_mcp_path())
        for path in native:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(b"{")
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(self._uninstall(), 0)
            moved = self.agy.rename(self.agy.with_name("personal-profile"))
            self.agy.symlink_to(moved, target_is_directory=True)
            self.assertEqual(self._uninstall("--purge", "--yes"), 0)
        self.assertEqual(self.agy.readlink(), moved)
        for path in native:
            self.assertEqual(path.read_bytes(), b"{")
        self.assertFalse(self.state.exists())
        self.assertFalse(self.config_root.exists())

    def test_uninstall_checks_antigravity_settings_and_hooks_receipts_independently(self):
        """An unmanaged file cannot prevent retirement of its owned neighbor."""
        settings, hooks = paths.agy_settings_path(), paths.agy_hooks_path()
        for unmanaged, managed, receipt, reconcile in (
            (settings, hooks, paths.agy_hooks_marker_path(),
             lambda: agy_settings.reconcile_hooks(self.agy, notify=True)),
            (hooks, settings, paths.agy_permissions_marker_path(),
             lambda: agy_settings.reconcile_settings(self.agy, statusline=True)),
        ):
            with self.subTest(unmanaged=unmanaged):
                unmanaged.parent.mkdir(parents=True, exist_ok=True)
                unmanaged.write_bytes(b"{")
                self.assertTrue(reconcile())
                with contextlib.redirect_stdout(io.StringIO()):
                    result = self._uninstall()
                self.assertFalse(receipt.exists())
                self.assertEqual(json.loads(managed.read_text()), {})
                self.assertEqual(unmanaged.read_bytes(), b"{")
                unmanaged.unlink()
                self.assertEqual(result, 0)

    def test_uninstall_reports_corrupt_or_redirected_owned_antigravity_profiles(self):
        """Keep receipts and native files when owned cleanup requires a repair."""
        self._installed_state()
        agy_settings.reconcile_settings(self.agy, statusline=True)
        agy_settings.reconcile_hooks(self.agy, notify=True)
        agy_settings.reconcile_skills(self.agy, self.shared)
        registry = paths.agy_mcp_path()
        (registry.parent / agy_bridge.LOCK).touch()
        agy_bridge.reconcile_servers(self.agy, (runtime.BROWSER_MCP_SERVER_NAME,), False)
        receipts = (paths.agy_permissions_marker_path(), paths.agy_hooks_marker_path(),
                    paths.agy_skills_marker_path(), agy_bridge.pending_registration(registry))
        native = (paths.agy_settings_path(), paths.agy_hooks_path(), paths.agy_skills_config_path(), registry)
        original = {path: path.read_bytes() for path in native}
        for path in native:
            path.write_bytes(b"{")
        corrupt = {path: path.read_bytes() for path in (*native, *receipts)}
        with contextlib.redirect_stdout(io.StringIO()) as report:
            self.assertEqual(self._uninstall("--purge", "--yes"), 1)
        for path in native:
            self.assertIn(str(path), report.getvalue())
        self.assertEqual({path: path.read_bytes() for path in corrupt}, corrupt)

        for path, contents in original.items():
            path.write_bytes(contents)
        moved = self.agy.rename(self.agy.with_name("personal-profile"))
        self.agy.symlink_to(moved, target_is_directory=True)
        with contextlib.redirect_stdout(io.StringIO()) as report:
            self.assertEqual(self._uninstall("--purge", "--yes"), 1)
        self.assertEqual(report.getvalue().count(f"Redirected Antigravity directory {self.agy}"), len(receipts))
        self.assertEqual(self.agy.readlink(), moved)
        self.assertEqual({path: path.read_bytes() for path in native}, original)
        self.assertEqual({path: path.read_bytes() for path in receipts}, {path: corrupt[path] for path in receipts})
        self.assertTrue(self.state.is_dir())
        self.assertTrue(self.config_root.is_dir())

    def test_uninstall_reports_antigravity_receipts_it_cannot_check(self):
        """An inaccessible receipt may still identify owned data that blocks purge."""
        self._installed_state()
        receipts = (paths.agy_permissions_marker_path(), paths.agy_hooks_marker_path(),
                    paths.agy_skills_marker_path(), agy_bridge.pending_registration(paths.agy_mcp_path()))
        lstat = Path.lstat

        def denied(path):
            if path in receipts:
                raise PermissionError(errno.EACCES, os.strerror(errno.EACCES), str(path))
            return lstat(path)

        with mock.patch.object(Path, "lstat", denied), contextlib.redirect_stdout(io.StringIO()) as report:
            self.assertEqual(self._uninstall("--purge", "--yes"), 1)
        for path in receipts:
            self.assertIn(str(path), report.getvalue())
        self.assertTrue(self.state.is_dir())
        self.assertTrue(self.config_root.is_dir())

    def test_uninstall_cleans_only_idle_owned_minimax_commands(self):
        """Cleanup after a box crash cannot touch active sessions, linked profiles or edited hooks."""
        self._installed_state()
        bridge = runtime.mcode_bridge
        parent = runtime.herdr.paths.mcode_state_root(self.state, "1" * 16)
        host, box, outside = self.root / "host", parent / "work", self.root / "outside"
        named = self.root / ".minimax-work"
        for directory in (box, outside, named):
            directory.mkdir(parents=True)
            (directory / bridge.LOCK).touch()
            entry = bridge.hook_entry()
            (directory / "hooks.json").write_text(json.dumps({"hooks": {"Stop": [entry, dict(entry, custom=True)]}}))
        (parent / "linked").symlink_to(outside, target_is_directory=True)
        (self.root / ".minimax-linked").symlink_to(outside, target_is_directory=True)
        untouched = (outside / "hooks.json").read_bytes()
        with (mock.patch.dict("os.environ", {"MINIMAX_DATA_DIR": str(host)}),
              mock.patch.object(bridge.paths, "MCODE_PROFILES_HOME", self.root),
              mock.patch.object(runtime, "managed_container_names", return_value=[]),
              mock.patch.object(runtime.k3s, "all_workspaces", return_value=[]),
              mock.patch.object(runtime, "nested_podman_workspaces", return_value=[]),
              bridge.registrations(host, {}, ["Stop"]),
              bridge.registrations(self.root / ".minimax-running", {}, ["Stop"])):
            self.assertEqual(self._uninstall(podman="/bin/true"), 0)
            self.assertIn("Stop", (host / "hooks.json").read_text())
            self.assertIn("Stop", (self.root / ".minimax-running/hooks.json").read_text())
        self.assertEqual(json.loads((named / "hooks.json").read_text())["hooks"]["Stop"], [dict(entry, custom=True)])
        self.assertEqual(json.loads((box / "hooks.json").read_text())["hooks"]["Stop"], [dict(entry, custom=True)])
        self.assertEqual((outside / "hooks.json").read_bytes(), untouched)

    def test_uninstall_finds_interrupted_linked_native_profiles_only_with_owned_edits(self):
        """A named profile can be a link even when uninstall runs from a different login."""
        self._installed_state()
        bridge = runtime.mcode_bridge
        original = self.root / "account"
        original.mkdir()
        alias = self.root / ".minimax-work"
        alias.symlink_to(original)
        (original / bridge.LOCK).touch()
        path = original / "hooks.json"
        user = {"enabled": True, "hooks": {"Stop": [{"hooks": [{"type": "command", "command": "mine"}]}]}}
        path.write_text(json.dumps(user))
        runtime.apply_config(None, mcode_session=(original, {runtime.BROWSER_MCP_SERVER_NAME}, ["Stop"]))
        self.assertIn("--mcode-event", path.read_text())
        models = [dict(provider="mcode", model="minimax/MiniMax-M4", effort="low")]
        scout = original / "agents/ab-scout/agent.md"
        marker = scout.with_name("agent.md.agent-box")
        with (mock.patch.dict(os.environ, MINIMAX_DATA_DIR=str(self.root / "other")),
              mock.patch.object(bridge.paths, "MCODE_PROFILES_HOME", self.root),
              mock.patch.object(runtime, "managed_container_names", return_value=[]),
              mock.patch.object(runtime.k3s, "all_workspaces", return_value=[]),
              mock.patch.object(runtime, "nested_podman_workspaces", return_value=[])):
            with bridge.registrations(original, {runtime.BROWSER_MCP_SERVER_NAME}, ["Stop"], scout=models):
                self.assertEqual(bridge.cleanup_profiles(self.state), [])
                self.assertIn("--mcode-event", path.read_text())
                self.assertTrue(scout.is_file())
            runtime.apply_config(None, mcode_session=(original, {runtime.BROWSER_MCP_SERVER_NAME}, ["Stop"],
                                                       True, None, False, models))
            self.assertTrue(scout.is_file() and marker.is_file())
            self.assertEqual(self._uninstall(podman="/bin/true"), 0)
        self.assertTrue(alias.is_symlink())
        self.assertFalse(scout.exists())
        self.assertFalse(marker.exists())
        self.assertEqual(json.loads(path.read_text()), user)
        self.assertEqual(json.loads((original / "mcp.json").read_bytes())["mcpServers"], {})
        self.assertFalse(list(original.glob(".agent-box-*.pending")))

    def test_user_entries_in_the_scout_directory_path_are_skipped_without_following_them(self):
        """An account can share agents via a link without ever hosting a native scout."""
        from agent_box import agent_profiles
        self._installed_state()
        bridge = runtime.mcode_bridge
        models = [dict(provider="mcode", model="minimax/MiniMax-M4", effort="low")]
        entries = {}
        targets = []
        for index, relative in enumerate(("agents", "agents/ab-scout")):
            for kind in ("link", "dangling", "file"):
                home = self.root / f".minimax-{kind}{index}"
                entry = home / relative
                entry.parent.mkdir(parents=True)
                (home / bridge.LOCK).touch()
                target = self.root / f"shared-{kind}{index}"
                if kind == "file":
                    entry.write_text("personal")
                else:
                    entry.symlink_to(target)
                    if kind == "link":
                        target_home = self.root / f"fixture-{index}"
                        target_home.mkdir()
                        agent_profiles.sync_mcode(target_home, models)
                        (target_home / relative).rename(target)
                        targets.append(next(target.rglob("agent.md")))
                entries[entry] = entry.lstat().st_ino
                with self.assertRaises(OSError):
                    agent_profiles.sync_mcode(home, models)
        with (mock.patch.object(bridge.paths, "MCODE_PROFILES_HOME", self.root),
              mock.patch.dict(os.environ, MINIMAX_DATA_DIR=str(self.root / ".minimax-link0"))):
            for args in ((), ("--purge", "--yes")):
                with self.subTest(args=args), mock.patch("sys.stdout", new_callable=io.StringIO) as report:
                    self.assertEqual(self._uninstall(*args), 0)
                    for entry, inode in entries.items():
                        self.assertEqual(entry.lstat().st_ino, inode)
                        self.assertIn(str(entry), report.getvalue())
                    self.assertTrue(all(target.is_file() for target in targets))
                    self.assertFalse(list(self.root.glob("shared-dangling*")))

    def test_uninstall_preserves_edited_scout_and_recovery_outside_purge_roots_without_failure(self):
        """A deliberately preserved user file in another home cannot require endless retries."""
        self._installed_state()
        bridge = runtime.mcode_bridge
        account = self.root / "account"
        account.mkdir()
        (account / bridge.LOCK).touch()
        (self.root / ".minimax-custom").symlink_to(account)
        models = [dict(provider="mcode", model="minimax/MiniMax-M4", effort="low")]
        runtime.apply_config(None, mcode_session=(account, (), (), True, None, False, models))
        profile = account / "agents/ab-scout/agent.md"
        profile.write_text("edited")
        saved = profile.parent / ".agent-box-retire-12345678" / profile.name
        saved.parent.mkdir()
        saved.write_text("first")
        with (mock.patch.dict(os.environ, MINIMAX_DATA_DIR=str(self.root / "other")),
              mock.patch.object(bridge.paths, "MCODE_PROFILES_HOME", self.root)):
            for args in ((), ("--purge", "--yes")):
                with self.subTest(args=args), mock.patch("sys.stdout", new_callable=io.StringIO) as report:
                    self.assertEqual(self._uninstall(*args), 0)
                    self.assertIn(str(profile), report.getvalue())
                    self.assertIn(str(saved.parent), report.getvalue())
                    self.assertEqual((profile.read_text(), saved.read_text()), ("edited", "first"))
                    self.assertEqual(self.state.exists(), not args)

    def test_active_custom_account_under_state_defers_purge_even_through_an_alias(self):
        """A busy lock hides any pending scout edits from the idle cleanup pass."""
        self._installed_state()
        bridge = runtime.mcode_bridge
        account = self.state / "custom"
        alias = self.root / "selected"
        alias.symlink_to(account)
        models = [dict(provider="mcode", model="minimax/MiniMax-M4", effort="low")]
        with mock.patch.dict(os.environ, MINIMAX_DATA_DIR=str(alias)):
            with bridge.registrations(account, (), scout=models):
                self.assertEqual(self._uninstall("--purge", "--yes"), 1)
                self.assertTrue((account / "agents/ab-scout/agent.md").exists())
            self.assertEqual(self._uninstall("--purge", "--yes"), 0)
            self.assertFalse(self.state.exists())

    def test_purge_inside_relocated_provider_homes_preserves_late_edits_and_recovery_files(self):
        """The same retirement window applies to a provider home relocated below launcher state."""
        from agent_box import agent_profiles
        self._installed_state()
        codex, claude = self.state / "codex", self.config_root / "claude"
        with mock.patch.multiple(runtime, CODEX_HOME=codex, CLAUDE_HOME=claude):
            profile = codex / "agents/ab-scout.toml"
            agent_profiles.reconcile_file(profile, "owned", [])
            rename = os.rename

            def save(source, destination):
                rename(source, destination)
                if source.resolve() == profile:
                    profile.write_text("editor save")

            with mock.patch.object(os, "rename", save):
                self.assertEqual(self._uninstall("--purge", "--yes"), 1)
            self.assertEqual(profile.read_text(), "editor save")
            profile = profile.parent.rename(codex / "renamed") / profile.name
            self.assertEqual(self._uninstall("--purge", "--yes"), 1)
            self.assertEqual(profile.read_text(), "editor save")
            saved = claude / "agents/.agent-box-retire-12345678/ab-worker.md.saved"
            saved.parent.mkdir(parents=True, exist_ok=True)
            profile.rename(saved)
            self.assertEqual(self._uninstall("--purge", "--yes"), 1)
            self.assertEqual(saved.read_text(), "editor save")
            saved.rename(self.root / "rescued")
            saved.parent.rmdir()
            self.assertEqual(self._uninstall("--purge", "--yes"), 0)

    def test_purge_finds_prior_custom_accounts_and_displaced_edits_without_shell_selection(self):
        """A previous --env override is absent from the shell that later uninstalls."""
        self._installed_state()
        bridge = runtime.mcode_bridge
        account = self.state / "previous" / "custom"
        profile = account / "agents/ab-scout/agent.md"
        models = [dict(provider="mcode", model="minimax/MiniMax-M4", effort="low")]
        with mock.patch.dict(os.environ, MINIMAX_DATA_DIR=str(self.root / "unrelated")):
            with bridge.registrations(account, (), scout=models):
                profile.write_text("saved")
            self.assertEqual(self._uninstall("--purge", "--yes"), 1)
            self.assertEqual(profile.read_text(), "saved")
            self.assertTrue(self.config_root.exists())
            saved = profile.parent / ".agent-box-retire-12345678/agent.md"
            saved.parent.mkdir()
            profile.rename(saved)
            (account / bridge.LOCK).unlink()
            profile.with_name("agent.md.agent-box").unlink()
            self.assertEqual(self._uninstall("--purge", "--yes"), 1)
            self.assertEqual(saved.read_text(), "saved")
            saved.rename(self.root / "rescued")
            saved.parent.rmdir()
            self.assertEqual(self._uninstall("--purge", "--yes"), 0)

    def test_editor_save_during_volume_removal_survives_purge_and_retry(self):
        """The account can change between preflight and recursive removal of the private tree."""
        self._installed_state()
        bridge = runtime.mcode_bridge
        account = bridge.paths.mcode_state_root(self.state, "1" * 16) / "custom"
        profile = account / "agents/ab-scout/agent.md"
        profile.parent.mkdir(parents=True)
        (account / bridge.LOCK).touch()
        self.enterContext(mock.patch.object(runtime, "managed_container_names", return_value=[]))
        runtime.nested_podman_workspaces.return_value = ["1" * 16]
        runtime.remove_nested_podman_volume.side_effect = lambda _: profile.write_text("late")
        self.assertEqual(self._uninstall("--purge", "--yes", podman="/bin/true"), 1)
        runtime.remove_nested_podman_volume.assert_called_once()
        runtime.nested_podman_workspaces.return_value = []
        self.assertEqual(self._uninstall("--purge", "--yes", podman="/bin/true"), 1)
        self.assertEqual(profile.read_text(), "late")
        profile.rename(self.root / "rescued")
        self.assertEqual(self._uninstall("--purge", "--yes", podman="/bin/true"), 0)

    def test_new_scout_after_listing_stops_directory_removal_without_a_recursive_retry(self):
        """A last-moment save must make rmdir fail even after the last inspection succeeded."""
        self._installed_state()
        profile = self.state / "account/agents/ab-scout/agent.md"
        profile.parent.mkdir(parents=True)
        rmdir = os.rmdir

        def save(name, **kwargs):
            if name == "ab-scout":
                profile.write_text("new")
            return rmdir(name, **kwargs)

        with mock.patch.object(os, "rmdir", save):
            self.assertEqual(self._uninstall("--purge", "--yes"), 1)
        self.assertEqual(profile.read_text(), "new")
        self.assertEqual(self._uninstall("--purge", "--yes"), 1)
        profile.rename(self.root / "rescued")
        self.assertEqual(self._uninstall("--purge", "--yes"), 0)

    @contextlib.contextmanager
    def _plain_minimax_session(self, account):
        code = """
import sys
from pathlib import Path
from agent_box.mcode_bridge import registrations
with registrations(Path(sys.argv[1]), (), launch={}):
    print('ready', flush=True)
    sys.stdin.readline()
"""
        with subprocess.Popen([sys.executable, "-c", code, str(account)], stdin=subprocess.PIPE,
                              stdout=subprocess.PIPE, text=True) as session:
            try:
                self.assertEqual(session.stdout.readline(), "ready\n")
                yield
            finally:
                session.communicate(input="done\n", timeout=10)
        self.assertEqual(session.returncode, 0)

    def test_purge_waits_for_a_plain_minimax_session_in_an_unselected_account(self):
        """A launch without an observer holds only its admission byte lock through exec."""
        self._installed_state()
        account = self.state / "previous"
        account.mkdir()
        with self._plain_minimax_session(account):
            self.assertEqual(self._uninstall("--purge", "--yes"), 1)
            self.assertTrue((account / runtime.mcode_bridge.LOCK).is_file())
        self.assertEqual(self._uninstall("--purge", "--yes"), 0)

    def test_purge_recognizes_an_edited_scout_pair_moved_during_the_session(self):
        """Retiring the observer must not turn a preserved detached edit into disposable state."""
        self._installed_state()
        models = [dict(provider="mcode", model="minimax/MiniMax-M4", effort="low")]
        account = self.state / "custom"
        moved = account / "renamed"
        with runtime.mcode_bridge.registrations(account, (), scout=models):
            (account / "agents/ab-scout").rename(moved)
            (moved / "agent.md").write_text("personal")
        # Resolve the hint first. The edit itself must still stop purge.
        (account / ".agent-box-scout-recovery").rename(self.root / "notes")
        self.assertEqual(self._uninstall("--purge", "--yes"), 1)
        self.assertEqual((moved / "agent.md").read_text(), "personal")
        moved.rename(self.root / "rescued")
        self.assertEqual(self._uninstall("--purge", "--yes"), 0)

    def test_purge_preserves_a_lone_editor_save_after_a_moved_scout_retires(self):
        """The live name can return after its partner is no longer needed for cleanup."""
        self._installed_state()
        models = [dict(provider="mcode", model="minimax/MiniMax-M4", effort="low")]
        account = self.state / "custom"
        moved = self.state / "renamed"
        rename = os.rename

        def save(source, target):
            rename(source, target)
            if Path(source).name == name:
                (moved / name).write_text("late")

        for name in ("agent.md", "agent.md.agent-box"):
            with self.subTest(name=name):
                with (mock.patch.object(os, "rename", save),
                      runtime.mcode_bridge.registrations(account, (), scout=models)):
                    (account / "agents/ab-scout").rename(moved)
                self.assertEqual(list(moved.iterdir()), [moved / name])
                notes = account / ".agent-box-scout-recovery"
                note, = notes.iterdir()
                self.assertEqual(json.loads(note.read_text()), str(moved))
                notes.rename(self.root / (name + "-notes"))
                for _ in range(2):
                    self.assertEqual(self._uninstall("--purge", "--yes"), 1)
                    self.assertEqual((moved / name).read_text(), "late")
                moved.rename(self.root / name)
        self.assertEqual(self._uninstall("--purge", "--yes"), 0)

    def test_named_credential_files_are_not_profiles_or_recovery_directories(self):
        """A rendered credential can have the same basename as a provider's private directory."""
        self._installed_state()
        kube, yc = self.root / "kube", self.root / "yc"
        kube.mkdir()
        (yc / "credentials").mkdir(parents=True)
        self.enterContext(mock.patch.object(kubeconfigs, "KUBECONFIG_DIR", kube))
        self.enterContext(mock.patch.object(cloud, "YC_CONFIG_DIR", yc))
        names = ["agents", "ab-scout.toml", "ab-scout.toml.agent-box", "agent.md", "agent.md.agent-box",
                 ".agent-box-edit-12345678", runtime.mcode_bridge.LOCK]
        for name in names:
            (kube / name).write_text("kind: Config\n")
            (yc / "credentials" / name).write_text("fixture")
        (yc / "config.yaml").write_text("profiles:\n" + "".join(f"  {name}:\n    federation-id: demo\n" for name in names))
        self.assertIn("agents", kubeconfigs.discover().files)
        for args in ((), ("--purge", "--yes")):
            config = Config.from_dict({"credentials": {
                "kubernetes": {"enabled": True, "files": names},
                "cloud": {"enabled": True, "yc": {"profiles": names}},
            }})
            with self.subTest(args=args):
                self.assertEqual(kubeconfigs.sync(config, "ws"), [])
                self.assertEqual(cloud._sync_yc(config, "ws"), [])
                for target in (kubeconfigs.runtime_dir("ws"), cloud.runtime_dir("ws") / "credentials"):
                    self.assertEqual({f.name for f in target.iterdir()}, set(names))
                    (target / runtime.mcode_bridge.LOCK).chmod(0o400)
                self.assertEqual(self._uninstall(*args), 0)
                self.assertFalse(self.kubeconfig_copies.exists())
                self.assertFalse(self.cloud_copies.exists())
                self.assertEqual(self.state.exists(), not args)
                self.assertTrue(all((kube / name).is_file() for name in names))
                self.assertTrue(all((yc / "credentials" / name).is_file() for name in names))

    def test_an_active_account_inside_named_credentials_keeps_its_read_only_lock_until_exit(self):
        """A real plain client can still have a byte lock when its directory also stores copies."""
        self._installed_state()
        account = kubeconfigs.runtime_dir("ws")
        lock = account / runtime.mcode_bridge.LOCK
        with self._plain_minimax_session(account):
            lock.chmod(0o400)
            with self.assertRaisesRegex(AgentBoxError, "active session"):
                kubeconfigs.sync(Config(), "ws")
            self.assertEqual(self._uninstall("--purge", "--yes"), 1)
            self.assertTrue(lock.is_file())
            self.assertTrue((account / "config").exists())
            self.assertFalse(self.cloud_copies.exists())
        self.assertEqual(self._uninstall("--purge", "--yes"), 0)
        self.assertFalse(account.exists())

    def test_new_accounts_are_refused_before_writing_into_disposable_stores(self):
        """Even an empty credential store can disappear on refresh or ordinary uninstall."""
        self._installed_state()
        alias = self.root / "alias"
        alias.symlink_to(self.cloud_copies)
        for directory in (kubeconfigs.runtime_dir("new"), alias / "workspaces/ws/yc/credentials/new"):
            with (self.subTest(directory=directory), mock.patch.dict(os.environ, MINIMAX_DATA_DIR=str(directory)),
                  mock.patch.object(os, "execvp") as launch, self.assertRaisesRegex(SystemExit, "credential store")):
                runtime.mcode_bridge.start('{"browsers": {}, "notifications": false}', ["mcode", "login"])
            launch.assert_not_called()
            self.assertFalse(directory.exists())

    def test_git_snapshots_refuse_accounts_and_reseed_only_after_recovery(self):
        """Writable Git, gh and glab mounts lose all local edits when a new box takes over."""
        self._installed_state()
        keeper = self.root / "keeper"
        keeper.touch()
        home = self.root / "home"
        workspace = runtime.workspace_state_root("ws")
        with (mock.patch.object(runtime, "KEEPER_PATH", keeper), mock.patch.object(runtime, "HOST_HOME", home)):
            for name, client in (("git", "git"), ("gh", "gh"), ("glab", "glab-cli")):
                source = home / ".config" / client
                source.mkdir(parents=True)
                (source / "config").write_text("copy")
                runtime.mcode_bridge.check_account_location(source / "host-account")
                with mock.patch.object(runtime, "inside_box", return_value=True), self.assertRaisesRegex(
                        AgentBoxError, "credential store"):
                    runtime.mcode_bridge.check_account_location(source / "account")
                for base in (workspace, self.state):
                    target = base / name
                    with self.subTest(target=target):
                        account = target / "nested/account"
                        with self.assertRaisesRegex(AgentBoxError, "credential store"):
                            runtime.mcode_bridge.check_account_location(account)
                        login = account / "auth/prod/login"
                        login.parent.mkdir(parents=True)
                        login.write_text("personal")
                        with self.assertRaisesRegex(AgentBoxError, "MiniMax"):
                            runtime.seed_state_dir(target, source)
                        self.assertEqual(login.read_text(), "personal")
                        account.rename(self.root / (base.name + "-" + name))
                        runtime.seed_state_dir(target, source)
                        self.assertEqual((target / "config").read_text(), "copy")
            runtime.mcode_bridge.check_account_location(workspace / "personal")

    def test_flow_yaml_protects_real_top_level_keys_only(self):
        """MiniMax accepts YAML flow mappings beyond JSON and ignores names embedded in values."""
        root = cloud.runtime_dir("ws")
        config = root / "config.yaml"
        for data in ("{minimaxModelSource: token_plan}",
                     "{misc: [one, two], minimaxModelSource: minimax_api_key, minimax_api: {apiKey: fixture}}",
                     "{'minimaxModelSource': token_plan}", "---\n{label: 'x,y', # example\n minimax_api: {apiKey: fixture}}",
                     "{defaultModel: local, custom_provider: {local: {}}}"):
            with self.subTest(data=data):
                root.mkdir(parents=True, exist_ok=True)
                config.write_text(data)
                with self.assertRaisesRegex(AgentBoxError, "MiniMax"):
                    cloud._sync_yc(Config(), "ws")
                self.assertEqual(config.read_text(), data)
        for data in ("{extra: {minimax_api: {apiKey: fixture}}}", "{label: 'a, minimax_api: x'}",
                     "{list: [a, {minimaxModelSource: token_plan}]}", "{name: x # minimax_api: y\n}"):
            with self.subTest(data=data):
                root.mkdir(parents=True, exist_ok=True)
                config.write_text(data)
                self.assertEqual(cloud._sync_yc(Config(), "ws"), [])
                self.assertFalse(config.exists())

    def test_staged_minimax_settings_survive_refresh_and_uninstall_before_first_use(self):
        """Staged settings may be the only account evidence in a rendered credential directory."""
        self._installed_state()
        yc = self.root / "yc"
        yc.mkdir()
        (yc / "config.yaml").write_text("profiles:\n  work:\n    federation-id: demo\n")
        self.enterContext(mock.patch.object(cloud, "YC_CONFIG_DIR", yc))
        enabled = Config()
        enabled.credentials.cloud.enabled = True
        enabled.credentials.cloud.yc = ["work"]
        enabled.credentials.kubernetes.enabled = True
        enabled.credentials.kubernetes.files = ["config.yaml"]
        kube = self.root / "kube"
        kube.mkdir()
        (kube / "config.yaml").write_text("kind: Config\n")
        self.enterContext(mock.patch.object(kubeconfigs, "KUBECONFIG_DIR", kube))
        cases = (
            (cloud.runtime_dir("ws"), "minimaxModelSource: minimax_api_key\nminimax_api: {apiKey: fixture-only}\n"),
            (cloud.runtime_dir("ws") / "credentials/stale", '{"defaultModel":"local","custom_provider":{}}'),
            (kubeconfigs.runtime_dir("ws"), '\ufeff---\n# staged\n"minimaxModelSource": token_plan\n'),
            (cloud.runtime_dir("ws"), "%YAML 1.2\n--- # staged\nminimaxModelSource: token_plan\n...\n"),
            (kubeconfigs.runtime_dir("ws"),
             "--- {minimaxModelSource: minimax_api_key, minimax_api: {apiKey: fixture-only}}\n"),
            (kubeconfigs.runtime_dir("ws"), "--- minimaxModelSource: token_plan\n"),
            (cloud.runtime_dir("ws"), "minimaxModelSource:\ttoken_plan\n"),
            (kubeconfigs.runtime_dir("ws"), "minimaxModelSource:\ttoken_plan\n"),
            (cloud.runtime_dir("ws"), '"minimaxModelSource":token_plan\n'),
            (kubeconfigs.runtime_dir("ws"), "items:\n- a\n-\nminimaxModelSource: token_plan\n"),
            (cloud.runtime_dir("ws"), "--- &profile\nminimaxModelSource: minimax_api_key\n"),
            (kubeconfigs.runtime_dir("ws"), "--- !!map {minimaxModelSource: minimax_api_key}\n"),
            (cloud.runtime_dir("ws"), "&profile # account\n!!map\nminimaxModelSource: token_plan\n"),
            (cloud.runtime_dir("ws"), "--- &profile !<tag:yaml.org,2002:map>\nminimaxModelSource: token_plan\n"),
            (cloud.runtime_dir("ws"), "minimaxModelSource: minimax_api_key\n? minimax_api\n: {apiKey: fixture-only}\n"),
            (cloud.runtime_dir("ws"), "? minimaxModelSource\n: token_plan\n"),
            (cloud.runtime_dir("ws"), "{? minimaxModelSource: token_plan}"),
            (cloud.runtime_dir("ws"), "kind: Profile\n? # staged\n  &source !!str minimaxModelSource\n: token_plan\n"),
            (cloud.runtime_dir("ws"), "defaults: &defaults {kind: Profile}\n"
             "&source !!str minimaxModelSource: token_plan\n"
             "<<: *defaults\nnotes: |\n  example\nitems:\n- {value: x}\n"),
            (cloud.runtime_dir("ws"), r'{? "\e": ignored, ? &source !<tag:yaml.org,2002:str> minimaxModelSource: token_plan}'),
        )
        for index, (directory, data) in enumerate(cases):
            with self.subTest(case=index):
                directory.mkdir(parents=True, exist_ok=True)
                target = directory / "config.yaml"
                target.write_text(data)
                refresh = kubeconfigs.sync if directory == kubeconfigs.runtime_dir("ws") else cloud._sync_yc
                for config in (enabled, Config()):
                    with self.assertRaisesRegex(AgentBoxError, "MiniMax") as result:
                        refresh(config, "ws")
                    self.assertNotIn("fixture-only", str(result.exception))
                    self.assertEqual(target.read_text(), data)
                self.assertEqual(self._uninstall(), 1)
                self.assertEqual(target.read_text(), data)
                target.rename(self.root / f"rescued-{index}")
                self.assertEqual(self._uninstall(), 0)

    def test_block_whitespace_preserves_the_selected_minimax_billing_source(self):
        """Valid spacing must preserve the selected billing source during recovery."""
        for data, expected in (
                (b"minimaxModelSource:\ttoken_plan\n", None),
                (b"minimaxModelSource: 'token_plan'\t# current choice\n", None),
                (b"'minimaxModelSource':token_plan\n", None),
                (b"minimaxModelSource:\tminimax_api_key\nminimax_api:\t\n  apiKey:\tfixture-only\n", "fixture-only")):
            with self.subTest(data=data):
                self.assertEqual(mcode_account.billing_key(data, {}), expected)

    def test_staged_yaml_properties_do_not_widen_billing_parsing(self):
        """Account cleanup can recognize a profile that recovery cannot safely interpret."""
        for data in (
                b"--- &profile\nminimaxModelSource: token_plan\n",
                b"--- !!map {minimaxModelSource: token_plan}\n",
                b"? minimaxModelSource\n: token_plan\n",
                b"{? minimaxModelSource: token_plan}",
                b"minimaxModelSource: &source token_plan\n",
                b"minimaxModelSource: !!str token_plan\n"):
            with self.subTest(data=data), self.assertRaises(mcode_account.UnsupportedBillingFormat):
                mcode_account.billing_key(data, {})

    def test_named_config_copies_and_links_do_not_claim_account_ownership(self):
        """A comment, nested setting or link target cannot turn rendered credentials into a profile."""
        self._installed_state()
        target = self.root / "personal"
        target.write_text("minimaxModelSource: token_plan\n")
        (cloud.runtime_dir("ws") / "config.yaml").symlink_to(target)
        (cloud.runtime_dir("ws") / "credentials/config.yaml").write_bytes(b"\xff")
        (kubeconfigs.runtime_dir("ws") / "config.yaml").write_text(
            "%YAML 1.2\n---\n# minimaxModelSource: token_plan\nkind: Config\n"
            "metadata:\n  minimax_api:\tfixture\nitems:\n- minimaxModelSource: token_plan\n")
        for name, data in (
                ("directive", "%YAML 1.2\nminimaxModelSource: token_plan\n"),
                ("comment", "# ? minimaxModelSource\n"),
                ("plain", "minimaxModelSource:token_plan\n"),
                ("indentation", "metadata:\n\tname: demo\nminimaxModelSource: token_plan\n"),
                ("explicit", "? kind\n: Config\n"),
                ("explicit-nested", "metadata:\n  ? minimax_api\n  : {apiKey: fixture-only}\n"),
                ("explicit-flow-nested", "{metadata: {? minimax_api: fixture-only}}"),
                ("anchored", "--- &profile\nkind: Config\n"),
                ("anchored-nested", "--- &profile\nmetadata:\n  minimaxModelSource: token_plan\n")):
            with self.subTest(name=name):
                invalid = kubeconfigs.runtime_dir(name) / "config.yaml"
                invalid.parent.mkdir()
                invalid.write_text(data)
                self.assertEqual(kubeconfigs.sync(Config(), name), [])
                self.assertFalse(invalid.exists())
                invalid.parent.mkdir()
                invalid.write_text(data)
        self.assertEqual(self._uninstall(), 0)
        self.assertEqual(target.read_text(), "minimaxModelSource: token_plan\n")
        self.assertFalse(self.cloud_copies.exists())
        self.assertFalse(self.kubeconfig_copies.exists())

    def test_an_idle_account_cannot_be_deleted_as_a_set_of_rendered_credentials(self):
        """A plain uninstall and a later credential refresh both own the copies but not a mixed account."""
        self._installed_state()
        for name, account, refresh in (("kube", kubeconfigs.runtime_dir("ws"), kubeconfigs.sync),
                                      ("yc", cloud.runtime_dir("ws") / "credentials", cloud._sync_yc)):
            with self.subTest(name=name):
                account.mkdir(parents=True, exist_ok=True)
                with self._plain_minimax_session(account):
                    for filename in ("agents", "auth/prod/login", "v2/sessions/history"):
                        entry = account / filename
                        entry.parent.mkdir(parents=True, exist_ok=True)
                        entry.write_text("personal")
                self.assertEqual(self._uninstall(), 1)
                self.assertFalse(self.registry_copies.exists())
                with self.assertRaisesRegex(AgentBoxError, "MiniMax"):
                    refresh(Config(), "ws")
                for filename in ("agents", "auth/prod/login", "v2/sessions/history"):
                    self.assertEqual((account / filename).read_text(), "personal")
                account.rename(self.root / name)
        self.assertEqual(self._uninstall(), 0)

    def test_nested_cache_version_is_not_an_account(self):
        """A generic v2 directory in a disposable cache carries no account ownership."""
        cache = kubeconfigs.runtime_dir("ws") / "cache/discovery/group/v2"
        cache.mkdir(parents=True)
        (cache / "resources.json").write_text("{}")
        self.assertEqual(kubeconfigs.sync(Config(), "ws"), [])
        self.assertFalse(cache.exists())

    def test_credential_refresh_protects_nested_accounts_at_the_point_of_removal(self):
        """A stale directory or a replacement file can hide a whole account below the store root."""
        self._installed_state()
        yc = self.root / "yc"
        (yc / "credentials").mkdir(parents=True)
        (yc / "credentials/work").write_text("copy")
        (yc / "config.yaml").write_text("profiles:\n  work:\n    federation-id: demo\n")
        self.enterContext(mock.patch.object(cloud, "YC_CONFIG_DIR", yc))
        enabled = Config()
        enabled.credentials.cloud.enabled = True
        enabled.credentials.cloud.yc = ["work"]
        for index, (root, refresh, selected) in enumerate((
                (cloud.runtime_dir("ws") / "credentials/stale", cloud._sync_yc, enabled),
                (cloud.runtime_dir("ws") / "credentials/work", cloud._sync_yc, enabled),
                (cloud.runtime_dir("ws") / "credentials/deep/work", cloud._sync_yc, Config()),
                (kubeconfigs.runtime_dir("ws") / "cache/work", kubeconfigs.sync, Config()),
                (aws_cloud.runtime_dir("ws") / "cli/cache/work", aws_cloud.sync, Config()),
                (registries.runtime_dir("ws") / "helm/work", registries.sync, Config()))):
            with self.subTest(root=root):
                if root.is_file():
                    root.unlink()
                with self._plain_minimax_session(root):
                    with self.assertRaisesRegex(AgentBoxError, "active session"):
                        refresh(selected, "ws")
                    login = root / "auth/prod/login"
                    login.parent.mkdir(parents=True)
                    login.write_text("personal")
                with self.assertRaisesRegex(AgentBoxError, "MiniMax"):
                    refresh(selected, "ws")
                self.assertEqual(login.read_text(), "personal")
                root.rename(self.root / f"saved-{index}")
                self.assertEqual(refresh(selected, "ws"), [])

    def _aws_forwarding(self):
        host = self.root / "host-aws"
        host.mkdir()
        (host / "config").write_text("[profile work]\nregion = eu-west-1\n")
        (host / "credentials").write_text("[work]\naws_access_key_id = fixture\naws_secret_access_key = fixture\n")
        self.enterContext(mock.patch.object(aws_cloud, "AWS_CONFIG_DIR", host))
        config = Config()
        config.credentials.cloud.enabled = True
        config.credentials.cloud.aws = ["work"]
        return config

    def test_aws_refresh_refuses_staged_accounts_before_replacing_credentials(self):
        """Each retained AWS directory can contain the only file in a staged account."""
        config = self._aws_forwarding()
        kinds = ("sso", "login", "cli")
        for index, location in enumerate((".", *kinds, *(f"{kind}/cache" for kind in kinds))):
            with self.subTest(location=location):
                workspace = f"ws-{index}"
                root = aws_cloud.runtime_dir(workspace)
                target = root / location / "config.yaml"
                target.parent.mkdir(parents=True)
                staged = "minimaxModelSource: minimax_api_key\nminimax_api: {apiKey: fixture-only}\n"
                target.write_text(staged)
                (root / "config").write_text("previous config")
                (root / "credentials").write_text("previous credentials")
                with self.assertRaisesRegex(AgentBoxError, "MiniMax") as result:
                    aws_cloud.sync(config, workspace)
                self.assertIn(str(target.parent), str(result.exception))
                self.assertNotIn("fixture-only", str(result.exception))
                self.assertEqual(target.read_text(), staged)
                self.assertEqual((root / "config").read_text(), "previous config")
                self.assertEqual((root / "credentials").read_text(), "previous credentials")

    def test_aws_refresh_preserves_idle_accounts_without_agent_box_locks(self):
        """An account started directly can leave MiniMax state in the AWS root or a cache."""
        config = self._aws_forwarding()
        for workspace, location in (("root", "."), ("cache", "sso/cache")):
            with self.subTest(location=location):
                account = aws_cloud.runtime_dir(workspace) / location
                history = account / "v2/sessions/history"
                history.parent.mkdir(parents=True)
                history.write_text("personal")
                with self.assertRaisesRegex(AgentBoxError, "MiniMax"):
                    aws_cloud.sync(config, workspace)
                self.assertEqual(history.read_text(), "personal")

    def test_disabling_aws_and_uninstall_preserve_lockless_minimax_accounts(self):
        """The AWS directories checked during refresh need the same protection during removal."""
        self._installed_state()
        kinds = ("sso", "login", "cli")
        for index, location in enumerate((".", *kinds, *(f"{kind}/cache" for kind in kinds))):
            workspace = f"aws-{index}"
            root = aws_cloud.runtime_dir(workspace)
            account = root / location
            history = account / ("v2" if index % 2 else "sessions") / "history"
            for action in ("disable", "uninstall"):
                with self.subTest(location=location, action=action):
                    history.parent.mkdir(parents=True, exist_ok=True)
                    history.write_text("personal")
                    if action == "disable":
                        with self.assertRaisesRegex(AgentBoxError, "MiniMax account"):
                            aws_cloud.sync(Config(), workspace)
                    else:
                        self.assertEqual(self._uninstall(), 1)
                    self.assertEqual(history.read_text(), "personal")
            if history.is_file():
                history.parent.rename(self.root / f"rescued-aws-{index}")
        for action in ("disable", "uninstall"):
            with self.subTest(action=action):
                root = aws_cloud.runtime_dir(action)
                cache = root / "sso/cache"
                cache.mkdir(parents=True)
                (root / "config").write_text("[profile work]\nregion = eu-west-1\n")
                (root / "credentials").write_text("[work]\n")
                (cache / "stale.json").write_text("{}")
                if action == "disable":
                    self.assertEqual(aws_cloud.sync(Config(), action), [])
                else:
                    self.assertEqual(self._uninstall(), 0)
                self.assertFalse(root.exists())

    def test_aws_refresh_refuses_active_cache_then_prunes_disposable_copies(self):
        """A lock alone protects a live session but cannot claim an idle cache as an account."""
        config = self._aws_forwarding()
        root = aws_cloud.runtime_dir("ws")
        for kind in ("sso", "login", "cli"):
            cache = root / kind / "cache"
            cache.mkdir(parents=True)
            (cache / "stale.json").write_text("{}")
            (cache / "config.yaml").write_text("metadata:\n  minimaxModelSource:\ttoken_plan\n")
        cache = root / "cli/cache"
        with self._plain_minimax_session(cache):
            with self.assertRaisesRegex(AgentBoxError, "active session"):
                aws_cloud.sync(config, "ws")
            self.assertTrue((cache / runtime.mcode_bridge.LOCK).is_file())
            self.assertTrue((cache / "stale.json").is_file())
        self.assertEqual(aws_cloud.sync(config, "ws"), [])
        self.assertIn("[profile work]", (root / "config").read_text())
        self.assertIn("[work]", (root / "credentials").read_text())
        for kind in ("sso", "login", "cli"):
            self.assertEqual(list((root / kind / "cache").iterdir()), [])

    def test_named_credential_lock_lookalikes_do_not_redirect_cleanup(self):
        """The writable YC store can contain a replacement link or directory instead of a file."""
        self._installed_state()
        external = self.root / "original"
        external.write_text("kept")
        for name in ("link", "directory"):
            location = cloud.runtime_dir(name) / "credentials" / runtime.mcode_bridge.LOCK
            location.parent.mkdir(parents=True)
            if name == "link":
                location.symlink_to(external)
            else:
                location.mkdir()
                (location / "copy").write_text("rendered")
        self.assertEqual(self._uninstall(), 0)
        self.assertFalse(self.cloud_copies.exists())
        self.assertEqual(external.read_text(), "kept")

    def test_foreign_agents_file_in_a_real_account_still_defers_purge(self):
        """The same spelling at the root of a custom MiniMax account is user-owned."""
        self._installed_state()
        account = self.state / "previous"
        account.mkdir()
        (account / runtime.mcode_bridge.LOCK).touch()
        target = account / "agents"
        target.write_text("personal")
        self.assertEqual(self._uninstall("--purge", "--yes"), 1)
        self.assertEqual(target.read_text(), "personal")
        target.rename(self.root / "rescued")
        self.assertEqual(self._uninstall("--purge", "--yes"), 0)

    def test_preserved_account_does_not_leave_other_workspaces_credentials_in_the_same_store(self):
        """Failure in the first workspace must not leave rendered copies in later workspaces."""
        self._installed_state()
        workspaces = self.cloud_copies / "workspaces"
        (workspaces / "another").mkdir()
        first, second = workspaces.iterdir()
        account = first / "custom"
        profile = account / "agents/ab-scout/agent.md"
        profile.parent.mkdir(parents=True)
        (account / runtime.mcode_bridge.LOCK).touch()
        profile.write_text("edited")
        for location in (first, second):
            (location / "copy").write_text("rendered")
        self.assertEqual(self._uninstall("--purge", "--yes"), 1)
        self.assertEqual(profile.read_text(), "edited")
        self.assertTrue((account / runtime.mcode_bridge.LOCK).is_file())
        self.assertFalse((first / "copy").exists())
        self.assertFalse(second.exists())
        self.assertTrue(self.config_root.exists())
        profile.rename(self.root / "rescued")
        self.assertEqual(self._uninstall("--purge", "--yes"), 0)

    def test_credential_cleanup_protects_nested_roles_and_never_walks_foreign_links(self):
        """A custom account collision must not block cleanup of independent credential trees."""
        self._installed_state()
        profile = self.credentials / "account/agents/ab-scout/agent.md"
        profile.parent.mkdir(parents=True)
        profile.write_text("kept")
        other = self.root / "personal"
        other.mkdir()
        (other / "keep").write_text("outside")
        (self.registry_copies / "link").symlink_to(other)
        self.assertEqual(self._uninstall(), 1)
        self.assertEqual(profile.read_text(), "kept")
        self.assertFalse(self.registry_copies.exists())
        self.assertFalse(self.cloud_copies.exists())
        self.assertEqual((other / "keep").read_text(), "outside")
        profile.rename(self.root / "rescued")
        self.assertEqual(self._uninstall(), 0)
        self.assertFalse(self.credentials.exists())

    def test_purge_protects_a_new_scout_or_marker_after_the_original_was_claimed(self):
        """An editor can recreate a live name after the last ownership check, including during confirmation."""
        self._installed_state()
        bridge = runtime.mcode_bridge
        self.enterContext(mock.patch.object(runtime, "managed_container_names", return_value=[]))
        account = bridge.paths.mcode_state_root(self.state, "1" * 16) / "work"
        account.mkdir(parents=True)
        (account / bridge.LOCK).touch()
        models = [dict(provider="mcode", model="minimax/MiniMax-M4", effort="low")]
        folder = account / "agents/ab-scout"
        rename = os.rename

        def save(source, destination):
            rename(source, destination)
            if Path(source).name == target.name:
                target.write_text("editor save")

        def confirm(_):
            target.write_text("editor save")
            return "yes"

        for timing in ("retirement", "confirmation"):
            for name in ("agent.md", "agent.md.agent-box"):
                target = folder / name
                runtime.apply_config(None, mcode_session=(account, (), (), True, None, False, models))
                with self.subTest(timing=timing, name=name):
                    if timing == "retirement":
                        with mock.patch.object(os, "rename", save):
                            self.assertEqual(self._uninstall("--purge", "--yes", podman="/bin/true"), 1)
                    else:
                        with mock.patch("builtins.input", side_effect=confirm):
                            self.assertEqual(self._uninstall("--purge", podman="/bin/true"), 1)
                    self.assertEqual(self._uninstall("--purge", "--yes", podman="/bin/true"), 1)
                    self.assertEqual(target.read_text(), "editor save")
                    target.rename(self.root / f"{timing}-{name}")
        self.assertEqual(self._uninstall("--purge", "--yes", podman="/bin/true"), 0)
        self.assertFalse(self.state.exists())

    def test_purge_refuses_to_destroy_edited_workspace_scout_or_its_recovery_files(self):
        """An informational preservation becomes a blocker when purge would erase that directory."""
        self.enterContext(mock.patch.object(runtime, "managed_container_names", return_value=[]))
        self._installed_state()
        bridge = runtime.mcode_bridge
        account = bridge.paths.mcode_state_root(self.state, "1" * 16) / "work"
        account.mkdir(parents=True)
        (account / bridge.LOCK).touch()
        models = [dict(provider="mcode", model="minimax/MiniMax-M4", effort="low")]
        runtime.apply_config(None, mcode_session=(account, (), (), True, None, False, models))
        profile = account / "agents/ab-scout/agent.md"
        profile.write_text("edited")
        self.assertEqual(self._uninstall(podman="/bin/true"), 0)
        self.assertEqual(self._uninstall("--purge", "--yes", podman="/bin/true"), 1)
        self.assertEqual(profile.read_text(), "edited")
        saved = profile.parent / ".agent-box-edit-12345678" / profile.name
        saved.parent.mkdir()
        profile.rename(saved)
        self.assertEqual(self._uninstall("--purge", "--yes", podman="/bin/true"), 1)
        self.assertEqual(saved.read_text(), "edited")
        saved.rename(self.root / "rescued")
        saved.parent.rmdir()
        self.assertEqual(self._uninstall("--purge", "--yes", podman="/bin/true"), 0)
        self.assertFalse(self.state.exists())

    def test_linked_scout_cleanup_is_independent_of_shared_file_markers(self):
        """An idle scout-only launch leaves no pending hooks, and an edited role belongs to the user."""
        bridge = runtime.mcode_bridge
        account = self.root / "account"
        account.mkdir()
        (account / bridge.LOCK).touch()
        (self.root / ".minimax-work").symlink_to(account)
        models = [dict(provider="mcode", model="minimax/MiniMax-M4", effort="low")]
        scout = account / "agents/ab-scout/agent.md"
        session = (account, (), (), True, None, False, models)
        with (mock.patch.dict(os.environ, MINIMAX_DATA_DIR=str(self.root / "other")),
              mock.patch.object(bridge.paths, "MCODE_PROFILES_HOME", self.root)):
            runtime.apply_config(None, mcode_session=session)
            self.assertTrue(scout.is_file())
            self.assertFalse(list(account.glob(".agent-box-*.pending")))
            self.assertEqual(bridge.cleanup_profiles(self.state), [])
            self.assertFalse(scout.exists())
            runtime.apply_config(None, mcode_session=session)
            scout.write_text("edited")
            self.assertIn("Preserved", " ".join(bridge.cleanup_profiles(self.state)))
            self.assertEqual(scout.read_text(), "edited")

    @staticmethod
    def _idle_mcode_hooks(profile):
        bridge = runtime.mcode_bridge
        profile.mkdir(parents=True)
        (profile / bridge.LOCK).touch()
        hooks = profile / "hooks.json"
        hooks.write_text(json.dumps({"hooks": {"Stop": [bridge.hook_entry()]}}))
        return hooks

    def test_unreachable_profile_does_not_interrupt_cleanup_of_the_next_account(self):
        """Uninstall must report incomplete cleanup and still retire other idle registrations."""
        bridge = runtime.mcode_bridge
        offline = self.root / ".minimax-offline"
        hooks = self._idle_mcode_hooks(self.root / "other")
        offline.symlink_to(hooks.parent)
        work = self._idle_mcode_hooks(self.root / ".minimax-work")
        unchanged = hooks.read_bytes()
        original = os.stat

        def lookup(path, *args, **kwargs):
            if path == offline and kwargs.get("follow_symlinks", True):
                raise PermissionError("unavailable account")
            return original(path, *args, **kwargs)

        with (mock.patch.dict(os.environ, MINIMAX_DATA_DIR=str(self.root / "selected")),
              mock.patch.object(bridge.paths, "MCODE_PROFILES_HOME", self.root),
              mock.patch.object(bridge.paths, "mcode_profile_names", return_value=["offline", "work"]),
              mock.patch.object(os, "stat", lookup)):
            report = bridge.cleanup_profiles(self.state)
        self.assertTrue(any(str(offline) in note for note in report))
        self.assertEqual(hooks.read_bytes(), unchanged)
        self.assertNotIn("--mcode-event", work.read_text())

    def test_unreadable_workspace_does_not_skip_other_idle_profiles(self):
        """A missing workspace listing must limit cleanup only in that workspace."""
        bridge = runtime.mcode_bridge
        root = bridge.paths.mcode_state_root(self.state, "")
        offline, work = (root / (digit * 16) for digit in "12")
        blocked, accessible = (self._idle_mcode_hooks(path / "default") for path in (offline, work))
        original = Path.iterdir

        def entries(directory):
            if directory == root:
                return iter((offline, work))
            if directory == offline:
                raise PermissionError("offline workspace")
            return original(directory)

        with (mock.patch.dict(os.environ, MINIMAX_DATA_DIR=str(self.root / "selected")),
              mock.patch.object(bridge.paths, "MCODE_PROFILES_HOME", self.root),
              mock.patch.object(Path, "iterdir", entries)):
            report = bridge.cleanup_profiles(self.state)
        self.assertIn("--mcode-event", blocked.read_text())
        self.assertNotIn("--mcode-event", accessible.read_text())
        self.assertTrue(any(str(offline) in note for note in report))

    def test_management_only_minimax_launch_does_not_claim_user_registries(self):
        """A login never published a command, so unrelated unreadable files cannot block purge."""
        self._installed_state()
        bridge = runtime.mcode_bridge
        host = self.root / "minimax"
        host.mkdir()
        hooks = host / "hooks.json"
        hooks.write_text("{")
        mcp = host / "mcp.json"
        mcp.symlink_to(hooks)
        cmd = bridge.command(["/bin/true", "login"], {})
        with mock.patch.dict(os.environ, MINIMAX_DATA_DIR=str(host)):
            subprocess.run(cmd, check=True, timeout=10)
            self.assertTrue((host / bridge.LOCK).exists())
            self.assertEqual(self._uninstall("--purge", "--yes"), 0)
        self.assertTrue(mcp.is_symlink())
        self.assertEqual(hooks.read_text(), "{")

    def test_purge_is_retryable_after_minimax_profile_cleanup_failed(self):
        """Preserve state and the profile on an editor conflict or temporarily unreadable settings."""
        self._installed_state()
        bridge = runtime.mcode_bridge
        host = self.root / "minimax"
        host.mkdir()
        (host / bridge.LOCK).touch()
        path = host / "hooks.json"
        runtime.apply_config(None, mcode_session=(host, {}, ["Stop"]))
        path.write_text("{")
        with mock.patch.dict("os.environ", {"MINIMAX_DATA_DIR": str(host)}):
            self.assertEqual(self._uninstall("--purge", "--yes"), 1)
            self.assertTrue((self.config_root / "config.json").exists())
            self.assertEqual(path.read_text(), "{")
            path.write_text(json.dumps({"hooks": {"Stop": [bridge.hook_entry()]}}))
            self.assertEqual(self._uninstall("--purge", "--yes"), 0)
            self.assertEqual(json.loads(path.read_text())["hooks"], {})
            self.assertFalse(bridge.pending_registration(path).is_symlink())
            self.assertFalse(self.config_root.exists())

    def test_uninstall_rejects_remote_connections_before_resource_or_profile_cleanup(self):
        """A local post-removal check cannot undo deletion on a different Podman engine."""
        self._installed_state()
        with (mock.patch.object(runtime, "managed_container_names", return_value=[]) as boxes,
              mock.patch.object(runtime.herdr, "retire_records") as retire):
            for variable in ("CONTAINER_HOST", "CONTAINER_CONNECTION"):
                with (self.subTest(variable=variable), mock.patch.dict(os.environ, {variable: "other"}),
                      self.assertRaisesRegex(AgentBoxError, "local rootless")):
                    self._uninstall("--purge", "--yes", podman="/bin/true")
            with (mock.patch.object(runtime.host_podman, "_run", return_value=subprocess.CompletedProcess(
                    [], 0, '{"host":{"serviceIsRemote":true,"security":{"rootless":true}}}', "")),
                  self.assertRaisesRegex(AgentBoxError, "local rootless")):
                self._uninstall("--purge", "--yes", podman="/bin/true")
            boxes.assert_not_called()
            retire.assert_not_called()
            runtime.k3s.all_workspaces.assert_not_called()
            runtime.nested_podman_workspaces.assert_not_called()
            self.assertTrue(self.credentials.exists())

    def test_broken_codex_config_is_reported_after_everything_else_is_cleaned(self):
        """One unreadable user file must not leave every other integration installed."""
        import contextlib
        import io
        self._installed_state()
        path = runtime.CODEX_HOME / "config.toml"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("model = [\n")
        with contextlib.redirect_stdout(io.StringIO()) as output:
            self.assertEqual(self._uninstall(), 1)
        self.assertIn("Cannot parse Codex config", output.getvalue())
        self.assertEqual(path.read_text(), "model = [\n")
        self.assertFalse((self.shared / "ab-tracker").exists())
        self.assertFalse(self.notify_credentials.exists())

    def test_uninstall_stops_writing_shared_files_after_a_concurrent_save(self):
        """Uninstall must preserve the editor's bytes and leave the other shared files untouched."""
        from contextlib import redirect_stdout
        from agent_box import atomicio
        settings = self._installed_state()
        with mock.patch.dict(os.environ, {"HERDR_APP_HOME": str(self.root / "app")}):
            runtime.apply_desktop_settings(Config(), first_use=True)
            files = (runtime.herdr.paths.herdr_programs(), runtime.CODEX_HOME / "hooks.json")
            original = [(path.stat().st_ino, path.read_bytes()) for path in files]
            exchange = atomicio._exchange_files
            edited = False

            def save_before_exchange(staged, destination):
                nonlocal edited
                if destination == settings and not edited:
                    settings.write_text('{"edited":true}\n')
                    edited = True
                exchange(staged, destination)

            with (mock.patch.object(runtime, "retire_abandoned_host_environments", return_value=["handoff failed"]),
                  mock.patch("agent_box.delegation_grant.reconcile", side_effect=AgentBoxError("grant failed")),
                  mock.patch.object(atomicio, "_exchange_files", side_effect=save_before_exchange),
                  redirect_stdout(io.StringIO()) as output):
                self.assertEqual(self._uninstall(), 1)
            self.assertIn("changed during apply", output.getvalue())
            self.assertIn("handoff failed", output.getvalue())
            self.assertIn("grant failed", output.getvalue())
            self.assertEqual([(path.stat().st_ino, path.read_bytes()) for path in files], original)
        self.assertEqual(settings.read_text(), '{"edited":true}\n')

    def test_a_late_minimax_save_reports_an_earlier_account_failure(self):
        """An interrupted account scan must name the profiles already found to need repair."""
        from agent_box import mcode_bridge as bridge

        self._installed_state()
        second = self.root / "second"
        second.mkdir()
        with (mock.patch.object(bridge, "selected_directory", return_value=self.root / "first"),
              mock.patch.object(bridge.mcode, "native_profile_paths", return_value=[second]),
              mock.patch.object(bridge, "cleanup_profile",
                                side_effect=[["first profile preserved"], bridge.SharedFileConflict("second save")]),
              contextlib.redirect_stdout(io.StringIO()) as output):
            self.assertEqual(self._uninstall(), 1)
        self.assertIn("first profile preserved", output.getvalue())
        self.assertIn("second save", output.getvalue())

    def test_package_refresh_and_first_desktop_registration_wait_for_uninstall(self):
        """While purge awaits the operator, neither startup path can reinstall shared files."""
        from concurrent.futures import ThreadPoolExecutor, TimeoutError
        from threading import Event
        from agent_box import config
        self._installed_state()
        prompt_open = Event()
        continue_purge = Event()
        current = Config()
        current.host.herdr_desktop = False
        def confirm(_message):
            prompt_open.set()
            self.assertTrue(continue_purge.wait(5))
            return "yes"
        with (mock.patch("builtins.input", side_effect=confirm),
              mock.patch.object(config, "CONFIG_FILE", self.config_root / "config.json"),
              mock.patch.object(upgrades, "PACKAGE_APPLY_LOCK", self.config_root / "package-apply.lock"),
              mock.patch.object(runtime.herdr, "terminal", return_value=True),
              mock.patch.object(runtime.herdr, "terminal_created", return_value=1),
              mock.patch.object(runtime, "interactive_terminal", return_value=True),
              mock.patch.object(runtime, "load_config", return_value=current),
              ThreadPoolExecutor(3) as pool):
            uninstall = pool.submit(self._uninstall, "--purge")
            try:
                self.assertTrue(prompt_open.wait(30))
                startup = pool.submit(runtime.desktop_launch, Config(), "claude", [])
                refresh = pool.submit(upgrades.reconcile)
                for command in (startup, refresh):
                    with self.assertRaises(TimeoutError):
                        command.result(timeout=0.2)
            finally:
                continue_purge.set()
            self.assertEqual(uninstall.result(30), 0)
            self.assertFalse(startup.result(30))
            self.assertEqual(refresh.result(30), [])

    def test_uninstall_revokes_parked_recovery_before_removing_any_container(self):
        """An attached launcher must see revocation before a missing box can trigger recovery."""
        key = "e" * 32
        directory = runtime.herdr.private_root()
        directory.mkdir(parents=True)
        record = directory / key
        scope = {"workspace": "a" * 16, "host": True, "agent": "codex"}
        record.write_text(json.dumps(scope))
        entry = runtime.herdr.recovery_scope(scope, key)
        entry.parent.mkdir(parents=True)
        entry.touch()
        identity = runtime.herdr.identity_path("codex", key)
        identity.touch()
        def removed(name):
            self.assertFalse(record.exists())
            self.assertFalse(identity.exists())
        with (mock.patch.object(runtime, "managed_container_names", return_value=["box"]),
              mock.patch.object(runtime, "inspect_workspace_container", return_value=None),
              mock.patch.object(runtime, "remove_workspace_container_then_confirm_absent", side_effect=removed) as stop,
              mock.patch.object(runtime.k3s, "all_workspaces", return_value=[]),
              mock.patch.object(runtime, "nested_podman_workspaces", return_value=[])):
            self._uninstall(podman="/bin/true")
        stop.assert_called_once_with("box")

    def test_uninstall_retires_workspace_handoffs_only_after_confirmed_removal(self):
        """A removed keeper cannot consume pending credentials, even on a retry with no box left."""
        workspace = "d" * 16
        directory = runtime.workspace_launch_root(self.state, workspace)
        account = runtime.mcode_state_root(self.state, workspace) / "work"
        other = runtime.workspace_launch_root(self.root / "other", workspace)
        for path in (directory, account, other):
            path.mkdir(parents=True)
        pane = directory / "mcode-abcdef012345.123.1.env.json"
        direct = directory / "mcode-123.123.1.env.json"
        proxy = directory / ("a" * 32 + ".env.json")
        protected = [account / "config.yaml", other / pane.name, directory / "user.env.json"]
        for path in [pane, direct, proxy, *protected]:
            path.write_text("isolated fixture")
        with (mock.patch.object(runtime, "managed_container_names", return_value=["box"]) as boxes,
              mock.patch.object(runtime, "inspect_workspace_container", return_value=None),
              mock.patch.object(runtime, "remove_workspace_container_then_confirm_absent",
                                side_effect=AgentBoxError("still running")) as remove):
            with self.assertRaisesRegex(AgentBoxError, "still running"):
                self._uninstall(podman="/bin/true")
            self.assertTrue(all(p.exists() for p in (pane, direct, proxy)))
            remove.side_effect = None
            boxes.return_value = []
            with self.assertRaisesRegex(AgentBoxError, "cannot confirm workspace shutdown"):
                self._uninstall()
            self.assertTrue(all(p.exists() for p in (pane, direct, proxy)))
            boxes.side_effect = [[], ["still-live"]]
            with self.assertRaisesRegex(AgentBoxError, "cannot confirm workspace shutdown"):
                self._uninstall(podman="/bin/true")
            self.assertTrue(all(p.exists() for p in (pane, direct, proxy)))
            boxes.side_effect = None
            self.assertEqual(self._uninstall(podman="/bin/true"), 0)
            self.assertFalse(any(p.exists() for p in (pane, direct, proxy)))
            self.assertTrue(all(p.exists() for p in protected))
            pane.touch()
            boxes.side_effect = [["box"], []]
            self.assertEqual(self._uninstall(podman="/bin/true"), 0)
            self.assertFalse(pane.exists())
            self.assertTrue(all(p.exists() for p in protected))

    def test_consumed_handoff_does_not_authorize_purging_a_mounted_account(self):
        """The pane retains its account mount after consuming the launch file."""
        workspace = "d" * 16
        profile = runtime.mcode_state_root(self.state, workspace) / "work/config.yaml"
        profile.parent.mkdir(parents=True)
        profile.write_text("isolated fixture")
        self._installed_state()
        with mock.patch.object(runtime.herdr, "retire_records") as retire:
            with self.assertRaisesRegex(AgentBoxError, "cannot confirm workspace shutdown"):
                self._uninstall("--purge", "--yes")
            runtime.workspace_launch_root(self.state, workspace).mkdir(parents=True)
            with mock.patch.object(runtime.subprocess, "run", return_value=subprocess.CompletedProcess(
                    [], 1, "", "engine unavailable")), self.assertRaisesRegex(AgentBoxError, "engine unavailable"):
                self._uninstall("--purge", "--yes", podman="/bin/true")
            retire.assert_not_called()
        self.assertTrue(profile.exists())
        self.assertTrue(self.credentials.exists())
        with mock.patch.object(runtime, "managed_container_names", side_effect=[[], ["keeper"]]):
            with self.assertRaisesRegex(AgentBoxError, "cannot confirm workspace shutdown"):
                self._uninstall("--purge", "--yes", podman="/bin/true")
        self.assertTrue(profile.exists())
        with mock.patch.object(runtime, "managed_container_names", return_value=[]):
            self.assertEqual(self._uninstall("--purge", "--yes", podman="/bin/true"), 0)
        self.assertFalse(profile.exists())

    def test_uninstall_does_not_follow_a_redirected_workspace_launch_directory(self):
        """A redirected directory cannot make account files eligible for handoff cleanup."""
        workspace = "b" * 16
        directory = runtime.workspace_launch_root(self.state, workspace)
        directory.parent.mkdir(parents=True)
        account = runtime.mcode_state_root(self.state, workspace)
        account.mkdir(parents=True)
        unowned = account / "mcode-123.123.1.env.json"
        unowned.touch()
        directory.symlink_to(account, target_is_directory=True)
        with self.assertRaisesRegex(AgentBoxError, "verify workspace launch directory"):
            self._uninstall()
        self.assertTrue(unowned.exists())

    def test_uninstall_removes_handoffs_from_a_dead_launcher_without_a_pane(self):
        """Keep data still needed by a live launcher or by a pane about to consume it."""
        from agent_box import paths
        workspace = "a" * 16
        pending = paths.private_host_launch_root() / workspace
        pending.mkdir(parents=True)
        dead, attached, launching = "codex-" + "a" * 32, "mcode-" + "b" * 12, "claude-" + "c" * 32
        paths_by_name = {name: pending / f"{name}.{pid}.1.env.json"
                         for name, pid in ((dead, 101), (attached, 102), (launching, 103))}
        for path in paths_by_name.values():
            path.write_text('{"TOKEN":"isolated fixture"}')
        server = self.state / "runtime/host-sessions"
        with (mock.patch.object(runtime, "HOST_SESSIONS_ROOT", server),
              mock.patch.object(runtime, "tmux_sessions", return_value=[attached]) as sessions,
              mock.patch.object(runtime.browser, "process_identity", side_effect=lambda pid: "1" if pid == 103 else None)):
            self.assertEqual(self._uninstall(), 0)
        sessions.assert_called_once_with(None, host_root=server / workspace, strict=True)
        self.assertFalse(paths_by_name[dead].exists())
        self.assertTrue(paths_by_name[attached].is_file())
        self.assertTrue(paths_by_name[launching].is_file())

    def test_uninstall_refuses_foreign_parked_recovery_even_without_a_container(self):
        """A different profile's kept panes must not stay armed after package cleanup appears successful."""
        from agent_box import paths
        settings = self._installed_state()
        self.enterContext(mock.patch.object(paths, "HOST_PRIVATE_STATE_ROOT", self.root / "private"))
        with mock.patch.object(paths, "STATE_ROOT", self.root / "foreign"):
            scope = runtime.herdr.recovery_scope({"agent": "codex", "host": False, "workspace": "a" * 16}, "b" * 32)
            scope.parent.mkdir(parents=True)
            scope.touch()
        with self.assertRaisesRegex(AgentBoxError, "another agent-box state profile"):
            self._uninstall()
        self.assertTrue(scope.is_file())
        self.assertTrue(self.notify_credentials.is_file())
        self.assertIn("statusLine", json.loads(settings.read_text()))

    def test_purge_cannot_erase_private_accounts_below_a_relocated_root(self):
        """Neither a state nor a config override authorizes deleting a different profile."""
        from agent_box import paths
        self._installed_state()
        for name in ("CONFIG_ROOT", "STATE_ROOT"):
            root = getattr(runtime, name)
            with (self.subTest(root=name),
                  mock.patch.object(paths, "HOST_PRIVATE_STATE_ROOT", root / "agent-box-private"),
                  mock.patch.object(runtime.herdr, "retire_records") as retire):
                other = paths.mcode_state_root(self.root / "other", "f" * 16) / "work/config.yaml"
                other.parent.mkdir(parents=True)
                other.touch()
                with self.assertRaisesRegex(AgentBoxError, "private state"):
                    self._uninstall("--purge", "--yes")
                retire.assert_not_called()
                self.assertTrue(other.is_file())
                self.assertTrue(self.credentials.exists())

    def test_purge_preserves_freehand_even_when_the_state_root_covers_it(self):
        """The native home may predate agent-box or contain an unstarted sign-in."""
        home = self.root / "home/.freehand"
        home.mkdir()
        auth = home / "auth.json"
        auth.write_text("saved sign-in")
        with mock.patch.object(paths, "FREEHAND_HOME", home):
            with mock.patch.object(runtime, "STATE_ROOT", home.parent), self.assertRaisesRegex(AgentBoxError, "Freehand"):
                self._uninstall("--purge", "--yes")
            self.assertEqual(self._uninstall("--purge", "--yes"), 0)
        self.assertEqual(auth.read_text(), "saved sign-in")

    def test_conflicting_standalone_funes_homes_survive_opt_out_and_later_purge_from_another_shell(self):
        """The active path alone loses the standalone location as soon as a fallback is selected."""
        self._installed_state()
        fallback = paths.funes_root() / "local"
        for directory in (self.state, self.config_root, paths.host_private_state(), paths.launch_state()):
            home = directory / "personal"
            home.mkdir(parents=True)
            plugin = home / "plugin.json"
            plugin.write_text("personal")
            with (self.subTest(directory=directory), mock.patch.object(paths, "FUNES_HOME", home),
                  mock.patch.object(runtime.shutil, "which", return_value="/usr/bin/jq"),
                  mock.patch.object(runtime.funes, "_install")):
                report = runtime.funes.reconcile(True)
                self.assertIn("separate local memory", " ".join(report))
                self.assertTrue((fallback / "memory").is_dir())
                self.assertFalse((home / "memory").exists())
            runtime.funes.reconcile(False)
            with self.assertRaisesRegex(AgentBoxError, "standalone Funes home"):
                self._uninstall("--purge", "--yes")
            self.assertEqual(plugin.read_text(), "personal")
            self.assertTrue(self.credentials.exists())
            home.rename(self.root / ("saved-" + directory.parent.name + "-" + directory.name))
        (fallback / "memory/chunks.lance").mkdir()
        self.assertEqual(self._uninstall("--purge", "--yes"), 0)
        self.assertFalse(fallback.exists())

    def test_uninstall_checks_active_funes_home_before_removing_rendered_credentials(self):
        self._installed_state()
        home = self.credentials / "personal"
        home.mkdir()
        plugin = home / "plugin.json"
        plugin.write_text("personal")
        marker = paths.funes_root() / "read/active"
        marker.parent.mkdir(parents=True)
        marker.write_text(str(home))
        with self.assertRaisesRegex(AgentBoxError, "standalone Funes home"):
            self._uninstall()
        self.assertTrue(marker.is_file())
        runtime.funes.reconcile(False)
        self.assertFalse(marker.exists())
        with self.assertRaisesRegex(AgentBoxError, "standalone Funes home"):
            self._uninstall("--purge", "--yes")
        self.assertEqual(plugin.read_text(), "personal")

    def test_purge_recognizes_a_standalone_funes_index_predating_this_state_profile(self):
        self._installed_state()
        data = self.state / "personal/memory/chunks.lance/saved"
        data.parent.mkdir(parents=True)
        data.write_text("prior turns")
        with contextlib.redirect_stdout(io.StringIO()) as report:
            self.assertEqual(self._uninstall("--purge", "--yes"), 1)
        self.assertIn("standalone Funes index", report.getvalue())
        self.assertEqual(data.read_text(), "prior turns")
        neighbor = self.root / "state-backup"
        data.parents[2].rename(neighbor)
        with mock.patch.object(paths, "FUNES_HOME", neighbor):
            self.assertEqual(self._uninstall("--purge", "--yes"), 0)
        self.assertEqual((neighbor / "memory/chunks.lance/saved").read_text(), "prior turns")

    def test_purge_waits_for_an_in_flight_funes_refresh_even_after_the_marker_is_gone(self):
        self._installed_state()
        root = paths.funes_root()
        active = root / "read/active"
        active.parent.mkdir(parents=True)
        active.write_text(str(root / "local"))
        with (root / "refresh.lock").open("w") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            for _ in range(2):
                with contextlib.redirect_stdout(io.StringIO()) as report:
                    self.assertEqual(self._uninstall("--purge", "--yes"), 1)
                self.assertIn("still running", report.getvalue())
                self.assertFalse(active.exists())
                self.assertTrue((root / "refresh.lock").is_file())
                self.assertTrue(self.config_root.exists())
        self.assertEqual(self._uninstall("--purge", "--yes"), 0)
        self.assertFalse(root.exists())

    def test_purge_cannot_remove_the_directory_that_coordinates_other_profiles(self):
        """Replacing a locked inode could admit new launches while purge is still running."""
        from agent_box import paths
        settings = self._installed_state()
        with mock.patch.object(paths, "HOST_LOCK_ROOT", self.state / "shared-locks"), \
             self.assertRaisesRegex(AgentBoxError, "host coordination locks"):
            self._uninstall("--purge", "--yes")
        self.assertTrue(settings.is_file())
        self.assertTrue(self.state.is_dir())

    def test_host_admission_waits_until_uninstall_and_purge_finish(self):
        """A host cannot join after preflight and lose its cluster or record to uninstall."""
        from agent_box import paths
        self.enterContext(mock.patch.object(paths, "HOST_LOCK_ROOT", self.root / "locks"))
        self._installed_state()
        project = self.root / "project"
        project.mkdir()
        waiting = self.root / "waiting"
        admitted = self.root / "admitted"
        code = """
import fcntl, sys
from pathlib import Path
from unittest import mock
from agent_box import host_k3s, paths, runtime
from agent_box.config import Config
from agent_box.launch_options import LaunchOptions
from agent_box.paths import host_admission_lock
from agent_box.workspace import Workspace
runtime.STATE_ROOT = Path(sys.argv[1])
paths.HOST_LOCK_ROOT = Path(sys.argv[5])
lock = host_admission_lock()
with lock.open('r') as fd:
    try:
        fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
    except BlockingIOError:
        Path(sys.argv[3]).write_text(str(lock.stat().st_ino))
    else:
        raise SystemExit('uninstall did not exclude new host owners')
project = Path(sys.argv[2])
with mock.patch.object(host_k3s, 'box_policy', return_value=None):
    root, token = host_k3s.reserve(Config(), LaunchOptions(), Workspace(project, project))
Path(sys.argv[4]).write_text(str(root))
"""
        child = None
        uninstall_tree = runtime._uninstall_tree

        def launch_after_preflight():
            nonlocal child
            child = subprocess.Popen([sys.executable, "-c", code, str(self.root / "other-state"), str(project),
                                      str(waiting), str(admitted), str(paths.HOST_LOCK_ROOT)],
                                     stderr=subprocess.PIPE, text=True)
            deadline = time.monotonic() + 30
            while not waiting.exists() and child.poll() is None and time.monotonic() < deadline:
                time.sleep(.01)
            self.assertTrue(waiting.exists())

        def guarded_remove(*args, **kwargs):
            self.assertFalse(admitted.exists())

        def guarded_purge(path, **kwargs):
            if path == self.state:
                self.assertFalse(admitted.exists())
            result = uninstall_tree(path, **kwargs)
            if path == self.state:
                from agent_box.paths import host_admission_lock
                self.assertEqual(str(host_admission_lock().stat().st_ino), waiting.read_text())
            return result

        try:
            with mock.patch.object(upgrades, "forget", side_effect=launch_after_preflight), \
                 mock.patch.object(runtime, "managed_container_names", return_value=[]), \
                 mock.patch.object(runtime.k3s, "all_workspaces", return_value=["test-workspace"]), \
                 mock.patch.object(runtime.k3s, "remove", side_effect=guarded_remove) as remove, \
                 mock.patch.object(runtime, "_uninstall_tree", side_effect=guarded_purge):
                self.assertEqual(self._uninstall("--purge", "--yes", podman="/usr/bin/podman"), 0)
            _, stderr = child.communicate(timeout=10)
            self.assertEqual(child.returncode, 0, stderr)
            self.assertTrue((Path(admitted.read_text()) / host_k3s.FILE).is_file())
            self.assertEqual(remove.call_count, 2)
        finally:
            if child is not None and child.poll() is None:
                child.kill()
                child.communicate(timeout=5)

    def test_cleanup_leaves_installer_entry_point_and_shell_startup_untouched(self):
        """Even purge owns integrations and state, never the installer's files."""
        command = self.root / "bin/agent-box"
        target = self.root / "tool-venv/bin/agent-box"
        command.parent.mkdir()
        target.parent.mkdir(parents=True)
        target.write_text("installer entry point\n")
        command.symlink_to(target)
        rc = self.root / ".bashrc"
        rc.write_text(f'export PATH="{command.parent}:$PATH"\n')
        original = rc.read_bytes()
        with mock.patch.dict("os.environ", {"PATH": str(command.parent)}):
            for args in ((), ("--purge", "--yes")):
                with self.subTest(args=args):
                    self._uninstall(*args)
                    self.assertTrue(command.is_symlink())
                    self.assertEqual(command.read_text(), "installer entry point\n")
                    self.assertEqual(rc.read_bytes(), original)

    def test_codex_notify_removal_preserves_other_settings(self):
        """Uninstall removes its global command without erasing Codex preferences."""
        from agent_box import codex_settings
        self._installed_state()
        path = runtime.CODEX_HOME / "config.toml"
        path.parent.mkdir(parents=True, exist_ok=True)
        original = '# user\nmodel = "example"\n'
        path.write_text(codex_settings.NOTIFY_BLOCK + original)
        from agent_box import herdr
        hookfile = runtime.CODEX_HOME / "hooks.json"
        custom = {"hooks": {"Stop": [{"hooks": [{"type": "command", "command": "owner-stop"}]}]}}
        hookfile.write_text(json.dumps(custom))
        herdr.reconcile_codex_hooks(True, runtime.CODEX_HOME, notifications=True)
        self.assertEqual(self._uninstall(), 0)
        self.assertEqual(path.read_text(), original)
        self.assertEqual(json.loads(hookfile.read_bytes()), custom)

    def test_rendered_session_refuses_uninstall_before_touching_shared_homes(self):
        """A boxed provider home is host-backed even if the box has no desktop state."""
        settings = self._installed_state()
        original = settings.read_bytes()
        with mock.patch.dict("os.environ", {"AGENT_BOX_RUNTIME_CONFIG": "/session/config.json"}):
            with self.assertRaisesRegex(AgentBoxError, "host terminal"):
                self._uninstall("--purge", "--yes")
        self.assertEqual(settings.read_bytes(), original)

    def test_uninstall_detects_an_editor_save_after_identity_hooks_were_removed(self):
        """The remaining status line still shares its file with the editor."""
        from contextlib import redirect_stdout
        from agent_box import atomicio
        settings = self._installed_state()
        write = atomicio.atomic_write_json
        def edit(staged, data, mode):
            write(staged, data, mode)
            settings.write_text('{"model":"personal"}')
        with (mock.patch.object(atomicio, "atomic_write_json", side_effect=edit),
              redirect_stdout(io.StringIO()) as output):
            self.assertEqual(self._uninstall(), 1)
        self.assertIn("changed during apply", output.getvalue())
        self.assertEqual(json.loads(settings.read_text()), {"model": "personal"})

    def test_corrupt_claude_settings_do_not_prevent_cleaning_other_desktop_files(self):
        """A damaged user file must survive, with the unrelated owned entries still removed."""
        import contextlib
        import io
        settings = self._installed_state()
        settings.write_bytes(b"{broken")
        output = io.StringIO()
        herdr = runtime.herdr
        with mock.patch.dict("os.environ", {"HERDR_APP_HOME": str(self.root / "desktop")}):
            herdr.reconcile(True)
            herdr.reconcile_codex_hooks(True, runtime.CODEX_HOME)
            programs = herdr.paths.herdr_programs()
            with contextlib.redirect_stdout(output):
                self.assertEqual(self._uninstall(), 1)
        self.assertEqual(settings.read_bytes(), b"{broken")
        self.assertIn(f"preserved {settings}", output.getvalue())
        self.assertIn("rerun agent-box uninstall", output.getvalue())
        self.assertEqual(json.loads(programs.read_bytes())["programs"], {})
        self.assertEqual(json.loads((runtime.CODEX_HOME / "hooks.json").read_bytes()), {})

    def test_uninstall_preserves_a_claude_settings_symlink_and_removes_independent_entries(self):
        """The target of a user-managed link is outside the cleanup's write authority."""
        import contextlib
        import io
        settings = self._installed_state()
        target = self.root / "shared-settings.json"
        settings.rename(target)
        settings.symlink_to(target)
        saved = target.read_bytes()
        herdr = runtime.herdr
        with (mock.patch.dict("os.environ", {"HERDR_APP_HOME": str(self.root / "desktop")}),
              contextlib.redirect_stdout(io.StringIO()) as output):
            programs = herdr.paths.herdr_programs()
            herdr.reconcile(True)
            herdr.reconcile_codex_hooks(True, runtime.CODEX_HOME)
            self.assertEqual(self._uninstall(), 1)
        self.assertTrue(settings.is_symlink())
        self.assertEqual(target.read_bytes(), saved)
        self.assertIn(str(settings), output.getvalue())
        self.assertIn("rerun agent-box uninstall", output.getvalue())
        self.assertEqual(json.loads(programs.read_bytes())["programs"], {})
        self.assertEqual(json.loads((runtime.CODEX_HOME / "hooks.json").read_bytes()), {})

    def test_unreadable_claude_settings_report_the_public_path_and_leave_other_cleanup_possible(self):
        """A failed read through the pinned descriptor cannot abort independent integration removal."""
        from contextlib import redirect_stdout
        import errno
        settings = self._installed_state()
        original = settings.read_bytes()
        herdr = runtime.herdr
        read = Path.read_bytes

        def read_bytes(path):
            if path.parent == Path("/proc/self/fd") and path.samefile(settings):
                raise PermissionError(errno.EACCES, "Permission denied", str(path))
            return read(path)

        with mock.patch.dict("os.environ", {"HERDR_APP_HOME": str(self.root / "desktop")}):
            programs = herdr.paths.herdr_programs()
            herdr.reconcile(True)
            herdr.reconcile_codex_hooks(True, runtime.CODEX_HOME)
            with mock.patch.object(Path, "read_bytes", read_bytes), redirect_stdout(io.StringIO()) as output:
                self.assertEqual(self._uninstall(), 1)
        self.assertEqual(settings.read_bytes(), original)
        message = output.getvalue()
        self.assertIn(f"preserved {settings}", message)
        self.assertIn("rerun agent-box uninstall", message)
        self.assertNotIn("/proc/self/fd/", message)
        self.assertEqual(json.loads(programs.read_bytes())["programs"], {})
        self.assertEqual(json.loads((runtime.CODEX_HOME / "hooks.json").read_bytes()), {})

    def test_uninstall_reports_incomplete_menu_and_codex_cleanup_and_retries_after_repair(self):
        """The saved integration can remain enabled while the owner repairs files and retries removal."""
        import contextlib
        import io
        self._installed_state()
        herdr = runtime.herdr
        with mock.patch.dict("os.environ", {"HERDR_APP_HOME": str(self.root / "desktop")}):
            herdr.reconcile(True)
            herdr.reconcile_codex_hooks(True, runtime.CODEX_HOME)
            files = (herdr.paths.herdr_programs(), runtime.CODEX_HOME / "hooks.json")
            saved = [path.read_bytes() for path in files]
            malformed = (b"{broken", b'{"hooks":{"SessionStart":{"hooks":[]}}}')
            for path, data in zip(files, malformed):
                path.write_bytes(data)
            with contextlib.redirect_stdout(io.StringIO()) as output:
                self.assertEqual(self._uninstall(), 1)
            for path, invalid in zip(files, malformed):
                self.assertIn(str(path), output.getvalue())
                self.assertEqual(path.read_bytes(), invalid)
            for path, data in zip(files, saved):
                path.write_bytes(data)
            self.assertIn("rerun agent-box uninstall", output.getvalue())
            self.assertEqual(self._uninstall(), 0)
        self.assertEqual(json.loads(files[0].read_bytes())["programs"], {})
        self.assertEqual(json.loads(files[1].read_bytes()), {})

    def test_failed_uninstall_retains_the_remembered_app_for_retry(self):
        """Neither ordinary uninstall nor purge may forget a discovered profile after a failed write."""
        herdr = runtime.herdr
        app = self.root / "remembered-app"
        menu = herdr.paths.herdr_programs(app)
        marker = herdr.activation_marker(runtime.CODEX_HOME, runtime.CLAUDE_HOME, app_dir=app)
        read = herdr.read_shared_file
        for args in ((), ("--purge", "--yes")):
            with (self.subTest(args=args), mock.patch.dict(os.environ, {"HERDR_APP_HOME": ""})):
                self._installed_state()
                runtime.apply_desktop_settings(Config(), first_use=True, app_dir=app)
                owned = menu.read_bytes()

                def deny(path, **kwargs):
                    if path == menu:
                        raise PermissionError("fixture directory inaccessible")
                    return read(path, **kwargs)

                with mock.patch.object(herdr, "read_shared_file", side_effect=deny):
                    self.assertEqual(self._uninstall(*args), 1)
                self.assertEqual(menu.read_bytes(), owned)
                self.assertTrue(marker.exists())
                self.assertEqual(herdr.registration_app_dir(runtime.CODEX_HOME, runtime.CLAUDE_HOME), app)

                self.assertEqual(self._uninstall(*args), 0)
                self.assertEqual(json.loads(menu.read_bytes())["programs"], {})
                self.assertFalse(marker.exists())

    def test_purge_cleans_every_remembered_app_and_keeps_failed_cleanup_retryable(self):
        """Ambiguous automatic selection must not forget profiles that still have owned entries."""
        herdr = runtime.herdr
        self._installed_state()
        applications = [self.root / name for name in ("first-app", "second-app")]
        menus = [herdr.paths.herdr_programs(app) for app in applications]
        user_entry = {"name": "User program", "run": ["my-tool"]}
        for app, menu in zip(applications, menus):
            app.mkdir()
            menu.write_text(json.dumps({"programs": {"user-program": user_entry}}))
            runtime.apply_desktop_settings(Config(), first_use=True, app_dir=app)
        markers = [herdr.activation_marker(runtime.CODEX_HOME, runtime.CLAUDE_HOME, app_dir=app) for app in applications]
        saved = menus[1].read_bytes()
        menus[1].write_bytes(b"{")
        with mock.patch.dict(os.environ, {"HERDR_APP_HOME": ""}):
            self.assertEqual(self._uninstall("--purge", "--yes"), 1)
            self.assertEqual(json.loads(menus[0].read_bytes())["programs"], {"user-program": user_entry})
            self.assertFalse(markers[0].exists())
            self.assertTrue(markers[1].is_file())
            menus[1].write_bytes(saved)
            self.assertEqual(self._uninstall("--purge", "--yes"), 0)
        for menu in menus:
            self.assertEqual(json.loads(menu.read_bytes())["programs"], {"user-program": user_entry})
        self.assertTrue(all(not marker.exists() for marker in markers))

    def test_purge_preserves_an_app_registration_from_unavailable_provider_homes(self):
        """Cleanup must not lose the only record of another profile's menu and hooks."""
        herdr = runtime.herdr
        self._installed_state()
        local_app = self.root / "local-app"
        runtime.apply_desktop_settings(Config(), first_use=True, app_dir=local_app)
        local_marker = herdr.activation_marker(runtime.CODEX_HOME, runtime.CLAUDE_HOME, app_dir=local_app)
        app = self.root / "other-app"
        codex = self.root / "other-codex-home"
        with mock.patch.object(runtime, "CODEX_HOME", codex):
            runtime.apply_desktop_settings(Config(), first_use=True, app_dir=app)
        marker = herdr.activation_marker(codex, runtime.CLAUDE_HOME, app_dir=app)
        menu = herdr.paths.herdr_programs(app)
        before = menu.read_bytes()
        with mock.patch.dict(os.environ, {"HERDR_APP_HOME": ""}):
            self.assertEqual(self._uninstall("--purge", "--yes"), 1)
            self.assertFalse(local_marker.exists())
            self.assertTrue(marker.is_file())
            self.assertEqual(menu.read_bytes(), before)
            with mock.patch.object(runtime, "CODEX_HOME", codex):
                self.assertEqual(self._uninstall("--purge", "--yes"), 0)
        self.assertFalse(marker.exists())
        self.assertEqual(json.loads(menu.read_bytes())["programs"], {})

    def test_relative_app_override_reports_failed_cleanup_and_keeps_the_remembered_profile(self):
        """A bad override must not let purge forget a registered menu it never opened."""
        from contextlib import redirect_stdout

        self._installed_state()
        herdr = runtime.herdr
        app = self.root / "remembered-app"
        menu = herdr.paths.herdr_programs(app)
        marker = herdr.activation_marker(runtime.CODEX_HOME, runtime.CLAUDE_HOME, app_dir=app)
        runtime.apply_desktop_settings(Config(), first_use=True, app_dir=app)
        before = menu.read_bytes()
        with mock.patch.dict(os.environ, {"HERDR_APP_HOME": "relative"}):
            settings = Config()
            settings.host.herdr_desktop = False
            with self.assertRaisesRegex(AgentBoxError, "absolute configuration directory"):
                runtime.apply_desktop_settings(settings)
            with redirect_stdout(io.StringIO()) as output:
                self.assertEqual(self._uninstall("--purge", "--yes"), 1)
            self.assertIn("HERDR_APP_HOME", output.getvalue())
        self.assertEqual(menu.read_bytes(), before)
        self.assertTrue(marker.exists())
        with mock.patch.dict(os.environ, {"HERDR_APP_HOME": ""}):
            self.assertEqual(self._uninstall("--purge", "--yes"), 0)
        self.assertFalse(marker.exists())
        self.assertEqual(json.loads(menu.read_bytes())["programs"], {})

    def test_the_status_line_is_removed(self):
        settings = self._installed_state()
        self._uninstall()
        self.assertNotIn("statusLine", json.loads(settings.read_text()))

    def test_marker_failure_still_removes_independent_integrations(self):
        """An inaccessible registration marker must not leave installed skills or credentials behind."""
        from contextlib import redirect_stdout
        self._installed_state()
        marker = runtime.herdr.activation_marker(runtime.CODEX_HOME, runtime.CLAUDE_HOME)
        marker.parent.mkdir(parents=True)
        marker.write_text(json.dumps({"app_dir": str(runtime.herdr.paths.herdr_app_dir())}))
        unlink = Path.unlink

        def inaccessible(path, **kwargs):
            if path == marker:
                raise PermissionError("registration directory inaccessible")
            unlink(path, **kwargs)

        with mock.patch.object(Path, "unlink", inaccessible), redirect_stdout(io.StringIO()) as output:
            self.assertEqual(self._uninstall(), 1)
        self.assertIn(str(marker), output.getvalue())
        self.assertTrue(marker.exists())
        self.assertFalse((self.shared / "ab-tracker").exists())
        self.assertFalse(self.notify_credentials.exists())
        self.assertFalse(self.credentials.exists())

    def test_a_status_line_someone_else_configured_survives(self):
        settings = self.claude / "settings.json"
        settings.parent.mkdir(parents=True)
        settings.write_text(json.dumps({"statusLine": {"type": "command", "command": "mine"}}))
        self._uninstall()
        self.assertEqual(json.loads(settings.read_text())["statusLine"]["command"], "mine")

    def test_the_skill_links_are_removed(self):
        self._installed_state()
        self.assertTrue((self.claude / "skills/ab-tracker").is_symlink())
        self.assertTrue((self.claude / "skills/ab-setup").is_symlink())
        self._uninstall()
        self.assertFalse((self.claude / "skills/ab-tracker").exists())
        self.assertFalse((self.claude / "skills/ab-setup").is_symlink())

    def test_the_installed_skills_are_removed(self):
        """Uninstall retires the setup skill even though ordinary apply always installs it."""
        self._installed_state()
        self.assertTrue((self.shared / "ab-tracker/SKILL.md").is_file())
        self.assertTrue((self.shared / "ab-setup/SKILL.md").is_file())
        self._uninstall()
        self.assertFalse((self.shared / "ab-tracker").exists())
        self.assertFalse((self.shared / "ab-setup").exists())

    def test_a_skill_the_user_owns_is_left_behind(self):
        """Ownership runs the same direction on the way out as on the way in."""
        mine = self.shared / "handwritten"
        mine.mkdir()
        (mine / "SKILL.md").write_text("# mine\n")
        self._uninstall()
        self.assertTrue((mine / "SKILL.md").is_file())

    def test_the_rendered_credentials_are_removed(self):
        self._installed_state()
        self._uninstall()
        self.assertFalse(self.credentials.exists())
        self.assertFalse(self.notify_credentials.exists())
        self.assertFalse(self.registry_copies.exists())
        self.assertFalse(self.kubeconfig_copies.exists())
        self.assertFalse(self.cloud_copies.exists())

    def test_config_and_state_survive_without_purge(self):
        """Uninstalling the wiring is not the same as discarding the settings."""
        self._installed_state()
        self._uninstall()
        self.assertTrue((self.config_root / "config.json").is_file())

    def test_purge_deletes_config_and_state_when_confirmed(self):
        """Purge removes this profile's private recovery files while preserving other profiles."""
        from agent_box import paths
        self._installed_state()
        private = paths.host_private_state()
        private.mkdir(parents=True)
        transient = paths.launch_state()
        transient.mkdir()
        with mock.patch.object(paths, "STATE_ROOT", self.root / "other-state"):
            other = paths.host_private_state()
            other.mkdir()
            self.addCleanup(other.rmdir)
            other_transient = paths.launch_state()
            other_transient.mkdir()
        self._uninstall("--purge", "--yes")
        self.assertFalse(self.config_root.exists())
        self.assertFalse(self.state.exists())
        self.assertFalse(private.exists())
        self.assertTrue(other.is_dir())
        self.assertFalse(transient.exists())
        self.assertTrue(other_transient.is_dir())
        self.assertTrue(paths.host_admission_lock().exists())

    def test_purge_asks_first_and_a_refusal_keeps_everything(self):
        self._installed_state()
        with mock.patch("builtins.input", return_value="n"):
            self._uninstall("--purge")
        self.assertTrue((self.config_root / "config.json").is_file())

    def test_purge_accepts_an_explicit_yes_at_the_prompt(self):
        self._installed_state()
        with mock.patch("builtins.input", return_value="y"):
            self._uninstall("--purge")
        self.assertFalse(self.config_root.exists())

    def test_an_interrupted_prompt_keeps_everything(self):
        self._installed_state()
        with mock.patch("builtins.input", side_effect=EOFError):
            self._uninstall("--purge")
        self.assertTrue((self.config_root / "config.json").is_file())

    def test_running_on_a_clean_machine_is_harmless(self):
        self.assertEqual(self._uninstall(), 0)

    def test_repeated_purge_reports_only_directories_it_deleted(self):
        """Nothing is left for the second run, so it must not claim another deletion."""
        self._installed_state()
        for expected in (True, False):
            with contextlib.redirect_stdout(io.StringIO()) as output:
                self.assertEqual(self._uninstall("--purge", "--yes"), 0)
            self.assertEqual(f"deleted {self.state}" in output.getvalue(), expected)

    def test_an_unknown_argument_is_rejected(self):
        with self.assertRaises(AgentBoxError):
            self._uninstall("--everything")

    def test_every_workspace_box_is_removed(self):
        with mock.patch.object(runtime, "managed_container_names", return_value=["a", "b"]), \
             mock.patch.object(runtime, "inspect_workspace_container", return_value=None), \
             mock.patch.object(
                 runtime, "remove_workspace_container_then_confirm_absent") as remove:
            self._uninstall(podman="/usr/bin/podman")
        self.assertEqual([call.args[0] for call in remove.call_args_list], ["a", "b"])

    def test_a_failed_box_removal_still_names_the_removed_ones(self):
        """The next run finds only the failed box, so this run must report the others."""
        with (mock.patch.object(runtime, "managed_container_names", return_value=["a", "b"]),
              mock.patch.object(runtime, "inspect_workspace_container", return_value=None),
              mock.patch.object(runtime, "remove_workspace_container_then_confirm_absent",
                                side_effect=[None, AgentBoxError("b is busy")]),
              contextlib.redirect_stdout(io.StringIO()) as output,
              self.assertRaisesRegex(AgentBoxError, "busy")):
            self._uninstall(podman="/usr/bin/podman")
        self.assertEqual(output.getvalue(), "agent-box: removed workspace box a\n")

    def test_purge_names_deleted_volumes_when_a_later_cluster_fails(self):
        """A retry no longer finds the first volume, so the failed run must have reported it."""
        first, second = "a" * 16, "b" * 16

        def remove(workspace, state, *, data):
            if data and workspace == second:
                raise AgentBoxError("volume is in use")
            return f"removed k3s data volume for {workspace}" if data else None

        runtime.k3s.remove.side_effect = remove
        with (mock.patch.object(runtime, "managed_container_names", return_value=[]),
              mock.patch.object(runtime.k3s, "all_workspaces", return_value=[first, second]),
              contextlib.redirect_stdout(io.StringIO()) as output,
              self.assertRaisesRegex(AgentBoxError, "in use")):
            self._uninstall("--purge", "--yes", podman="/bin/true")
        self.assertEqual(output.getvalue().count(f"removed k3s data volume for {first}"), 1)

    def test_purge_can_finish_an_interrupted_disposable_stop_after_podman_resources_are_gone(self):
        """Until the ownership record is released a later state profile cannot start the project."""
        from agent_box import paths
        workspace = "a" * 16
        root = runtime.workspace_state_root(workspace)
        retry = root / "k3s"
        retry.mkdir(parents=True)
        settings = Config().box.k3s
        settings.enabled = True
        settings.persistent_data = False
        runtime.k3s._Admission(disposal="b" * 32).save(workspace)
        runtime.k3s.admit(root, settings)
        with (mock.patch.object(runtime, "managed_container_names", return_value=[]),
              mock.patch.object(runtime.k3s, "inspect", return_value=None),
              mock.patch.object(runtime.k3s, "_owned_exists", return_value=False),
              mock.patch.object(runtime.k3s, "has_volume", return_value=False)):
            runtime.k3s.remove.side_effect = AgentBoxError("interrupted release")
            with self.assertRaisesRegex(AgentBoxError, "interrupted release"):
                self._uninstall("--purge", "--yes", podman="/bin/true")
            self.assertTrue(retry.is_dir())
            self.assertEqual(runtime.k3s.last_admission(workspace)[1], root.resolve())
            runtime.k3s.remove.side_effect = self.remove_cluster
            self.assertEqual(self._uninstall("--purge", "--yes", podman="/bin/true"), 0)
        self.assertFalse(paths.cluster_admission_path(workspace).exists())
        self.assertFalse(self.state.exists())

    def test_purge_keeps_configuration_and_state_when_resource_inventory_fails(self):
        """An incomplete list cannot authorize data loss, even with --yes."""
        self._installed_state()
        runtime.k3s.all_workspaces.return_value = ["a" * 16]
        runtime.nested_podman_workspaces.return_value = ["b" * 16]
        for module, inventory in ((runtime.k3s, "all_workspaces"), (runtime.k3s, "has_volume"),
                                  (runtime, "nested_podman_workspaces"), (runtime.host_podman, "volume_names")):
            with (self.subTest(inventory=inventory), mock.patch.object(runtime, "managed_container_names", return_value=[]),
                  mock.patch.object(module, inventory, side_effect=AgentBoxError("inventory unavailable")),
                  contextlib.redirect_stdout(io.StringIO()) as output):
                self.assertEqual(self._uninstall("--purge", "--yes", podman="/bin/true"), 1)
                self.assertIn("inventory unavailable", output.getvalue())
                self.assertTrue((self.config_root / "config.json").exists())
                self.assertTrue(self.credentials.exists())
                runtime.k3s.remove.assert_not_called()
                runtime.remove_nested_podman_volume.assert_not_called()
        with mock.patch.object(runtime, "managed_container_names", return_value=[]):
            self.assertEqual(self._uninstall("--purge", "--yes", podman="/bin/true"), 0)
        self.assertFalse(self.state.exists())

    def test_purge_groups_volumes_by_creating_state_directory_before_confirmation(self):
        """The same project can have volumes created under different state profiles."""
        first, second, empty = "a" * 16, "b" * 16, "c" * 16
        runtime.record_workspace_path(first, str(self.root / "project"))
        runtime.k3s.all_workspaces.return_value = [first, second, empty]
        runtime.k3s.has_volume.side_effect = lambda workspace: workspace != empty
        runtime.nested_podman_workspaces.return_value = [first, second]
        local = str(self.state.resolve())
        labels = {runtime.k3s.name(first): str(self.root / "other"), runtime.k3s.name(second): local,
                  runtime.nested_podman_volume(first): local, runtime.nested_podman_volume(second): None}

        def inventory(*args):
            if args[0] == "info":
                return mock.DEFAULT
            self.assertEqual(args[:2], ("volume", "ls"))
            self.assertIn(f"--filter=label=io.agent-box.state-dir={local}", args)
            return subprocess.CompletedProcess(args, 0, "\n".join(name for name in labels if labels[name] == local), "")

        runtime.host_podman._run.side_effect = inventory
        out = io.StringIO()

        def decline(prompt):
            before = out.getvalue()
            self.assertIn("AGENT_BOX_STATE_DIR", before)
            self.assertIn("both groups", before)
            here, elsewhere = before.split("another or unknown state directory")
            for name, state in labels.items():
                self.assertIn(name, here if state == local else elsewhere)
                self.assertNotIn(name, elsewhere if state == local else here)
            self.assertNotIn(runtime.k3s.name(empty), before)
            self.assertFalse(any(call.kwargs["data"] for call in runtime.k3s.remove.call_args_list))
            runtime.remove_nested_podman_volume.assert_not_called()
            return "n"

        with (mock.patch.object(runtime, "managed_container_names", return_value=[]),
              contextlib.redirect_stdout(out), mock.patch("builtins.input", side_effect=decline) as confirm):
            self.assertEqual(self._uninstall("--purge", podman="/bin/true"), 0)
        confirm.assert_called_once()
        self.assertFalse(any(call.kwargs["data"] for call in runtime.k3s.remove.call_args_list))
        runtime.remove_nested_podman_volume.assert_not_called()

    def test_purge_reports_only_volumes_actually_deleted(self):
        """An intervening manual removal cannot count as a successful agent-box deletion."""
        workspace = "a" * 16
        runtime.k3s.all_workspaces.return_value = [workspace]
        runtime.k3s.remove.return_value = None
        runtime.nested_podman_workspaces.return_value = [workspace]
        runtime.remove_nested_podman_volume.return_value = False
        with (mock.patch.object(runtime, "managed_container_names", return_value=[]),
              contextlib.redirect_stdout(io.StringIO()) as out):
            self.assertEqual(self._uninstall("--purge", "--yes", podman="/bin/true"), 0)
        self.assertNotIn("deleted the data of 1 k3s", out.getvalue())
        self.assertNotIn("deleted the nested Podman data of 1", out.getvalue())
        self.assertNotIn("removed k3s data volume", out.getvalue())
        self.assertNotIn("deleted nested Podman data", out.getvalue())

    def test_clusters_lose_containers_at_once_but_data_only_after_a_confirmed_purge(self):
        """Cluster data is agent-box state: it goes with --purge and never before the answer."""
        runtime.k3s.all_workspaces.return_value = ["0123456789abcdef"]
        with mock.patch.object(runtime, "managed_container_names", return_value=[]):
            self._uninstall(podman="/usr/bin/podman")
            self.assertEqual([c.kwargs["data"] for c in runtime.k3s.remove.call_args_list], [False])
            runtime.k3s.remove.reset_mock()
            with mock.patch("builtins.input", return_value="n"):
                self._uninstall("--purge", podman="/usr/bin/podman")
            self.assertEqual([c.kwargs["data"] for c in runtime.k3s.remove.call_args_list], [False])
            runtime.k3s.remove.reset_mock()
            self._uninstall("--purge", "--yes", podman="/usr/bin/podman")
        self.assertEqual([c.kwargs["data"] for c in runtime.k3s.remove.call_args_list], [False, True])

    def test_nested_podman_data_is_named_and_deleted_only_after_a_confirmed_purge(self):
        """Pulled images and build cache are agent-box state like a cluster's, never lost unasked."""
        runtime.nested_podman_workspaces.return_value = ["0123456789abcdef"]
        with mock.patch.object(runtime, "managed_container_names", return_value=[]):
            with mock.patch("sys.stdout", new_callable=io.StringIO) as out:
                self._uninstall(podman="/usr/bin/podman")
            self.assertIn("podman volume rm agent-box-podman-0123456789abcdef", out.getvalue())
            with mock.patch("builtins.input", return_value="n"):
                self._uninstall("--purge", podman="/usr/bin/podman")
            runtime.remove_nested_podman_volume.assert_not_called()
            self._uninstall("--purge", "--yes", podman="/usr/bin/podman")
        runtime.remove_nested_podman_volume.assert_called_once_with("0123456789abcdef")

    def test_the_image_is_never_deleted(self):
        """Large, trivially rebuilt, and not something to remove unasked."""
        with mock.patch.object(runtime.subprocess, "run") as run:
            self._uninstall()
        for call in run.call_args_list:
            self.assertNotIn("rmi", call.args[0])


if __name__ == "__main__":
    unittest.main()
