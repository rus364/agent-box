"""Antigravity settings belong to the user, including entries identical to defaults."""

from concurrent.futures import ThreadPoolExecutor
import contextlib
import io
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest import mock

from agent_box import agy_settings as settings, cli, config as config_module, paths
from agent_box.config import Config
from agent_box.errors import AgentBoxError


class AgySettingsTests(unittest.TestCase):
    def setUp(self):
        temporary = self.enterContext(tempfile.TemporaryDirectory())
        self.root = Path(temporary) / "profile"
        self.workflow = Path(temporary) / "workflow"
        self.enterContext(mock.patch.object(paths, "CONTAINER_AGY_ROOT", self.root))
        self.enterContext(mock.patch.object(paths, "WORKFLOW_STATE", self.workflow))
        self.enterContext(mock.patch.dict(os.environ, {}, clear=True))

    @staticmethod
    def write(path, data):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(data, indent=4) + "\n")
        return path

    @staticmethod
    def read(path):
        return json.loads(path.read_text())

    def test_workflow_settings_own_only_appended_rules_and_follow_state_root(self):
        """Refresh moves the state grants and retains independently set permission priorities."""
        user_permissions = {"allow": ["command(agent-box tracker)", "command(git log)", "command(custom)"],
                            "ask": ["command(git add)"], "deny": ["command(git push)", "command(git fetch)"]}
        original = {"permissions": user_permissions, "modelProvider": "gemini"}
        profile = self.write(paths.agy_settings_path(), original)
        self.assertTrue(settings.reconcile_settings(self.root, workflow_permissions=True))
        marker = paths.agy_permissions_marker_path()
        wanted = settings.workflow_permission_rules()
        owned = [rule for rule in wanted if rule not in user_permissions["allow"]]
        self.assertEqual(self.read(marker), {"added": owned})
        self.assertEqual(self.read(profile)["permissions"],
                         {**user_permissions, "allow": [*user_permissions["allow"], *owned]})
        self.assertIn("\n    \"permissions\"", profile.read_text())
        self.assertNotIn("command(git push)", owned)
        self.assertNotIn("agent-box-permissions", profile.read_text())
        with mock.patch.object(paths, "WORKFLOW_STATE", self.workflow / "moved"):
            self.assertTrue(settings.reconcile_settings(self.root, workflow_permissions=True))
            allowed = self.read(profile)["permissions"]["allow"]
            self.assertIn(f"write_file({self.workflow / 'moved'})", allowed)
        self.assertNotIn(f"write_file({self.workflow})", allowed)
        self.assertTrue(settings.reconcile_settings(self.root, workflow_permissions=False))
        self.assertEqual(self.read(profile), original)
        self.assertFalse(marker.exists())

    def test_session_reads_never_replace_an_explicit_decision_or_a_malformed_profile(self):
        """A native ask or deny for the exact path must not acquire a competing allow rule."""
        config = Config()
        config.agents.agy.workflow_permissions = True
        snapshot = self.write(self.root.parent / "sessions" / ("1" * 32) / "config.json", {})
        rule = f"read_file({snapshot})"
        for policy in ({"allow": [rule]}, {"ask": [rule]}, {"deny": [rule]}, {"allow": "invalid"}):
            with self.subTest(policy=policy):
                profile = self.write(paths.agy_settings_path(), {"permissions": policy})
                before = profile.read_bytes()
                report = []
                self.assertIsNone(settings.session_settings(config, [], snapshot, report=report))
                self.assertEqual(bool(report), policy.get("allow") == "invalid")
                self.assertEqual(profile.read_bytes(), before)
                self.assertEqual(list(snapshot.parent.iterdir()), [snapshot])

    def test_malformed_workspace_permissions_direct_diagnostics_to_the_box(self):
        """The launching terminal would check an independent, healthy host profile."""
        config = Config()
        config.agents.agy.workflow_permissions = True
        snapshot = self.write(self.root.parent / "sessions/config.json", {})
        self.write(paths.agy_settings_path(), {"permissions": {}})
        workspace = self.root.with_name("workspace")
        profile = self.write(paths.agy_settings_path(workspace), {"permissions": {"deny": "invalid"}})
        original = profile.read_bytes()
        spec = mock.Mock(admitted_id="", binds={self.root: (workspace, False)})
        for inside in (False, True):
            with (self.subTest(inside=inside), mock.patch("agent_box.runtime.inside_box", return_value=inside),
                  mock.patch.object(paths, "CONTAINER_AGY_ROOT", workspace if inside else self.root)):
                report = []
                self.assertIsNone(settings.session_settings(config, [], snapshot, spec=None if inside else spec,
                                                            report=report))
                self.assertIn("Inside the workspace box, run agent-box config check agy", report[0])
                self.assertEqual(profile.read_bytes(), original)

    def test_box_rules_use_fixed_destination_despite_unrelated_host_path(self):
        """Rules use the box mount path even when its host counterpart redirects."""
        self.workflow.mkdir(mode=0o700)
        destination = self.workflow.with_name("box-home") / "workflow"
        destination.parent.mkdir()
        unrelated = self.workflow.with_name("unrelated")
        unrelated.mkdir()
        unrelated.chmod(0o777)
        destination.symlink_to(unrelated, target_is_directory=True)

        with (mock.patch.multiple(paths, CONTAINER_WORKFLOW_STATE=destination, CODEX_HOME=destination.parent),
              mock.patch.object(os.path, "samefile", return_value=True) as samefile):
            for container, state in ((False, self.workflow), (True, destination)):
                with self.subTest(container=container):
                    root = self.root.with_name("box-profile") if container else self.root
                    self.assertTrue(settings.reconcile_settings(
                        root, workflow_permissions=True, container=container,
                        workflow_box=self.workflow_box(destination)))
                    allowed = self.read(paths.agy_settings_path(root))["permissions"]["allow"]
                    self.assertEqual([rule for rule in allowed if rule.startswith(("read_file(", "write_file("))],
                                     [f"read_file({state})", f"write_file({state})"])
            samefile.assert_called_once_with(self.workflow, Path(f"/proc/{os.getpid()}/root") / destination.relative_to("/"))

    def test_box_destination_must_not_inject_sandbox_rule_syntax(self):
        """A literal box state path must not match other sandbox locations."""
        destination = self.workflow.with_name("box-workflow*")
        with mock.patch.object(paths, "CONTAINER_WORKFLOW_STATE", destination):
            report = []
            settings.reconcile_settings(self.root, workflow_permissions=True, container=True,
                                        workflow_box=self.workflow_box(destination), report=report)
            self.assertIn("Unsafe Antigravity workflow destination", report[0])
            allowed = self.read(paths.agy_settings_path())["permissions"]["allow"]
            self.assertFalse(any(rule.startswith(("read_file(", "write_file(")) for rule in allowed))

    def test_unsafe_workflow_roots_cannot_grant_sandbox_access(self):
        """Broad, redirected and globbed paths must leave the native settings untouched."""
        linked = self.workflow.with_name("linked")
        linked.symlink_to(self.workflow, target_is_directory=True)
        broad = self.workflow.with_name("shared")
        broad.mkdir(mode=0o700)
        broad.chmod(0o777)
        destination = self.workflow.with_name("box-workflow")
        with mock.patch.object(paths, "CONTAINER_WORKFLOW_STATE", destination):
            for state in (Path("/"), Path("/tmp"), paths.HOST_HOME, paths.XDG_CONFIG_HOME / "workflow",
                          self.workflow.with_name("workflow*)"), linked, broad):
                with (self.subTest(state=state), mock.patch.object(paths, "WORKFLOW_STATE", state),
                      self.assertRaisesRegex(AgentBoxError, "Unsafe Antigravity workflow directory")):
                    settings.reconcile_settings(self.root, workflow_permissions=True)
                self.assertFalse(self.root.exists())
                with (self.subTest(state=state, container=True), mock.patch.object(paths, "WORKFLOW_STATE", state)):
                    report = []
                    box = self.root.with_name("box-profile")
                    settings.reconcile_settings(
                        box, workflow_permissions=True, container=True,
                        workflow_box=self.workflow_box(destination, source=state), report=report)
                    self.assertIn("Unsafe Antigravity workflow directory", report[0])
                    allowed = self.read(paths.agy_settings_path(box))["permissions"]["allow"]
                    self.assertFalse(any(rule.startswith(("read_file(", "write_file(")) for rule in allowed))

    def test_disabled_never_creates_files_and_malformed_settings_stay_intact(self):
        """A remove-only call has no directory side effects and invalid JSON stays available to repair."""
        self.assertFalse(settings.reconcile_settings(self.root, workflow_permissions=False, statusline=False))
        self.assertFalse(settings.reconcile_hooks(self.root, notify=False))
        self.assertFalse(settings.reconcile_skills(self.root))
        self.assertFalse(self.root.exists())
        path = self.write(paths.agy_settings_path(), {"permissions": []})
        original = path.read_bytes()
        with self.assertRaisesRegex(AgentBoxError, "Invalid permissions"):
            settings.reconcile_settings(self.root, workflow_permissions=True)
        self.assertEqual(path.read_bytes(), original)
        self.assertFalse(paths.agy_permissions_marker_path().exists())

    def test_interrupted_publish_recovers_ownership_before_disable(self):
        """If the writer stops after publication, cleanup can still identify its exact additions."""
        profile = self.write(paths.agy_settings_path(), {"permissions": {"allow": ["command(custom)"]}})
        current_write = settings.write_shared_text

        def interrupted(*args, **kwargs):
            current_write(*args, **kwargs)
            raise KeyboardInterrupt

        with mock.patch.object(settings, "write_shared_text", side_effect=interrupted):
            with self.assertRaises(KeyboardInterrupt):
                settings.reconcile_settings(self.root, workflow_permissions=True)
        self.assertIn("pending", self.read(paths.agy_permissions_marker_path()))
        settings.reconcile_settings(self.root, workflow_permissions=False)
        self.assertEqual(self.read(profile), {"permissions": {"allow": ["command(custom)"]}})
        self.assertFalse(paths.agy_permissions_marker_path().exists())

    def test_status_only_ownership_conflict_does_not_block_host_workflow_guard(self):
        """A status line cannot grant workflow access, even while its ownership is unsettled."""
        profile = self.write(paths.agy_settings_path(), {"statusLine": None})
        marker = paths.agy_permissions_marker_path()
        native_write = settings.write_shared_text

        def interrupted(*args, **kwargs):
            native_write(*args, **kwargs)
            raise KeyboardInterrupt

        with mock.patch.object(settings, "write_shared_text", side_effect=interrupted), self.assertRaises(KeyboardInterrupt):
            settings.reconcile_settings(self.root, statusline=True)
        payload = self.read(profile)
        payload["theme"] = "dark"
        self.write(profile, payload)
        before = marker.read_bytes(), profile.read_bytes()
        with mock.patch("agent_box.config.load_config") as load:
            settings.verify_workflow_permissions(self.root)
        load.assert_not_called()
        self.assertEqual((marker.read_bytes(), profile.read_bytes()), before)

    def test_interrupted_apply_and_cleanup_keep_empty_slots_in_both_versions(self):
        """A retry restores the recorded empty slots from either side of a shared-file exchange."""
        cases = (
            (paths.agy_settings_path(), paths.agy_permissions_marker_path(),
             {"permissions": {"allow": []}, "statusLine": None},
             lambda enabled: settings.reconcile_settings(self.root, workflow_permissions=enabled, statusline=enabled)),
            (paths.agy_skills_config_path(), paths.agy_skills_marker_path(), {"entries": []},
             lambda enabled: settings.reconcile_skills(self.root, self.root / "shared", uninstall=not enabled)),
        )
        current_write = settings.write_shared_text
        self.enterContext(mock.patch("agent_box.config.effective_config", return_value=Config()))
        self.enterContext(mock.patch("agent_box.config.load_config", return_value=Config()))
        for profile, marker, initial, reconcile in cases:
            for enabled in (True, False):
                for published in (True, False):
                    with self.subTest(profile=profile.name, enabled=enabled, published=published):
                        self.write(profile, initial)
                        if not enabled:
                            reconcile(True)

                        def interrupted(*args, **kwargs):
                            if published:
                                current_write(*args, **kwargs)
                            raise KeyboardInterrupt

                        with (mock.patch.object(settings, "write_shared_text", side_effect=interrupted),
                              self.assertRaises(KeyboardInterrupt)):
                            reconcile(enabled)
                        before = profile.read_bytes(), marker.read_bytes()
                        self.assertIn("pending", self.read(marker))
                        # An explicit profile check resolves which version is on
                        # disk without applying saved host policy or settling it.
                        self.assertEqual(settings.check_profile(self.root)[2], [])
                        self.assertEqual((profile.read_bytes(), marker.read_bytes()), before)
                        reconcile(False)
                        self.assertEqual(self.read(profile), initial)
                        self.assertFalse(marker.exists())

    def test_concurrent_apply_cannot_duplicate_grants_or_lose_the_owner(self):
        """Two consenting sessions share one settings file and remove the same owned entries."""
        self.workflow.mkdir()
        self.enterContext(mock.patch.object(paths, "CONTAINER_WORKFLOW_STATE", self.workflow))
        box = self.workflow_box(self.workflow)

        def apply(_):
            return settings.reconcile_settings(self.root, workflow_permissions=True, container=True,
                                               workflow_box=box)

        with ThreadPoolExecutor(max_workers=2) as executor:
            self.assertCountEqual(executor.map(apply, range(2)), [True, False])
        wanted = list(settings.workflow_permission_rules(container=True, workflow_box=box))
        self.assertIn(f"read_file({paths.CONTAINER_WORKFLOW_STATE})", wanted)
        self.assertIn(f"write_file({paths.CONTAINER_WORKFLOW_STATE})", wanted)
        self.assertEqual(self.read(paths.agy_permissions_marker_path()), {"added": wanted})
        self.assertEqual(self.read(paths.agy_settings_path()), {"permissions": {"allow": wanted}})

    def test_settings_restore_empty_slots_after_apply_and_cleanup(self):
        """Refresh keeps the original permission and status slots for either cleanup entry point."""
        for initial in ({}, {"permissions": {}, "statusLine": {}},
                        {"permissions": {"allow": []}, "statusLine": None}):
            for uninstall in (False, True):
                with self.subTest(initial=initial, uninstall=uninstall):
                    profile = self.write(paths.agy_settings_path(), {"theme": "dark", **initial})
                    marker = paths.agy_permissions_marker_path()
                    self.assertTrue(settings.reconcile_settings(self.root, workflow_permissions=True, statusline=True))
                    before = profile.read_bytes(), marker.read_bytes()
                    self.assertFalse(settings.reconcile_settings(self.root, workflow_permissions=True, statusline=True))
                    self.assertEqual((profile.read_bytes(), marker.read_bytes()), before)
                    if uninstall:
                        self.assertEqual(settings.cleanup(self.root), [])
                    else:
                        self.assertTrue(settings.reconcile_settings(self.root, workflow_permissions=False,
                                                                    statusline=False))
                    self.assertEqual(self.read(profile), {"theme": "dark", **initial})
                    self.assertFalse(marker.exists())

    def test_statusline_user_edit_retires_ownership_without_losing_ready_box_permissions(self):
        """Marker-only status cleanup leaves the permission slot and surviving rules owned."""
        profile = self.write(paths.agy_settings_path(), {"permissions": {}, "statusLine": None})
        settings.reconcile_settings(self.root, workflow_permissions=True, statusline=True)
        current = self.read(profile)
        current["statusLine"]["padding"] = 4
        current["permissions"]["allow"].remove("command(git log)")
        self.write(profile, current)
        marker = paths.agy_permissions_marker_path()
        before = profile.read_bytes(), marker.read_bytes()
        self.assertFalse(settings.reconcile_settings(self.root, statusline=False))
        self.assertEqual(profile.read_bytes(), before[0])
        self.assertNotEqual(marker.read_bytes(), before[1])

        settings.reconcile_settings(self.root, workflow_permissions=True, container=True, add_workflow_rules=False)
        ready = self.read(profile)
        self.assertEqual(ready["permissions"]["allow"], [rule for rule in current["permissions"]["allow"]
                                                        if rule.startswith("command(")])
        self.assertTrue(settings.reconcile_settings(self.root, workflow_permissions=False, add_workflow_rules=False))
        self.assertEqual(self.read(profile), {"permissions": {}, "statusLine": current["statusLine"]})
        self.assertFalse(marker.exists())

    def test_ready_box_preserves_user_readded_command_and_file_rules(self):
        """Observed deletions release rule ownership while other grants and slots remain owned."""
        self.workflow.mkdir()
        self.enterContext(mock.patch.object(paths, "CONTAINER_WORKFLOW_STATE", self.workflow))
        box = self.workflow_box(self.workflow)
        removed = ["command(git log)", f"read_file({self.workflow})"]
        for uninstall in (False, True):
            with self.subTest(uninstall=uninstall):
                profile = self.write(paths.agy_settings_path(), {"permissions": {"allow": []}, "statusLine": None})
                marker = paths.agy_permissions_marker_path()
                settings.reconcile_settings(self.root, workflow_permissions=True, statusline=True,
                                            container=True, workflow_box=box)
                expected = self.read(marker)
                edited = self.read(profile)
                for rule in removed:
                    edited["permissions"]["allow"].remove(rule)
                    expected["added"].remove(rule)
                before = self.write(profile, edited).read_bytes()

                self.assertFalse(settings.reconcile_settings(self.root, workflow_permissions=True,
                                                             container=True, workflow_box=box, add_workflow_rules=False))
                self.assertEqual(profile.read_bytes(), before)
                self.assertEqual(self.read(marker), expected)
                edited["permissions"]["allow"].extend(removed)
                self.write(profile, edited)
                if uninstall:
                    self.assertEqual(settings.cleanup(self.root), [])
                else:
                    settings.reconcile_settings(self.root, workflow_permissions=False, statusline=False,
                                                container=True, workflow_box=box, add_workflow_rules=False)
                self.assertEqual(self.read(profile), {"permissions": {"allow": removed}, "statusLine": None})
                self.assertFalse(marker.exists())

    def test_ready_box_retires_ownership_after_all_managed_rules_disappear(self):
        """An empty permission slot stays in the user's file after its receipt is retired."""
        profile = self.write(paths.agy_settings_path(), {"permissions": {}})
        marker = paths.agy_permissions_marker_path()
        settings.reconcile_settings(self.root, workflow_permissions=True)
        before = self.write(profile, {"permissions": {"allow": []}}).read_bytes()
        self.assertFalse(settings.reconcile_settings(self.root, workflow_permissions=True, add_workflow_rules=False))
        self.assertEqual(profile.read_bytes(), before)
        self.assertFalse(marker.exists())

    def test_apply_recaptures_empty_slots_after_user_removes_managed_settings(self):
        """A fresh installation uses the updated empty shape even if an old record still exists."""
        profile = self.write(paths.agy_settings_path(), {"permissions": {}, "statusLine": None})
        settings.reconcile_settings(self.root, workflow_permissions=True, statusline=True)
        latest = {"permissions": {"allow": []}}
        self.write(profile, latest)
        settings.reconcile_settings(self.root, workflow_permissions=True, statusline=True)
        self.assertEqual(settings.cleanup(self.root), [])
        self.assertEqual(self.read(profile), latest)

    def workflow_box(self, destination, *, source=None):
        return {"State": {"Pid": os.getpid()}, "Mounts": [
            {"Type": "bind", "Source": str(self.workflow if source is None else source),
             "Destination": str(destination), "RW": True}]}

    def test_status_line_slot_honors_user_configuration_and_apply_override(self):
        """An opt-out environment cannot remove a working status line during apply."""
        custom = {"statusLine": {"type": "command", "command": "local-status"}}
        profile = self.write(paths.agy_settings_path(), custom)
        self.assertFalse(settings.reconcile_settings(self.root, statusline=True))
        self.assertEqual(self.read(profile), custom)
        self.write(profile, {"statusLine": {}})
        self.assertTrue(settings.reconcile_settings(self.root, statusline=True))
        self.assertEqual(self.read(profile)["statusLine"], {
            "type": "command", "command": "agent-box statusline", "enabled": True, "stack_with_default": True,
        })
        self.assertTrue(settings.reconcile_settings(self.root, statusline=False))
        self.assertEqual(self.read(profile), {"statusLine": {}})
        self.assertTrue(settings.reconcile_settings(self.root, statusline=True))
        with mock.patch.dict(os.environ, {"AGENT_BOX_STATUSLINE": "0"}):
            self.assertFalse(settings.reconcile_settings(self.root, statusline=False))
            self.assertIn("statusLine", self.read(profile))
            self.assertTrue(settings.reconcile_settings(self.root, uninstall=True))
        self.assertEqual(self.read(profile), {"statusLine": {}})

    def test_native_toggle_empty_slot_is_available_and_restored_after_cleanup(self):
        """Native toggles can initialize the slot without supplying a user command."""
        for container, enabled in ((False, True), (True, False)):
            with self.subTest(container=container):
                root = self.root / str(container)
                native = {"type": "", "command": "", "enabled": enabled}
                profile = self.write(paths.agy_settings_path(root), {"statusLine": native, "theme": "dark"})
                self.assertFalse(settings.reconcile_settings(root, statusline=False, container=container))
                report = []
                self.assertTrue(settings.reconcile_settings(root, statusline=True, container=container, report=report))
                self.assertFalse(report)
                installed = self.read(profile)
                self.assertEqual(installed["statusLine"], settings._STATUSLINE)
                installed["statusLine"]["enabled"] = False
                self.write(profile, installed)
                self.assertFalse(settings.reconcile_settings(root, statusline=True, container=container))
                self.assertFalse(self.read(profile)["statusLine"]["enabled"])
                self.assertEqual(settings.cleanup(root), [])
                self.assertEqual(self.read(profile), {"statusLine": native, "theme": "dark"})

    def test_native_toggle_without_stack_keeps_owned_visibility_and_original_slot(self):
        """The native rewrite keeps ownership and reapplying preserves either visibility choice."""
        initial = {"statusLine": {"type": "", "command": "", "enabled": True}, "theme": "dark"}
        marker = paths.agy_permissions_marker_path()
        config = Config()
        config.agents.agy.statusline = True
        for enabled in (True, False):
            for reapply in (True, False):
                with self.subTest(enabled=enabled, reapply=reapply):
                    profile = self.write(paths.agy_settings_path(), initial)
                    settings.reconcile_settings(self.root, statusline=True)
                    receipt = marker.read_bytes()
                    native = {**settings._STATUSLINE_COMMAND, "enabled": enabled}
                    self.write(profile, {**initial, "statusLine": native})
                    with mock.patch("agent_box.config.effective_config", return_value=config):
                        _, warnings, errors = settings.check_profile(self.root)
                    self.assertFalse(errors)
                    self.assertFalse(any("Custom Antigravity statusLine" in line for line in warnings))
                    self.assertEqual(any("Antigravity status line is hidden" in line for line in warnings), not enabled)
                    if reapply:
                        self.assertTrue(settings.reconcile_settings(self.root, statusline=True))
                        self.assertEqual(self.read(profile)["statusLine"], {**native, "stack_with_default": True})
                        self.assertEqual(marker.read_bytes(), receipt)
                    self.assertTrue(settings.reconcile_settings(self.root, statusline=False))
                    self.assertEqual(self.read(profile), initial)
                    self.assertFalse(marker.exists())

    def test_customized_agent_box_status_line_survives_disable_and_uninstall(self):
        """Keeping the command does not give agent-box ownership of the user's presentation settings."""
        for customization in ({"padding": 4}, {"enabled": False}, {"enabled": True}, {"stack_with_default": True}):
            with self.subTest(customization=customization):
                profile = self.write(paths.agy_settings_path(), {"statusLine": {
                    "type": "command", "command": "agent-box statusline", **customization,
                }})
                original = profile.read_bytes()
                for enabled in (True, False):
                    report = []
                    self.assertFalse(settings.reconcile_settings(self.root, statusline=enabled, report=report))
                    self.assertTrue(any("preserved custom Antigravity statusLine" in line for line in report))
                    self.assertEqual(profile.read_bytes(), original)
                report = []
                self.assertFalse(paths.agy_permissions_marker_path().exists())
                self.assertEqual(settings.cleanup(self.root, report=report), [])
                self.assertEqual(report, [])
                self.assertEqual(profile.read_bytes(), original)
                with mock.patch("agent_box.config.effective_config", return_value=Config()):
                    _, warnings, errors = settings.check_profile()
                self.assertFalse(errors)
                self.assertTrue(any("Custom Antigravity statusLine" in line for line in warnings))

    def test_skill_relocation_preserves_user_entries_and_drops_owned_sources(self):
        """Native default discovery needs no registration and user sources must outlive cleanup."""
        default = paths.DEFAULT_AGENTS_DIR / "skills"
        self.assertFalse(settings.reconcile_skills(self.root, default))
        self.assertFalse(paths.agy_skills_config_path().exists())
        user_path = self.root / "user"
        owned_path = self.root / "shared"
        original = {"entries": [{"path": str(user_path), "user": True}]}
        config = self.write(paths.agy_skills_config_path(), original)
        self.assertFalse(settings.reconcile_skills(self.root, user_path))
        self.assertTrue(settings.reconcile_skills(self.root, owned_path))
        self.assertIn({"path": str(owned_path)}, self.read(config)["entries"])
        self.assertTrue(settings.reconcile_skills(self.root, default))
        self.assertEqual(self.read(config), original)
        self.assertFalse(paths.agy_skills_marker_path().exists())

    def test_skill_refresh_and_cleanup_preserve_presence_of_empty_entries(self):
        """Default discovery and uninstall remove only the custom source registration."""
        default = paths.DEFAULT_AGENTS_DIR / "skills"
        for initial in ({}, {"entries": []}):
            for uninstall in (False, True):
                with self.subTest(initial=initial, uninstall=uninstall):
                    profile = self.write(paths.agy_skills_config_path(), initial)
                    marker = paths.agy_skills_marker_path()
                    self.assertTrue(settings.reconcile_skills(self.root, self.root / "shared"))
                    self.assertFalse(settings.reconcile_skills(self.root, self.root / "shared"))
                    self.assertTrue(settings.reconcile_skills(self.root, self.root / "moved"))
                    if uninstall:
                        self.assertEqual(settings.cleanup(self.root), [])
                    else:
                        self.assertTrue(settings.reconcile_skills(self.root, default))
                    self.assertEqual(self.read(profile), initial)
                    self.assertFalse(marker.exists())

    def test_user_edited_skill_entry_retires_only_ownership(self):
        """Editing an installed entry makes it survive cleanup with its new attributes."""
        profile = self.write(paths.agy_skills_config_path(), {"entries": []})
        settings.reconcile_skills(self.root, self.root / "shared")
        current = self.read(profile)
        current["entries"][0]["enabled"] = False
        self.write(profile, current)
        before = profile.read_bytes()
        self.assertFalse(settings.reconcile_skills(self.root, uninstall=True))
        self.assertEqual(profile.read_bytes(), before)
        self.assertFalse(paths.agy_skills_marker_path().exists())

    def test_hooks_preserve_customized_owned_name_and_other_groups(self):
        """Ownership requires the whole enabled named entry to match."""
        original = {"ordinary": {"enabled": True, "Stop": [{"type": "command", "command": "user"}]}}
        path = self.write(paths.agy_hooks_path(), original)
        self.assertTrue(settings.reconcile_hooks(self.root, notify=True))
        self.assertEqual(self.read(path)[settings.NOTIFY_KEY], settings.NOTIFY_HOOK)
        self.assertTrue(settings.reconcile_hooks(self.root, notify=False))
        self.assertEqual(self.read(path), original)
        custom = {**original, settings.NOTIFY_KEY: {**settings.NOTIFY_HOOK, "enabled": False}}
        self.write(path, custom)
        report = []
        self.assertFalse(settings.reconcile_hooks(self.root, notify=True, report=report))
        self.assertFalse(settings.reconcile_hooks(self.root, notify=False, report=report))
        self.assertIn("preserved custom", report[0])
        self.assertEqual(self.read(path), custom)

    def test_preexisting_exact_statusline_and_hooks_survive_refresh_and_cleanup(self):
        """Matching defaults do not establish ownership in host or workspace profiles."""
        for container in (False, True):
            with self.subTest(container=container):
                root = self.root / str(container)
                native = self.write(paths.agy_settings_path(root), {"statusLine": settings._STATUSLINE})
                hooks = self.write(paths.agy_hooks_path(root), {settings.NOTIFY_KEY: settings.NOTIFY_HOOK,
                                                               settings.HERDR_KEY: settings.herdr_hook_entry()})
                originals = native.read_bytes(), hooks.read_bytes()
                settings.reconcile_settings(root, statusline=True, workflow_permissions=True, container=container)
                settings.reconcile_hooks(root, notify=True, herdr_desktop=True)
                settings.reconcile_settings(root, statusline=False, workflow_permissions=False, container=container)
                self.assertEqual(settings.cleanup(root), [])
                self.assertEqual((native.read_bytes(), hooks.read_bytes()), originals)
                self.assertFalse(paths.agy_permissions_marker_path(root).exists())
                self.assertFalse(paths.agy_hooks_marker_path(root).exists())

    def test_interrupted_hook_publication_and_user_edits_keep_ownership_separate(self):
        """After a partial write, only the unedited owned hook is retired."""
        root = self.root / "workspace"
        current_write = settings.write_shared_text

        def interrupted(*args, **kwargs):
            current_write(*args, **kwargs)
            raise KeyboardInterrupt

        with mock.patch.object(settings, "write_shared_text", side_effect=interrupted), self.assertRaises(KeyboardInterrupt):
            settings.reconcile_hooks(root, notify=True)
        marker = paths.agy_hooks_marker_path(root)
        self.assertIn("pending", self.read(marker))
        settings.reconcile_hooks(root, herdr_desktop=True)
        path = paths.agy_hooks_path(root)
        data = self.read(path)
        data[settings.NOTIFY_KEY]["enabled"] = False
        self.write(path, data)
        self.assertEqual(settings.cleanup(root), [])
        self.assertEqual(self.read(path), {settings.NOTIFY_KEY: data[settings.NOTIFY_KEY]})
        self.assertFalse(marker.exists())

    def test_check_profile_reports_conflicts_without_rewriting_any_file(self):
        """Diagnostics expose integration conflicts and syntax errors without consuming credentials."""
        config = Config()
        config.agents.agy.statusline = True
        with mock.patch("agent_box.config.effective_config", return_value=config), \
                mock.patch.object(paths, "AGENTS_DIR", self.root.parents[0] / "custom"):
            profile, warnings, errors = settings.check_profile()
            self.assertEqual(profile, self.root)
            self.assertFalse(profile.exists())
            self.assertEqual(len(warnings), 1)
            self.assertFalse(errors)
            files = (
                self.write(paths.agy_settings_path(), {"statusLine": {"command": "user"}}),
                self.write(paths.agy_hooks_path(), {settings.NOTIFY_KEY: {"enabled": False}}),
                self.write(paths.agy_mcp_path(), {"mcpServers": {"agent_box_browser": {}, "agent_box_personal_browser": {}}}),
                self.write(paths.agy_skills_config_path(), {}),
            )
            files[3].write_text("{")
            before = [path.read_bytes() for path in files]
            _, warnings, errors = settings.check_profile()
            for expected in ("statusLine", "AGENT_BOX_AGENTS_DIR"):
                self.assertIn(expected, "\n".join(warnings))
            for expected in (settings.NOTIFY_KEY, "agent_box_browser", "agent_box_personal_browser", "skills.json"):
                self.assertIn(expected, "\n".join(errors))
            self.assertEqual([path.read_bytes() for path in files], before)

    def test_a_save_during_config_check_is_not_a_broken_profile(self):
        """Read the replacement without ever settling ownership in a diagnostic command."""
        from agent_box.errors import SharedFileConflict
        path = self.write(paths.agy_settings_path(), {})
        from itertools import chain, repeat
        with (mock.patch.object(settings, "read_shared_file", wraps=settings.read_shared_file,
                                side_effect=chain([SharedFileConflict("saving")], repeat(mock.DEFAULT))),
              mock.patch.object(config_module, "effective_config", return_value=Config()),
              mock.patch("time.sleep") as pause):
            self.assertEqual(settings.check_profile(self.root)[2], [])
        pause.assert_called_once()
        self.assertEqual(self.read(path), {})

    def test_check_accepts_only_a_zero_byte_mcp_placeholder(self):
        """Antigravity's placeholder is valid without a write. Other invalid files still need repair."""
        registry = paths.agy_mcp_path()
        registry.parent.mkdir(parents=True)
        registry.touch()
        before = registry.stat()
        with mock.patch("agent_box.config.effective_config", return_value=Config()), \
                mock.patch.object(paths, "AGENTS_DIR", paths.DEFAULT_AGENTS_DIR):
            self.assertEqual(settings.check_profile(), (self.root, [], []))
            self.assertEqual(registry.read_bytes(), b"")
            self.assertEqual(registry.stat().st_ctime_ns, before.st_ctime_ns)
            for path, contents in ((registry, b" \n"), (registry, b"{"), (paths.agy_hooks_path(), b"")):
                with self.subTest(path=path.name, contents=contents):
                    path.write_bytes(contents)
                    _, _, errors = settings.check_profile()
                    self.assertTrue(any(str(path) in error for error in errors))
                    self.assertEqual(path.read_bytes(), contents)
                    registry.write_bytes(b"")

    def test_check_diagnoses_interrupted_native_ownership_without_settling(self):
        """A known interrupted write can be retried, while a subsequent edit needs review."""
        cases = (
            (paths.agy_settings_path(), paths.agy_permissions_marker_path(),
             lambda: settings.reconcile_settings(self.root, workflow_permissions=True)),
            (paths.agy_hooks_path(), paths.agy_hooks_marker_path(),
             lambda: settings.reconcile_hooks(self.root, notify=True)),
            (paths.agy_skills_config_path(), paths.agy_skills_marker_path(),
             lambda: settings.reconcile_skills(self.root, self.root / "shared")),
        )
        self.enterContext(mock.patch("agent_box.config.effective_config", return_value=Config()))
        for path, marker, reconcile in cases:
            with self.subTest(path=path):
                self.write(path, {})
                with (mock.patch.object(settings, "write_shared_text", side_effect=KeyboardInterrupt),
                      self.assertRaises(KeyboardInterrupt)):
                    reconcile()
                before = marker.read_bytes()
                self.assertEqual(settings.check_profile()[2], [])
                self.assertEqual(marker.read_bytes(), before)
                self.write(path, {"mine": {"enabled": False}})
                intervening = path.read_bytes()
                _, _, errors = settings.check_profile()
                self.assertTrue(any("Interrupted Antigravity update" in error and str(marker) in error
                                    for error in errors), errors)
                self.assertEqual(path.read_bytes(), intervening)
                self.assertEqual(marker.read_bytes(), before)
                marker.unlink()

    def test_config_check_exit_status_distinguishes_advisories_from_conflicts(self):
        """Automation can rely on the CLI exit status even when a profile is customized."""
        config = Config()
        config.agents.agy.statusline = True
        profile = paths.agy_settings_path()
        self.write(profile, {"statusLine": {"command": "custom"}})
        with mock.patch("agent_box.config.effective_config", return_value=config):
            with contextlib.redirect_stdout(io.StringIO()) as out, contextlib.redirect_stderr(io.StringIO()) as err:
                cli.config_command(["check", "agy"])
            self.assertIn("no blocking", out.getvalue())
            self.assertIn("Custom Antigravity statusLine", err.getvalue())
            for path, payload, expected in (
                (profile, {"permissions": []}, "permissions"),
                (paths.agy_skills_config_path(), {"entries": False}, "entries"),
                (paths.agy_hooks_path(), {settings.NOTIFY_KEY: {"enabled": False}}, settings.NOTIFY_KEY),
                (paths.agy_mcp_path(), {"mcpServers": {"agent_box_browser": {}}}, "agent_box_browser"),
            ):
                with self.subTest(path=path):
                    self.write(path, payload)
                    with contextlib.redirect_stderr(io.StringIO()) as err, self.assertRaises(SystemExit) as exit_code:
                        cli.config_command(["check", "agy"])
                    self.assertEqual(exit_code.exception.code, 1)
                    self.assertIn(expected, err.getvalue())
                    path.unlink()

    def test_config_check_reports_active_managed_grants_for_an_old_host_workflow_directory(self):
        """Host diagnostics use the saved opt-in and current directory even in a rendered host session."""
        config = Config()
        config.agents.agy.workflow_permissions = True
        self.enterContext(mock.patch.object(config_module, "CONFIG_FILE", self.root.parent / "saved.json"))
        self.enterContext(mock.patch("agent_box.runtime.inside_box", return_value=False))
        config_module.save_config(config)
        user_permissions = {"allow": [f"read_file({self.workflow})"], "ask": ["command(custom)"]}
        profile = self.write(paths.agy_settings_path(), {"permissions": user_permissions})
        settings.reconcile_settings(self.root, workflow_permissions=True)
        marker = paths.agy_permissions_marker_path()
        before = profile.read_bytes(), marker.read_bytes()
        snapshot = self.write(self.root.parent / "snapshot.json", {"container": False})
        for environment in ({}, {"AGENT_BOX_RUNTIME_CONFIG": str(snapshot)}):
            with (self.subTest(environment=environment), mock.patch.dict(os.environ, environment),
                  contextlib.redirect_stdout(io.StringIO()) as out, contextlib.redirect_stderr(io.StringIO()) as err):
                cli.config_command(["check", "agy"])
                self.assertIn("no blocking", out.getvalue())
                with (mock.patch.object(paths, "WORKFLOW_STATE", self.workflow.with_name("new-workflow")),
                      self.assertRaises(SystemExit) as status):
                    cli.config_command(["check", "agy"])
                self.assertEqual(status.exception.code, 1)
                self.assertIn("exceed the saved host policy", err.getvalue())
                self.assertIn("agent-box config apply", err.getvalue())
                self.assertNotIn("agent-box config check agy", err.getvalue())
                self.assertEqual((profile.read_bytes(), marker.read_bytes()), before)

        profile = self.write(profile, {"permissions": user_permissions})
        original = profile.read_bytes()
        with (mock.patch.object(paths, "WORKFLOW_STATE", self.workflow.with_name("new-workflow")),
              contextlib.redirect_stdout(io.StringIO()) as out):
            cli.config_command(["check", "agy"])
        self.assertIn("no blocking", out.getvalue())
        self.assertEqual((profile.read_bytes(), marker.read_bytes()), (original, before[1]))

    def test_config_check_keeps_box_and_explicit_profile_diagnostics_local(self):
        """The same pathname can name boxed rules or a fixture beyond saved host policy."""
        settings.reconcile_settings(self.root, workflow_permissions=True)
        saved = self.write(self.root.parent / "saved.json", {})
        for inside_box, container, config_file in (
            (True, False, saved), (False, True, saved), (False, False, saved.with_name("missing.json")),
        ):
            snapshot = self.write(self.root.parent / "snapshot.json", {"container": container})
            with (self.subTest(inside_box=inside_box, container=container),
                  mock.patch.dict(os.environ, {"AGENT_BOX_RUNTIME_CONFIG": str(snapshot)}),
                  mock.patch.object(config_module, "CONFIG_FILE", config_file),
                  mock.patch.object(config_module, "load_config", side_effect=AssertionError("read saved host policy")),
                  mock.patch("agent_box.runtime.inside_box", return_value=inside_box),
                  contextlib.redirect_stdout(io.StringIO()) as out, contextlib.redirect_stderr(io.StringIO())):
                cli.config_command(["check", "agy"])
            self.assertIn("no blocking", out.getvalue())

        with (mock.patch.object(config_module, "effective_config", return_value=Config()),
              mock.patch.object(settings, "verify_workflow_permissions") as verify):
            self.assertEqual(settings.check_profile(self.root)[2], [])
        verify.assert_not_called()

    def test_workspace_setup_receipt_reads_and_cleanup_preserve_redirected_paths(self):
        """A receipt belonging to another profile cannot admit setup or be retired through a symlink."""
        other = self.root.with_name("other-profile")
        other.mkdir()
        original = other / settings.WORKSPACE_SETUP
        original.write_text("a" * 64 + "\n")
        self.root.symlink_to(other, target_is_directory=True)
        for operation in (settings.read_workspace_setup, settings.clear_workspace_setup):
            with self.assertRaisesRegex(AgentBoxError, "Redirected Antigravity directory"):
                operation(self.root)
        self.root.unlink()
        self.root.mkdir()
        receipt = self.root / settings.WORKSPACE_SETUP
        receipt.symlink_to(original)
        for operation in (settings.read_workspace_setup, settings.clear_workspace_setup):
            with self.assertRaisesRegex(ValueError, "non-regular settings file"):
                operation(self.root)
        self.assertEqual(receipt.readlink(), original)
        self.assertEqual(original.read_text(), "a" * 64 + "\n")
