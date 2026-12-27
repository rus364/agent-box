"""One integration writer preserves ownership for explicit and post-upgrade apply.

Low-level launches do not reapply settings. CLI package-update dispatch and its
once-only/retry guarantees are exercised by test_upgrades.
"""
import contextlib
import fcntl
import io
import json
import os
import shutil
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest import mock

from agent_box import agy, agy_bridge, agy_settings, atomicio, claude_settings, codex_settings, cli, config as config_module, delegation_grant, paths, runtime, upgrades
from agent_box.config import Config, TrackerConnection
from agent_box.config_menu import EditResult
from agent_box.errors import AgentBoxError, AgyRefreshError, FreehandRefreshError, HerdrApplyError, ProfileRefreshError, SharedFileConflict
from agent_box.workspace import Workspace


def _tree(root: Path):
    """Every file and symlink under root, for an exact before/after comparison."""
    entries = {}
    for path in sorted(root.rglob("*")):
        name = str(path.relative_to(root))
        if path.is_symlink():
            entries[name] = ("link", os.readlink(path))
        elif path.is_file():
            entries[name] = ("file", path.read_bytes())
    return entries


class ApplyConfigTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.claude = self.root / "home/.claude"
        self.shared = self.root / "home/.agents/skills"
        self.shipped = self.root / "shipped"
        self.state = self.root / "state"
        self.enterContext(mock.patch.object(paths, "CONTAINER_AGY_ROOT", self.root / "home/.gemini"))
        self.enterContext(mock.patch.object(paths, "FREEHAND_HOME", self.root / "home/.freehand"))
        self.enterContext(mock.patch.object(paths, "HOST_PRIVATE_STATE_ROOT", self.root / "host-private"))
        # Podman marks the test runner too. Box cases override this host fixture.
        self.enterContext(mock.patch.object(runtime, "inside_box", return_value=False))
        self.enterContext(mock.patch.object(runtime.host_podman, "mount_inspector", return_value=None))
        self.shared.mkdir(parents=True)
        (self.shipped / "ab-tracker/scripts").mkdir(parents=True)
        (self.shipped / "ab-tracker/SKILL.md").write_text("# vikunja\n")
        (self.shipped / "ab-setup").mkdir()
        (self.shipped / "ab-setup/SKILL.md").write_text("# setup\n")
        self.patches = mock.patch.multiple(
            runtime,
            CLAUDE_HOME=self.claude,
            CODEX_HOME=self.root / "home/.codex",
            CONFIG_ROOT=self.root / "config",
            XDG_CACHE_HOME=self.root / "cache",
            AGENT_SKILLS_DIR=self.shared,
            MANAGED_SKILLS_SOURCE=self.shipped,
            STATE_ROOT=self.state,
            NOTIFY_CREDENTIALS=self.state / "runtime/notify.json",
            TRACKER_RUNTIME_DIR=self.state / "runtime/tracker",
            BUILD_STATE=self.state / "build",
        )
        self.patches.start()
        self.addCleanup(self.patches.stop)
        for module, name, value in ((config_module, "CONFIG_FILE", self.root / "config.json"),
                                     (upgrades, "APPLIED_PACKAGE", self.root / "applied.json"),
                                     (upgrades, "PACKAGE_APPLY_LOCK", self.root / "apply.lock")):
            patcher = mock.patch.object(module, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def _enabled(self):
        config = Config()
        config.tracker.enabled = True
        config.tracker.connections["vikunja"] = TrackerConnection("https://tasks.example.com", "tk")
        return config

    def _fully_enabled(self):
        """A saved configuration whose apply leaves every kind of artifact behind."""
        config = self._enabled()
        config.host.notifications.enabled = True
        config.host.notifications.telegram_token = "123456:token"
        config.host.notifications.telegram_chat_id = "42"
        config.workflow.enabled = True
        config.workflow.worker.tiers["1"] = [{"provider": "codex", "model": "chosen-model", "effort": "medium", "speed": "inherit", "api_provider": ""}]
        return config

    @contextlib.contextmanager
    def editor_save(self, *targets, contents=None):
        """Replace each file once between stat and open, including reads through pinned directories."""
        pending = set(targets)
        lstat = Path.lstat

        def save(path, *args, **kwargs):
            observed = lstat(path, *args, **kwargs)
            if any(path.name == target.name for target in pending) and (resolved := path.resolve()) in pending:
                pending.remove(resolved)
                replacement = path.with_suffix(".save")
                replacement.write_bytes(path.read_bytes() if contents is None else contents)
                replacement.replace(path)
            return observed

        with (mock.patch.object(Path, "lstat", save), mock.patch.object(runtime, "warn") as warn, mock.patch("time.sleep")):
            yield warn
        self.assertFalse(pending)
        self.assertIn("trying again", str(warn.call_args_list))

    @contextlib.contextmanager
    def inspect_agy_box(self, workspace, *, running=True, current=True, mounts=()):
        container = {
            "Name": "fixture",
            "Id": "a" * 64, "State": {"Status": "running" if running else "exited", "Pid": os.getpid()},
            "Config": {"Labels": {
                runtime.WORKSPACE_CONTAINER_LABEL: "true",
                runtime.WORKSPACE_CONTAINER_WORKSPACE_LABEL: workspace.name,
                runtime.WORKSPACE_CONTAINER_SCHEMA_LABEL: runtime.WORKSPACE_CONTAINER_SCHEMA,
                runtime.WORKSPACE_RUNTIME_LABEL: runtime.runtime_bundle.identity(runtime.PACKAGE_ROOT) if current else "old",
            }},
            "Mounts": [{"Type": "bind", "Destination": str(paths.CONTAINER_AGY_ROOT),
                        "Source": str(workspace), "RW": True}, *mounts],
        }

        def podman(argv, **kwargs):
            if argv[2] == "ps":
                self.assertEqual(argv, ["/test/podman", "--remote=false", "ps", "--all", "--filter",
                                        f"label={runtime.WORKSPACE_CONTAINER_LABEL}=true", "--format", "{{.Names}}"])
                return runtime.subprocess.CompletedProcess(argv, 0, "fixture\n", "")
            self.assertEqual(argv, ["/test/podman", "--remote=false", "container", "inspect", "fixture"])
            return runtime.subprocess.CompletedProcess(argv, 0, json.dumps([container]), "")

        mounted = Path(f"/proc/{os.getpid()}/root") / paths.CONTAINER_AGY_ROOT.relative_to("/")
        samefile = os.path.samefile
        with (mock.patch.object(runtime.host_podman, "mount_inspector", return_value="/test/podman"),
              mock.patch.object(runtime.subprocess, "run", side_effect=podman),
              mock.patch.object(os.path, "samefile", side_effect=lambda source, target:
                                samefile(source, workspace if target == mounted else target))):
            yield container

    @staticmethod
    def workflow_bind(source, **overrides):
        return {"Type": "bind", "Destination": str(paths.CONTAINER_WORKFLOW_STATE),
                "Source": str(source), "RW": True, **overrides}

    @staticmethod
    def mounted_workflow(directory):
        inspected = Path(f"/proc/{os.getpid()}/root") / paths.CONTAINER_WORKFLOW_STATE.relative_to("/")
        samefile = os.path.samefile

        def compare(source, target):
            return samefile(source, directory if target == inspected else target)

        return mock.patch.object(os.path, "samefile", side_effect=compare)

    def test_apply_updates_host_and_current_workspace_antigravity_policy(self):
        """A package refresh reconciles settings using each verified environment's workflow state path."""
        config = self._fully_enabled()
        config.agents.agy.workflow_permissions = True
        config.agents.agy.statusline = True
        workspace = paths.agy_state_root(self.state, "0123456789abcdef")
        workspace.mkdir(parents=True)
        source = self.state / "workflow"
        source.mkdir(parents=True)
        with (mock.patch.object(paths, "WORKFLOW_STATE", source),
              self.mounted_workflow(source),
              self.inspect_agy_box(workspace, mounts=[self.workflow_bind(source)])):
            runtime.apply_config(config)
        for profile, workflow in ((paths.CONTAINER_AGY_ROOT, source),
                                  (workspace, paths.CONTAINER_WORKFLOW_STATE)):
            native = json.loads(paths.agy_settings_path(profile).read_text())
            self.assertIn(f"read_file({workflow})", native["permissions"]["allow"])
            self.assertIn(f"write_file({workflow})", native["permissions"]["allow"])
            self.assertEqual(native["statusLine"]["command"], "agent-box statusline")
            self.assertIn(agy_settings.NOTIFY_KEY, json.loads(paths.agy_hooks_path(profile).read_text()))

    def test_workspace_apply_and_fast_setup_remove_stale_workflow_file_permissions(self):
        """An unchanged receipt or inspect source cannot preserve grants after the directory changes."""
        config = self._fully_enabled()
        config.agents.agy.workflow_permissions = config.agents.agy.statusline = True
        config_module.save_config(config)
        checkout = self.root / "checkout"
        state = runtime.workspace_runtime_state(Workspace(checkout, checkout))
        profile = paths.agy_state_root(self.state, state.root.name)
        settings = paths.agy_settings_path(profile)
        source, replacement = self.state / "workflow-a", self.state / "workflow-b"
        destination = paths.CONTAINER_WORKFLOW_STATE
        for directory in (settings.parent, source, replacement):
            directory.mkdir(parents=True)
        pinned = os.open(source, os.O_PATH | os.O_DIRECTORY)
        self.addCleanup(os.close, pinned)
        user_rule = f"read_file({destination})"
        settings.write_text(json.dumps({"permissions": {"allow": [user_rule]}}))
        owned_file_rule = f"write_file({destination})"

        def allowed():
            return json.loads(settings.read_text())["permissions"]["allow"]

        def prepare():
            return runtime.prepare_agy_box_profile(spec)

        @contextlib.contextmanager
        def replace_source():
            old = source.rename(source.with_name("workflow-old"))
            source.mkdir()
            try:
                yield
            finally:
                source.rmdir()
                old.rename(source)

        with (self.inspect_agy_box(profile, mounts=[self.workflow_bind(source)]) as container,
              self.mounted_workflow(Path(f"/proc/self/fd/{pinned}")),
              mock.patch.object(runtime, "inspect_workspace_container", return_value=container),
              mock.patch.object(upgrades, "in_session", return_value=False)):
            spec = runtime.WorkspaceContainerSpec(
                name="fixture", workspace_id=state.root.name, admitted_id=container["Id"], check_agy=True,
                base_config_hash="", extra_mounts_hash="", mounts_explicit=False, create_argv=[],
                creation_config=config, runtime_state=state,
            )
            for reconcile in (lambda: runtime.apply_config(config), upgrades.reconcile, prepare):
                for selected, change in ((replacement, contextlib.nullcontext()), (source, replace_source())):
                    with self.subTest(reconcile=reconcile, same_path=selected == source):
                        with mock.patch.object(paths, "WORKFLOW_STATE", source):
                            runtime.apply_config(config)
                        self.assertIn(owned_file_rule, allowed())
                        upgrades.forget()
                        with mock.patch.object(paths, "WORKFLOW_STATE", selected), change:
                            self.assertTrue(any("Stop and relaunch" in line for line in reconcile()))
                            self.assertNotIn(owned_file_rule, allowed())
                            self.assertNotIn(f"write_file({replacement})", allowed())
                            self.assertIn(user_rule, allowed())
                            self.assertIn("command(agent-box workflow)", allowed())
                            self.assertIn("statusLine", json.loads(settings.read_text()))
                            prepare()
                            self.assertNotIn(owned_file_rule, allowed())

            with mock.patch.object(paths, "WORKFLOW_STATE", source):
                runtime.apply_config(config)
                with mock.patch.dict(container["State"], {"Pid": None}):
                    with self.assertRaisesRegex(AgentBoxError, "Stop and relaunch"):
                        prepare()
                    self.assertIn(owned_file_rule, allowed())
                with self.mounted_workflow(self.root / "inaccessible"):
                    self.assertTrue(any("Stop and relaunch" in line for line in prepare()))
                    self.assertNotIn(owned_file_rule, allowed())

            with mock.patch.object(paths, "WORKFLOW_STATE", replacement), self.mounted_workflow(replacement):
                container["Mounts"][-1] = self.workflow_bind(replacement)
                prepare()
                self.assertNotIn(owned_file_rule, allowed())
                runtime.apply_config(config)
                self.assertIn(owned_file_rule, allowed())
                with mock.patch.object(runtime.host_podman, "mount_inspector", return_value=None):
                    with self.assertRaisesRegex(AgentBoxError, "Cannot verify Antigravity workspace profiles"):
                        runtime.apply_config(config)
                self.assertIn(owned_file_rule, allowed())
                self.assertIn("command(agent-box workflow)", allowed())
                prepare()
                self.assertIn(owned_file_rule, allowed())
                config.agents.agy.workflow_permissions = False
                config_module.save_config(config)
                prepare()
                self.assertEqual(allowed(), [user_rule])

    def test_ready_box_preserves_individually_removed_workflow_permissions_until_apply(self):
        """Ready admission drops ownership of revoked grants while keeping the native settings intact."""
        config = self._fully_enabled()
        config.agents.agy.workflow_permissions = True
        config_module.save_config(config)
        state = runtime.workspace_runtime_state(Workspace(self.root, self.root))
        profile = paths.agy_state_root(self.state, state.root.name)
        settings = paths.agy_settings_path(profile)
        receipt = paths.agy_permissions_marker_path(profile)
        source = self.state / "workflow"
        profile.mkdir(parents=True)
        source.mkdir(parents=True)
        removed = {"command(git fetch)", f"write_file({paths.CONTAINER_WORKFLOW_STATE})"}
        with (self.inspect_agy_box(profile, mounts=[self.workflow_bind(source)]) as container,
              self.mounted_workflow(source), mock.patch.object(paths, "WORKFLOW_STATE", source),
              mock.patch.object(runtime, "inspect_workspace_container", return_value=container)):
            spec = runtime.WorkspaceContainerSpec(
                "fixture", state.root.name, "", "", False, [], config, state, admitted_id=container["Id"],
                setup_agy=True, requires_agy_profile=True, agy_conversation=True,
            )
            runtime.prepare_agy_box_profile(spec)
            data = json.loads(settings.read_text())
            allowed = data["permissions"]["allow"]
            self.assertLessEqual(removed, set(allowed))
            data["permissions"]["allow"] = [rule for rule in allowed if rule not in removed]
            settings.write_text(json.dumps(data))
            expected_tree = _tree(profile)
            original_receipt = json.loads(receipt.read_text())
            self.assertLessEqual(removed, set(original_receipt["added"]))
            edited_at = settings.stat().st_ctime_ns
            self.assertEqual(runtime.prepare_agy_box_profile(spec), [])
            self.assertEqual(json.loads(receipt.read_text()), {
                "added": [rule for rule in original_receipt["added"] if rule not in removed],
            })
            expected_tree[str(receipt.relative_to(profile))] = ("file", receipt.read_bytes())
            self.assertEqual(_tree(profile), expected_tree)
            self.assertEqual(settings.stat().st_ctime_ns, edited_at)
            receipt_updated_at = receipt.stat().st_ctime_ns
            for launch in (spec, replace(spec, requires_agy_profile=False, agy_conversation=False)):
                self.assertEqual(runtime.prepare_agy_box_profile(launch), [])
                self.assertEqual(_tree(profile), expected_tree)
                self.assertEqual(settings.stat().st_ctime_ns, edited_at)
                self.assertEqual(receipt.stat().st_ctime_ns, receipt_updated_at)
            runtime.apply_config(config)
            self.assertEqual(set(json.loads(settings.read_text())["permissions"]["allow"]), set(allowed))

    def test_nonwriting_box_conversations_verify_active_workflow_grants(self):
        """Rendered host launches refuse stale grants without editing the private profile."""
        saved = Config()
        saved.agents.agy.workflow_permissions = True
        config_module.save_config(saved)
        checkout = self.root / "checkout"
        state = runtime.workspace_runtime_state(Workspace(checkout, checkout))
        profile = paths.agy_state_root(self.state, state.root.name)
        source, replacement = self.state / "workflow", self.state / "replacement"
        settings = paths.agy_settings_path(profile)
        for directory in (settings.parent, source, replacement):
            directory.mkdir(parents=True)
        user_rule = f"read_file({paths.CONTAINER_WORKFLOW_STATE})"
        settings.write_text(json.dumps({"permissions": {"allow": [user_rule]}}))
        with (self.inspect_agy_box(profile, mounts=[self.workflow_bind(source)]) as container,
              self.mounted_workflow(source), mock.patch.object(paths, "WORKFLOW_STATE", source),
              mock.patch.object(runtime, "inspect_workspace_container", return_value=container),
              mock.patch.object(runtime, "apply_config") as apply):
            spec = runtime.WorkspaceContainerSpec(
                "fixture", state.root.name, "", "", False, [], saved, state, admitted_id=container["Id"],
                setup_agy=True, requires_agy_profile=True, agy_conversation=True,
            )
            agy_settings.reconcile_settings(profile, workflow_permissions=True, statusline=True,
                                            container=True, workflow_box=container)
            before = _tree(profile)
            with self.editor_save(settings):
                self.assertEqual(runtime.prepare_agy_box_profile(spec, reconcile=False), [])
            with self.mounted_workflow(replacement):
                with self.assertRaisesRegex(AgentBoxError, "Cannot verify a writable Antigravity workflow bind"):
                    runtime.prepare_agy_box_profile(spec, reconcile=False)

            config_module.save_config(Config())
            with self.assertRaisesRegex(AgentBoxError, "exceed the saved host policy"):
                runtime.prepare_agy_box_profile(spec, reconcile=False)
            with mock.patch.dict(os.environ, {"AGENT_BOX_RUNTIME_CONFIG": str(self.root / "snapshot.json")}):
                with self.assertRaisesRegex(AgentBoxError, "exceed the saved host policy"):
                    runtime.prepare_agy_box_profile(spec)
                self.assertEqual(runtime.prepare_agy_box_profile(replace(spec, agy_conversation=False)), [])
                self.assertEqual(runtime.prepare_agy_box_profile(replace(spec, requires_agy_profile=False)), [])
                with mock.patch.object(runtime, "inside_box", return_value=True):
                    self.assertEqual(runtime.prepare_agy_box_profile(spec), [])
            self.assertEqual(_tree(profile), before)

            agy_settings.reconcile_settings(profile, workflow_permissions=False, statusline=True)
            self.assertEqual(json.loads(settings.read_text())["permissions"]["allow"], [user_rule])
            before = _tree(profile)
            with mock.patch.object(config_module, "load_config") as load:
                self.assertEqual(runtime.prepare_agy_box_profile(spec, reconcile=False), [])
                load.assert_not_called()
            self.assertEqual(_tree(profile), before)
            apply.assert_not_called()

    def test_workspace_workflow_permissions_require_one_exact_writable_bind(self):
        """An absent, read-only, redirected or obscured mount leaves command permissions available."""
        config = self._fully_enabled()
        config.agents.agy.workflow_permissions = True
        profile = paths.agy_state_root(self.state, "0123456789abcdef")
        profile.mkdir(parents=True)
        source = self.state / "workflow"
        source.mkdir(parents=True)
        alias = source.with_name("alias")
        alias.symlink_to(source)
        destination = paths.CONTAINER_WORKFLOW_STATE
        mount = self.workflow_bind(source)
        for mounts in (
                [], [self.workflow_bind(source, RW=False)], [self.workflow_bind(source, Type="volume")],
                [self.workflow_bind(alias)], [mount, mount],
                [mount, self.workflow_bind(source, Destination=str(destination.parent))],
                [mount, self.workflow_bind(source, Destination=str(destination / "texts"), Type="tmpfs")]):
            with (self.subTest(mounts=mounts), mock.patch.object(paths, "WORKFLOW_STATE", source),
                  self.inspect_agy_box(profile, mounts=mounts)):
                report = runtime.apply_config(config)
                settings = json.loads(paths.agy_settings_path(profile).read_text())
                allowed = settings["permissions"]["allow"]
                self.assertFalse(any(rule.startswith(("read_file(", "write_file(")) for rule in allowed))
                self.assertIn("command(agent-box tracker)", allowed)
                self.assertTrue(any("Stop and relaunch" in line for line in report))

    def test_stale_skills_bind_keeps_verified_profile_revocations_and_retry_available(self):
        """Replacing the skills bind must not prolong revoked settings in a verified private profile."""
        saved = self._fully_enabled()
        saved.host.herdr_desktop = True
        saved.agents.agy.workflow_permissions = saved.agents.agy.statusline = True
        state = runtime.workspace_runtime_state(Workspace(self.root, self.root))
        profile = paths.agy_state_root(self.state, state.root.name)
        marker = profile / agy_settings.WORKSPACE_SETUP
        settings = paths.agy_settings_path(profile)
        hooks = paths.agy_hooks_path(profile)
        skills_config = paths.agy_skills_config_path(profile)
        agents = self.root / "mounted-agents"
        skills = agents / "skills"
        workflow = self.state / "workflow"
        changed_workflow = self.state / "other-workflow"
        for directory in (settings.parent, hooks.parent, skills, workflow, changed_workflow):
            directory.mkdir(parents=True)
        user_settings = {"permissions": {"allow": ["command(custom)"]}}
        user_hooks = {"mine": {"enabled": False}}
        user_skills = {"entries": [{"path": str(self.root / "mine")}]}
        settings.write_text(json.dumps(user_settings))
        hooks.write_text(json.dumps(user_hooks))
        skills_config.write_text(json.dumps(user_skills))
        skills_mount = {"Type": "bind", "Destination": str(agents), "Source": str(agents), "RW": False}
        moved = agents.with_name("old-agents")
        mounted = Path(f"/proc/{os.getpid()}/root") / agents.relative_to("/")
        diagnostic = "Cannot verify Antigravity's mounted skills.*different directory"
        with (self.inspect_agy_box(profile, mounts=[skills_mount, self.workflow_bind(workflow)]) as container,
              self.mounted_workflow(workflow),
              mock.patch.object(paths, "WORKFLOW_STATE", workflow),
              mock.patch.object(runtime, "CONFIG_ROOT", self.root / "config"),
              mock.patch.object(runtime, "inspect_workspace_container", return_value=container),
              mock.patch.object(upgrades, "in_session", return_value=False)):
            samefile = os.path.samefile
            container["Config"]["Env"] = [f"AGENT_BOX_AGENTS_DIR={agents}"]
            spec = runtime.WorkspaceContainerSpec(
                "fixture", state.root.name, "", "", False, [], saved, state,
                admitted_id=container["Id"], requires_agy_profile=True,
            )

            def refresh_package():
                upgrades.forget()
                upgrades.reconcile()

            for caller, apply in (
                ("config apply", cli.config_apply),
                ("package refresh", refresh_package),
                ("ordinary admission", lambda: runtime.prepare_agy_box_profile(spec)),
                ("another provider", lambda: runtime.prepare_agy_box_profile(replace(spec, requires_agy_profile=False))),
            ):
                with self.subTest(caller=caller):
                    config_module.save_config(saved)
                    upgrades.reconcile(force=True)
                    runtime.herdr.reconcile_agy_hooks(True, profile)
                    self.assertEqual(marker.read_text(), f'{container["Id"]}\n')
                    self.assertIn("statusLine", json.loads(settings.read_text()))
                    self.assertIn(f"write_file({paths.CONTAINER_WORKFLOW_STATE})", settings.read_text())
                    self.assertIn(agy_settings.NOTIFY_KEY, hooks.read_text())
                    self.assertIn(agy_settings.HERDR_KEY, hooks.read_text())
                    self.assertIn({"path": str(skills)}, json.loads(skills_config.read_text())["entries"])
                    skills_config.write_text(json.dumps(user_skills))
                    ordinary = caller in ("ordinary admission", "another provider")
                    if ordinary:
                        manually_edited = json.loads(settings.read_text())
                        manually_edited["permissions"]["allow"].remove("command(git fetch)")
                        settings.write_text(json.dumps(manually_edited))

                    revoked = Config()
                    revoked.host.herdr_desktop = False
                    agents.rename(moved)
                    agents.mkdir()
                    try:
                        with (mock.patch.object(os.path, "samefile", side_effect=lambda source, target:
                                               samefile(source, moved if target == mounted else target)),
                              mock.patch.object(paths, "WORKFLOW_STATE", changed_workflow)):
                            for workflow_permissions in (True, False):
                                revoked.agents.agy.workflow_permissions = workflow_permissions
                                config_module.save_config(revoked)
                                if caller == "another provider":
                                    self.assertRegex("\n".join(apply()), diagnostic)
                                else:
                                    with self.assertRaisesRegex(AgentBoxError, diagnostic):
                                        apply()
                                native = json.loads(settings.read_text())
                                if workflow_permissions:
                                    self.assertNotIn("statusLine", native)
                                    allowed = native["permissions"]["allow"]
                                    self.assertIn("command(custom)", allowed)
                                    self.assertIn("command(agent-box workflow)", allowed)
                                    self.assertEqual("command(git fetch)" in allowed, not ordinary)
                                    self.assertFalse(any(rule.startswith(("read_file(", "write_file("))
                                                         for rule in allowed))
                                else:
                                    self.assertEqual(native, user_settings)
                                self.assertEqual(json.loads(hooks.read_text()), user_hooks)
                                self.assertEqual(json.loads(skills_config.read_text()), user_skills)
                                self.assertEqual(marker.read_text(), f'{container["Id"]}\n')
                                if caller == "package refresh":
                                    self.assertFalse(upgrades.APPLIED_PACKAGE.exists())
                    finally:
                        agents.rmdir()
                        moved.rename(agents)

                    runtime.prepare_agy_box_profile(spec)
                    self.assertEqual(marker.read_text(), f'{container["Id"]}\n')
                    self.assertEqual(json.loads(skills_config.read_text()), user_skills)
                    runtime.apply_config(revoked)
                    self.assertEqual(json.loads(skills_config.read_text()),
                                     {"entries": [*user_skills["entries"], {"path": str(skills)}]})
                    self.assertEqual(json.loads(settings.read_text()), user_settings)
                    self.assertEqual(json.loads(hooks.read_text()), user_hooks)

    def test_replaced_antigravity_profile_requires_relaunch_before_apply_or_launch(self):
        """A stale private bind cannot receive grants or revocations through its replacement path."""
        saved = self._fully_enabled()
        saved.agents.agy.statusline = True
        config_module.save_config(saved)
        state = runtime.workspace_runtime_state(Workspace(self.root, self.root))
        root = paths.agy_state_root(self.state, state.root.name)
        marker = root / agy_settings.WORKSPACE_SETUP
        root.mkdir(parents=True)
        mounted = Path(f"/proc/{os.getpid()}/root") / paths.CONTAINER_AGY_ROOT.relative_to("/")
        samefile = os.path.samefile
        with (self.inspect_agy_box(root) as container,
              mock.patch.object(runtime, "inspect_workspace_container", return_value=container),
              mock.patch.object(upgrades, "in_session", return_value=False)):
            upgrades.reconcile()
            self.assertEqual(marker.read_text(), f'{container["Id"]}\n')
            applied = upgrades.APPLIED_PACKAGE.read_bytes()
            before = _tree(root)
            old = root.rename(root.with_name("old"))
            with mock.patch.object(os.path, "samefile", side_effect=lambda source, target:
                                   samefile(source, old if target == mounted else target)):
                revoked = Config()
                revoked.host.herdr_desktop = False
                config_module.save_config(revoked)
                spec = runtime.WorkspaceContainerSpec(
                    "fixture", state.root.name, "", "", False, [], revoked, state,
                    admitted_id=container["Id"], requires_agy_profile=True,
                )
                with self.assertRaisesRegex(AgentBoxError, "Stop and relaunch"):
                    upgrades.reconcile(force=True)
                self.assertFalse(root.exists())
                root.mkdir()
                (root / "user-file").write_text("replacement")
                runtime.mark_agy_box_setup(root, "b" * 64)
                replacement = _tree(root)
                for case, change in (
                    ("replacement", contextlib.nullcontext()),
                    ("unavailable PID", mock.patch.dict(container["State"], {"Pid": None})),
                    ("different source", mock.patch.dict(container["Mounts"][0], {"Source": str(old)})),
                ):
                    with self.subTest(case=case), change:
                        with self.assertRaisesRegex(AgentBoxError, "Stop and relaunch"):
                            upgrades.reconcile(force=True)
                        for reconcile in (True, False):
                            with self.assertRaisesRegex(AgentBoxError, "Stop and relaunch"):
                                runtime.prepare_agy_box_profile(spec, reconcile=reconcile)
                        unrelated = runtime.prepare_agy_box_profile(replace(spec, requires_agy_profile=False))
                        self.assertTrue(any("Stop and relaunch" in line for line in unrelated))
                        self.assertEqual(_tree(root), replacement)
                        self.assertEqual(_tree(old), before)
                        self.assertEqual(upgrades.APPLIED_PACKAGE.read_bytes(), applied)
                with self.assertRaisesRegex(AgentBoxError, "Stop and relaunch"):
                    runtime.apply_config(revoked, desktop_only=True)
                app_dir = self.root / "herdr-app"
                app_dir.mkdir()
                programs_path = paths.herdr_programs(app_dir)
                with (mock.patch.object(runtime, "CONFIG_ROOT", self.root / "config"),
                      mock.patch.dict(os.environ, {"HERDR_APP_HOME": str(app_dir)}),
                      mock.patch.object(runtime, "interactive_terminal", return_value=True),
                      mock.patch.object(runtime.herdr, "terminal", return_value=True),
                      mock.patch.object(runtime.herdr, "terminal_created", return_value=123),
                      mock.patch.object(runtime, "warn") as warning):
                    config_module.save_config(saved)
                    with runtime.herdr.publisher_environment():
                        self.assertEqual(runtime.desktop_launch(saved, "codex", []), 123)
                    self.assertIn("Stop and relaunch", warning.call_args.args[0])
                    menu = json.loads(programs_path.read_text())
                    codex_key = next(key for key in menu["programs"] if "codex" in key)
                    registration = runtime.herdr.activation_marker(runtime.CODEX_HOME, runtime.CLAUDE_HOME)
                    self.assertTrue(runtime.herdr.profile_ready(registration, runtime.CODEX_HOME, runtime.CLAUDE_HOME))
                    for refresh in (lambda: runtime.apply_config(saved, desktop_only=True), cli.config_apply,
                                    upgrades.reconcile):
                        with self.subTest(refresh=refresh):
                            programs = json.loads(programs_path.read_text())
                            del programs["programs"][codex_key]
                            programs_path.write_text(json.dumps(programs))
                            upgrades.forget()
                            with self.assertRaisesRegex(AgentBoxError, "Stop and relaunch"):
                                refresh()
                            self.assertEqual(json.loads(programs_path.read_text()), menu)
                            self.assertFalse(upgrades.APPLIED_PACKAGE.exists())
                self.assertEqual(_tree(root), replacement)
                self.assertEqual(_tree(old), before)

    def test_apply_defers_new_workspace_settings_and_hooks_until_current_admission(self):
        """An inspected old runtime or stopped box can revoke owned grants without acquiring new ones."""
        config = self._fully_enabled()
        config.agents.agy.statusline = True
        config_module.save_config(config)
        settings = {"permissions": {"allow": ["command(custom)"]}}
        hooks = {"mine": {"enabled": False}}
        source = self.state / "workflow"
        source.mkdir(parents=True)
        self.enterContext(mock.patch.object(paths, "WORKFLOW_STATE", source))
        for index, inspection in enumerate(({"current": False}, {"running": False})):
            with self.subTest(inspection=inspection):
                checkout = self.root / str(index)
                state = runtime.workspace_runtime_state(Workspace(checkout, checkout))
                workspace_id = state.root.name
                root = paths.agy_state_root(self.state, workspace_id)
                for path, data in ((paths.agy_settings_path(root), settings), (paths.agy_hooks_path(root), hooks)):
                    path.parent.mkdir(parents=True, exist_ok=True)
                    path.write_text(json.dumps(data))
                with (self.inspect_agy_box(root, mounts=[self.workflow_bind(source)]) as initial,
                      self.mounted_workflow(source)):
                    agy_settings.reconcile_settings(root, workflow_permissions=True, container=True,
                                                    workflow_box=initial)
                marker = root / agy_settings.WORKSPACE_SETUP
                runtime.mark_agy_box_setup(root, "a" * 64)
                with (self.inspect_agy_box(root, **inspection),
                      mock.patch.object(runtime.herdr, "remembered_registrations", return_value={self.root: ()}),
                      mock.patch.object(runtime.herdr, "refresh_registrations", return_value=[])):
                    runtime.apply_config(config, desktop_only=True)
                    self.assertEqual(json.loads(paths.agy_hooks_path(root).read_text()), hooks)
                    runtime.mark_agy_box_setup(root, "a" * 64)
                    upgrades.reconcile(force=True)
                self.assertEqual(json.loads(paths.agy_hooks_path(root).read_text()), hooks)
                self.assertEqual(json.loads(paths.agy_settings_path(root).read_text()), settings)
                self.assertFalse(marker.exists())

                with (self.inspect_agy_box(root) as container,
                      mock.patch.object(runtime, "inspect_workspace_container", return_value=container),
                      mock.patch.object(upgrades, "in_session", return_value=False),
                      mock.patch.object(runtime.herdr, "remembered_registrations", return_value={self.root: ()})):
                    spec = runtime.WorkspaceContainerSpec(
                        name="fixture", workspace_id=workspace_id, admitted_id=container["Id"],
                        base_config_hash="", extra_mounts_hash="", mounts_explicit=False, create_argv=[],
                        creation_config=config, runtime_state=state,
                    )
                    runtime.prepare_agy_box_profile(spec)
                self.assertEqual(marker.read_text(), f'{container["Id"]}\n')
                self.assertIn("statusLine", json.loads(paths.agy_settings_path(root).read_text()))
                installed_hooks = json.loads(paths.agy_hooks_path(root).read_text())
                self.assertIn(agy_settings.NOTIFY_KEY, installed_hooks)
                self.assertIn(agy_settings.HERDR_KEY, installed_hooks)
                self.assertEqual(installed_hooks["mine"], hooks["mine"])

    def test_unverified_podman_inventory_preserves_antigravity_profiles_until_retry(self):
        """Failed inventory cannot authorize revocations, browser cleanup or receipt changes."""
        root = paths.agy_state_root(self.state, "0123456789abcdef")
        settings = paths.agy_settings_path(root)
        settings.parent.mkdir(parents=True)
        settings.write_text('{"custom": true}')
        agy_settings.reconcile_settings(root, statusline=True, container=True)
        agy_settings.reconcile_hooks(root, notify=True)
        runtime.herdr.reconcile_agy_hooks(True, root)
        receipt = root / agy_settings.WORKSPACE_SETUP
        runtime.mark_agy_box_setup(root, "a" * 64)
        registry = paths.agy_mcp_path(root)
        registry.write_text('{"mcpServers": {"mine": {"command": "/mine"}}}')
        (registry.parent / agy_bridge.LOCK).touch()
        agy_bridge.reconcile_servers(root, (runtime.BROWSER_MCP_SERVER_NAME,), False)
        original = root.rename(root.with_name("original"))
        shutil.copytree(original, root, symlinks=True)
        before_original = _tree(original)
        before_replacement = _tree(root)

        saved = self._fully_enabled()
        saved.host.notifications.enabled = saved.host.herdr_desktop = False
        config_module.save_config(saved)
        upgrades.APPLIED_PACKAGE.write_text('{"package": "previous"}')
        previous = upgrades.APPLIED_PACKAGE.read_bytes()
        with self.inspect_agy_box(root) as container:
            inspected = json.dumps([container])

        listed = (0, "fixture\n", "")
        timed_out = runtime.subprocess.TimeoutExpired("podman", 5)
        for case, executable, listing, inspection in (
            ("unavailable", None, None, None),
            ("cannot start", "/test/podman", FileNotFoundError("podman"), None),
            ("failed listing", "/test/podman", (125, "", "cannot read container storage"), None),
            ("listing timeout", "/test/podman", timed_out, None),
            ("inspect timeout", "/test/podman", listed, timed_out),
            ("inspect failed with output", "/test/podman", listed, (1, inspected, "inspect failed")),
            ("invalid JSON", "/test/podman", listed, (0, "{", "")),
            ("missing container", "/test/podman", listed, (0, "[]", "")),
            ("wrong container", "/test/podman", listed, (0, json.dumps([dict(container, Name="other")]), "")),
            ("missing mounts", "/test/podman", listed, (0, json.dumps([
                {key: value for key, value in container.items() if key != "Mounts"}]), "")),
            ("malformed mount", "/test/podman", listed, (0, json.dumps([dict(container, Mounts=[None])]), "")),
        ):
            def run(argv, **kwargs):
                response = listing if argv[2] == "ps" else inspection
                if isinstance(response, Exception):
                    raise response
                return runtime.subprocess.CompletedProcess(argv, *response)

            with (self.subTest(case=case),
                  mock.patch.object(runtime.host_podman, "mount_inspector", return_value=executable),
                  mock.patch.object(runtime.subprocess, "run", side_effect=run),
                  contextlib.redirect_stderr(io.StringIO()) as log):
                upgrades.before_launch()
                self.assertIn("Antigravity configuration refresh pending", log.getvalue())
                self.assertIn("Restore access to local Podman", log.getvalue())
                self.assertIn("agent-box config apply", log.getvalue())
                with self.assertRaisesRegex(AgentBoxError, "Cannot verify Antigravity workspace profiles"):
                    cli.config_apply()
                self.assertEqual(upgrades.APPLIED_PACKAGE.read_bytes(), previous)
                self.assertEqual(_tree(root), before_replacement)
                self.assertEqual(_tree(original), before_original)

        self.assertTrue((runtime.CODEX_HOME / "agents/ab-worker-1.toml").is_file())
        with (mock.patch.object(runtime.host_podman, "mount_inspector", return_value="/test/podman"),
              mock.patch.object(runtime.subprocess, "run", return_value=runtime.subprocess.CompletedProcess(
                  [], 0, "", "")) as podman,
              contextlib.redirect_stderr(io.StringIO()) as log):
            upgrades.before_launch()
        podman.assert_called_once()
        self.assertEqual(podman.call_args.args[0][2], "ps")
        self.assertIn("applied updated agent-box package", log.getvalue())
        self.assertNotEqual(upgrades.APPLIED_PACKAGE.read_bytes(), previous)
        self.assertEqual(json.loads(settings.read_text()), {"custom": True})
        self.assertFalse(receipt.exists())
        self.assertFalse(agy_bridge.pending_registration(registry).exists())
        self.assertEqual(json.loads(registry.read_text()), {"mcpServers": {"mine": {"command": "/mine"}}})
        self.assertEqual(_tree(original), before_original)

    def test_first_herdr_registration_completes_when_workspace_inventory_is_unverified(self):
        """Podman failure preserves workspace receipts and still installs the independently usable menu."""
        root = paths.agy_state_root(self.state, "0123456789abcdef")
        root.mkdir(parents=True)
        runtime.mark_agy_box_setup(root, "a" * 64)
        before = _tree(root)
        saved = Config()
        config_module.save_config(saved)
        app_dir = self.root / "herdr-app"
        app_dir.mkdir()
        with (mock.patch.dict(os.environ, {"HERDR_APP_HOME": str(app_dir)}),
              mock.patch.object(runtime, "interactive_terminal", return_value=True),
              mock.patch.object(runtime.herdr, "terminal", return_value=True),
              mock.patch.object(runtime.herdr, "terminal_created", return_value=123),
              mock.patch.object(runtime, "warn") as warning):
            with runtime.herdr.publisher_environment():
                self.assertEqual(runtime.desktop_launch(saved, "codex", []), 123)
            self.assertIn("agent-box config apply", warning.call_args.args[0])
            self.assertIn("Podman is unavailable", warning.call_args.args[0])
            marker = runtime.herdr.activation_marker(runtime.CODEX_HOME, runtime.CLAUDE_HOME)
            self.assertTrue(runtime.herdr.profile_ready(marker, runtime.CODEX_HOME, runtime.CLAUDE_HOME))
            self.assertEqual(_tree(root), before)

    def test_host_only_antigravity_apply_needs_no_workspace_inventory(self):
        """Unrelated private state cannot make a host-only apply require Podman."""
        config = Config()
        config.agents.agy.statusline = True
        with mock.patch.object(runtime.host_podman, "mount_inspector", side_effect=AssertionError("Podman lookup")):
            runtime.apply_config(config)
            paths.mcode_state_root(self.state, "0123456789abcdef").mkdir(parents=True)
            runtime.apply_config(config)
        self.assertIn("statusLine", json.loads(paths.agy_settings_path().read_text()))

    def test_saved_apply_skips_inventory_for_empty_antigravity_parent(self):
        """Workspace removal leaves an empty profile parent that must allow offline host apply."""
        saved = Config()
        saved.agents.agy.statusline = True
        config_module.save_config(saved)
        profile = paths.agy_state_root(self.state, "0123456789abcdef")
        profile.mkdir(mode=0o700, parents=True)
        profile.rmdir()
        with mock.patch.object(runtime.host_podman, "mount_inspector", side_effect=AssertionError("Podman lookup")):
            cli.config_apply()
        self.assertTrue(profile.parent.is_dir())
        self.assertIn("statusLine", json.loads(paths.agy_settings_path().read_text()))

        (profile.parent / "unexpected").touch()
        with self.assertRaisesRegex(AgyRefreshError, "Podman is unavailable"):
            cli.config_apply()

    def _box_policy(self, *, agy_mounted=False):
        checkout = self.root / "checkout"
        checkout.mkdir(exist_ok=True)
        workspace = Workspace(checkout, checkout)
        config = Config()
        spec = runtime.workspace_container_spec(workspace, [], runtime.PACKAGE_ROOT, config, kvm=False)
        with mock.patch.object(runtime, "image_tool_groups", return_value=None):
            policy = runtime.workspace_box_policy(spec)
        # Every new box mounts the state; only a box created earlier lacks it.
        self.assertIs(policy["agy_mount"], True)
        policy["agy_mount"] = agy_mounted
        path = runtime.box_policy_path(spec.runtime_state.root)
        path.parent.mkdir(parents=True, exist_ok=True)
        return path, policy

    def test_saved_apply_with_ordinary_box_policy_does_not_require_podman(self):
        """A retained policy for a box without Antigravity must allow offline host apply."""
        saved = Config()
        saved.agents.agy.statusline = True
        config_module.save_config(saved)
        path, current = self._box_policy()
        self.assertIs(current["agy_mount"], False)
        released = {key: value for key, value in current.items() if key != "agy_mount"}
        with mock.patch.object(runtime.host_podman, "mount_inspector", side_effect=AssertionError("Podman lookup")):
            for record in (released, current):
                with self.subTest(record=record.get("agy_mount")):
                    path.write_text(json.dumps(record))
                    cli.config_apply()
        self.assertIn("statusLine", json.loads(paths.agy_settings_path().read_text()))

    def test_unverifiable_box_policy_still_requires_local_inventory(self):
        """A missing, ambiguous or damaged policy cannot rule out a displaced Antigravity bind."""
        config_module.save_config(Config())
        path, ordinary = self._box_policy()
        for content in (b"", b"{", b'{"format_version":2,"agy_mount":false}',
                        json.dumps(dict(ordinary, agy_mount=0)).encode()):
            with self.subTest(content=content):
                path.write_bytes(content)
                with self.assertRaisesRegex(AgyRefreshError, "Podman is unavailable"):
                    cli.config_apply()
        path.write_text(json.dumps(ordinary))
        other = path.with_name("box-duplicate.json")
        other.write_bytes(path.read_bytes())
        with self.assertRaisesRegex(AgyRefreshError, "Podman is unavailable"):
            cli.config_apply()
        other.unlink()
        path.unlink()
        runtime.workspace_launch_root(self.state, path.parent.name).mkdir(parents=True)
        with self.assertRaisesRegex(AgyRefreshError, "Podman is unavailable"):
            cli.config_apply()

    def test_missing_antigravity_profile_keeps_refresh_pending_until_inventory_is_clear(self):
        """Moving a bound profile or its parent cannot make missed revocations look complete."""
        saved = Config()
        config_module.save_config(saved)
        policy, bound = self._box_policy(agy_mounted=True)
        self.assertIs(bound["agy_mount"], True)
        root = paths.agy_state_root(self.state, policy.parent.name)
        with self.inspect_agy_box(root) as container:
            container["Config"]["CreateCommand"] = [
                "bash", str(runtime.KEEPER_PATH), str(policy.parent / runtime.WORKSPACE_LOCK_FILE),
            ]
            podman_response = runtime.subprocess.run.side_effect
            for moved in (root, root.parent):
                with self.subTest(moved=moved):
                    policy.write_text("" if moved == root else json.dumps(bound))
                    agy_settings.reconcile_settings(root, workflow_permissions=True, container=True)
                    before = _tree(root)
                    self.assertIn("permissions", json.loads(paths.agy_settings_path(root).read_text()))
                    upgrades.APPLIED_PACKAGE.write_text('{"package": "previous"}')
                    previous = upgrades.APPLIED_PACKAGE.read_bytes()
                    displaced = moved.rename(self.root / moved.name)
                    old = displaced / root.relative_to(moved)
                    self.assertEqual(list(agy_settings.workspace_states(self.state)), [])

                    def failed_inspect(argv, **kwargs):
                        if argv[2] == "container":
                            return runtime.subprocess.CompletedProcess(argv, 125, "", "inspect failed")
                        return podman_response(argv, **kwargs)

                    with mock.patch.object(runtime.subprocess, "run", side_effect=failed_inspect):
                        with self.assertRaisesRegex(AgyRefreshError, "could not inspect containers: inspect failed"):
                            cli.config_apply()
                        with contextlib.redirect_stderr(io.StringIO()) as log:
                            upgrades.before_launch()
                        self.assertIn("Antigravity configuration refresh pending", log.getvalue())
                    self.assertEqual(upgrades.APPLIED_PACKAGE.read_bytes(), previous)

                    with self.assertRaisesRegex(AgyRefreshError, "private profile directory is missing"):
                        cli.config_apply()
                    self.assertEqual(upgrades.APPLIED_PACKAGE.read_bytes(), previous)
                    self.assertEqual(_tree(old), before)
                    self.assertFalse(moved.exists())

                    with (mock.patch.object(runtime.subprocess, "run", return_value=runtime.subprocess.CompletedProcess(
                              [], 0, "", "")) as podman,
                          contextlib.redirect_stderr(io.StringIO()) as log):
                        upgrades.before_launch()
                    podman.assert_called_once()
                    self.assertEqual(podman.call_args.args[0][2], "ps")
                    self.assertIn("applied updated agent-box package", log.getvalue())
                    self.assertNotEqual(upgrades.APPLIED_PACKAGE.read_bytes(), previous)
                    self.assertEqual(_tree(old), before)

    def test_antigravity_apply_ignores_foreign_boxes_in_a_mixed_inventory(self):
        """A foreign box must leave its profile alone and allow local setup and cleanup to finish."""
        foreign_state = self.root / "foreign"
        active = paths.agy_state_root(self.state, "0123456789abcdef")
        dormant = paths.agy_state_root(self.state, "fedcba9876543210")
        foreign = paths.agy_state_root(foreign_state, dormant.name)
        for root in (active, dormant, foreign):
            root.mkdir(parents=True)
            agy_settings.reconcile_settings(root, statusline=True, container=True)
        before = _tree(foreign)
        with self.inspect_agy_box(foreign) as other, self.inspect_agy_box(active) as local:
            local["Config"]["CreateCommand"] = [
                "bash", str(runtime.KEEPER_PATH),
                str(self.state / "runtime/workspaces" / active.name / runtime.WORKSPACE_LOCK_FILE),
            ]
            other["Config"]["CreateCommand"] = [
                "bash", str(runtime.KEEPER_PATH),
                str(foreign_state / "runtime/workspaces" / foreign.name / runtime.WORKSPACE_LOCK_FILE),
            ]
            with mock.patch.object(runtime, "agy_workspace_inventory", return_value=[other, local]):
                runtime.apply_config(Config())
        self.assertEqual(_tree(foreign), before)
        for root in (active, dormant):
            self.assertEqual(json.loads(paths.agy_settings_path(root).read_text()), {})
        self.assertEqual((active / agy_settings.WORKSPACE_SETUP).read_text().strip(), local["Id"])

    def test_antigravity_apply_checks_local_binds_with_ambiguous_keeper_metadata(self):
        """Malformed keeper metadata or an alias of the local state cannot bypass profile verification."""
        root = paths.agy_state_root(self.state, "0123456789abcdef")
        root.mkdir(parents=True)
        agy_settings.reconcile_settings(root, statusline=True, container=True)
        before = _tree(root)
        profile_alias = self.root / "profile-alias"
        profile_alias.symlink_to(root, target_is_directory=True)
        state_alias = self.root / "state-alias"
        state_alias.symlink_to(self.state, target_is_directory=True)
        keeper = str(runtime.KEEPER_PATH)
        lock = state_alias / "runtime/workspaces" / root.name / runtime.WORKSPACE_LOCK_FILE
        with self.inspect_agy_box(root) as container:
            container["Mounts"][0]["Source"] = str(profile_alias)
            for command in (None, "bash", 5, {"argv": [keeper, str(lock)]}, [keeper, None],
                            [keeper, str(lock) + "\0"], ["bash", keeper, str(lock)]):
                with self.subTest(command=command):
                    container["Config"]["CreateCommand"] = command
                    with self.assertRaisesRegex(AgyRefreshError, "bind source is not this workspace"):
                        runtime.apply_config(Config())
                    self.assertEqual(_tree(root), before)
            state_alias.unlink()
            state_alias.symlink_to(self.root / "foreign-state", target_is_directory=True)
            with self.assertRaisesRegex(AgyRefreshError, "bind source is not this workspace"):
                runtime.apply_config(Config())
            self.assertEqual(_tree(root), before)

    def _temporary_agy_browser(self, root):
        registry = paths.agy_mcp_path(root)
        registry.parent.mkdir(parents=True, exist_ok=True)
        (registry.parent / agy_bridge.LOCK).touch()
        registry.write_text('{"mcpServers": {"mine": {"command": "/mine"}}}')
        agy_bridge.reconcile_servers(root, (runtime.BROWSER_MCP_SERVER_NAME,), False)
        return registry

    def test_apply_retires_abandoned_antigravity_browser_entries(self):
        """Host refresh reclaims idle registrations in either profile and leaves active sessions alone."""
        workspace = paths.agy_state_root(self.state, "0123456789abcdef")
        host_registry = self._temporary_agy_browser(paths.CONTAINER_AGY_ROOT)
        workspace_registry = self._temporary_agy_browser(workspace)
        pending_host = agy_bridge.pending_registration(host_registry)
        before, pending = host_registry.read_bytes(), pending_host.read_bytes()
        with (mock.patch.object(runtime.host_podman, "mount_inspector", return_value="/test/podman"),
              mock.patch.object(runtime, "managed_container_names", return_value=[])):
            with (host_registry.parent / agy_bridge.LOCK).open("rb") as active:
                fcntl.flock(active, fcntl.LOCK_SH)
                report = runtime.apply_config(Config())
                self.assertEqual(host_registry.read_bytes(), before)
                self.assertEqual(pending_host.read_bytes(), pending)
            report.extend(runtime.apply_config(Config()))
        for registry in (host_registry, workspace_registry):
            self.assertEqual(json.loads(registry.read_text()), {"mcpServers": {"mine": {"command": "/mine"}}})
            self.assertFalse(agy_bridge.pending_registration(registry).exists())
            self.assertIn(f"retired temporary Antigravity browser registrations in {registry}", report)

    def test_antigravity_browser_cleanup_failure_defers_package_and_workspace_markers(self):
        """Host refresh retries cleanup in either profile after preserving a malformed native registry."""
        config_module.save_config(Config())
        workspace = paths.agy_state_root(self.state, "0123456789abcdef")
        workspace.mkdir(parents=True)
        setup = workspace / agy_settings.WORKSPACE_SETUP
        with (self.inspect_agy_box(workspace) as container,
              mock.patch.object(upgrades, "in_session", return_value=False)):
            for root in (paths.CONTAINER_AGY_ROOT, workspace):
                with self.subTest(root=root):
                    upgrades.forget()
                    setup.unlink(missing_ok=True)
                    registry = self._temporary_agy_browser(root)
                    receipt = agy_bridge.pending_registration(registry)
                    before, pending = registry.read_bytes(), receipt.read_bytes()
                    registry.write_bytes(b"{")
                    with self.assertRaisesRegex(AgyRefreshError, f"preserved {registry}"):
                        upgrades.reconcile()
                    self.assertEqual(registry.read_bytes(), b"{")
                    self.assertEqual(receipt.read_bytes(), pending)
                    self.assertFalse(setup.exists())
                    self.assertFalse(upgrades.APPLIED_PACKAGE.exists())

                    registry.write_bytes(before)
                    self.assertIn(f"retired temporary Antigravity browser registrations in {registry}",
                                  upgrades.reconcile())
                    self.assertEqual(json.loads(registry.read_text()), {"mcpServers": {"mine": {"command": "/mine"}}})
                    self.assertFalse(receipt.exists())
                    self.assertEqual(setup.read_text().strip(), container["Id"])
                    self.assertTrue(upgrades.APPLIED_PACKAGE.exists())

    def test_antigravity_first_workspace_setup_retries_failed_browser_cleanup(self):
        """An ordinary launch can mark first setup complete only after retiring abandoned browser entries."""
        state = runtime.workspace_runtime_state(Workspace(self.root, self.root))
        root = paths.agy_state_root(self.state, state.root.name)
        registry = self._temporary_agy_browser(root)
        receipt = agy_bridge.pending_registration(registry)
        before, pending = registry.read_bytes(), receipt.read_bytes()
        registry.write_bytes(b"{")
        setup = root / agy_settings.WORKSPACE_SETUP
        saved = Config()
        config_module.save_config(saved)
        with (self.inspect_agy_box(root) as container,
              mock.patch.object(runtime, "inspect_workspace_container", return_value=container),
              mock.patch.object(upgrades, "in_session", return_value=False)):
            spec = runtime.WorkspaceContainerSpec(
                "fixture", state.root.name, "", "", False, [], saved, state,
                admitted_id=container["Id"], requires_agy_profile=True,
            )
            with self.assertRaisesRegex(AgentBoxError, f"preserved {registry}"):
                runtime.prepare_agy_box_profile(spec)
            self.assertEqual(registry.read_bytes(), b"{")
            self.assertEqual(receipt.read_bytes(), pending)
            self.assertFalse(setup.exists())

            registry.write_bytes(before)
            self.assertIn(f"retired temporary Antigravity browser registrations in {registry}",
                          runtime.prepare_agy_box_profile(spec))
            self.assertEqual(json.loads(registry.read_text()), {"mcpServers": {"mine": {"command": "/mine"}}})
            self.assertFalse(receipt.exists())
            self.assertEqual(setup.read_text().strip(), container["Id"])

    def test_disabled_antigravity_settings_damage_does_not_block_other_integrations(self):
        """Unused native files are preserved and diagnosed during package refresh."""
        path = paths.agy_settings_path()
        path.parent.mkdir(parents=True)
        path.write_text("{")
        config = self._enabled()
        report = runtime.apply_config(config)
        self.assertEqual(path.read_text(), "{")
        self.assertTrue(any(str(path) in line for line in report))
        self.assertTrue((self.shared / "ab-tracker/SKILL.md").is_file())

    def test_workspace_preparation_uses_saved_hook_choice_and_session_apply_preserves_it(self):
        """One --no-notify launch cannot change the hook for the rest of the box's lifetime."""
        config_module.save_config(self._fully_enabled())
        launch = config_module.load_config()
        launch.host.notifications.enabled = False
        launch._agy_state = True
        workspace = Workspace(self.root, self.root)
        state = runtime.workspace_runtime_state(workspace)
        root = paths.agy_state_root(self.state, state.root.name)
        with (mock.patch.object(runtime, "ensure_state_dirs"), mock.patch.object(runtime, "seed_git_config"),
              mock.patch.object(runtime, "seed_state_dir")):
            runtime.prepare_container_lifetime_state(launch, runtime_state=state)
        self.assertEqual(list(root.iterdir()), [])

        container = {
            "Id": "a" * 64,
            "State": {"Status": "running", "Pid": os.getpid()},
            "Config": {"Labels": {
                runtime.WORKSPACE_CONTAINER_LABEL: "true",
                runtime.WORKSPACE_CONTAINER_WORKSPACE_LABEL: state.root.name,
                runtime.WORKSPACE_CONTAINER_SCHEMA_LABEL: runtime.WORKSPACE_CONTAINER_SCHEMA,
            }},
            "Mounts": [{"Type": "bind", "Destination": str(paths.CONTAINER_AGY_ROOT),
                        "Source": str(root), "RW": True}],
        }
        spec = runtime.WorkspaceContainerSpec(
            name=runtime.workspace_container_name(workspace), workspace_id=state.root.name,
            base_config_hash="", extra_mounts_hash="", mounts_explicit=False, create_argv=[],
            creation_config=launch, runtime_state=state, admitted_id=container["Id"], setup_agy=True,
        )
        mounted = Path(f"/proc/{os.getpid()}/root") / paths.CONTAINER_AGY_ROOT.relative_to("/")
        samefile = os.path.samefile
        with (mock.patch.object(runtime, "inspect_workspace_container", return_value=container),
              mock.patch.object(upgrades, "in_session", return_value=False),
              mock.patch.object(os.path, "samefile", side_effect=lambda src, dst:
                                samefile(src, root if dst == mounted else dst))):
            runtime.prepare_agy_box_profile(spec)
        hooks = paths.agy_hooks_path(root)
        self.assertIn(agy_settings.NOTIFY_KEY, json.loads(hooks.read_text()))
        before = _tree(root)

        snapshot = Config()
        snapshot._agy_state_mounted = True
        snapshot.agents.agy.workflow_permissions = True
        snapshot.agents.agy.statusline = True
        with (mock.patch.object(paths, "CONTAINER_AGY_ROOT", root),
              mock.patch.object(agy, "state_mounted", return_value=True)):
            runtime.apply_config(snapshot, session=True)
        self.assertEqual(_tree(root), before)
        self.assertFalse(paths.agy_settings_path(root).exists())

    def test_host_menu_revokes_antigravity_grants_even_with_a_current_marker_and_stale_snapshot(self):
        """A saved revoke is immediate and snapshots cannot restore its grants in either profile."""
        saved = self._fully_enabled()
        saved.agents.agy.workflow_permissions = saved.agents.agy.statusline = True
        saved._agy_state_mounted = True
        host = paths.CONTAINER_AGY_ROOT
        box = paths.agy_state_root(self.state, "0123456789abcdef")
        box.mkdir(parents=True)
        owned_settings = {"permissions": {"allow": ["command(custom)"]}}
        owned_hooks = {"mine": {"enabled": False}}
        for root in (host, box):
            for path, data in ((paths.agy_settings_path(root), owned_settings),
                               (paths.agy_hooks_path(root), owned_hooks)):
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(json.dumps(data))
        config_module.save_config(saved)
        source = self.state / "workflow"
        source.mkdir(parents=True)
        with (mock.patch.object(paths, "WORKFLOW_STATE", source),
              self.inspect_agy_box(box, mounts=[self.workflow_bind(source)])):
            self.assertIn("applied updated agent-box package", upgrades.reconcile())
        marker = upgrades.APPLIED_PACKAGE.read_bytes()
        for root in (host, box):
            self.assertIn("statusLine", json.loads(paths.agy_settings_path(root).read_text()))
            runtime.herdr.reconcile_agy_hooks(True, root)
            hooks = json.loads(paths.agy_hooks_path(root).read_text())
            self.assertIn(agy_settings.NOTIFY_KEY, hooks)
            self.assertIn(agy_settings.HERDR_KEY, hooks)
        directory = self.root / "snapshot"
        runtime.sync_tracker_runtime(saved, directory, policy=True)
        revoked = Config()
        revoked.host.herdr_desktop = False
        with (mock.patch.dict(os.environ, {"AGENT_BOX_RUNTIME_CONFIG": str(directory / "config.json")}),
              mock.patch("agent_box.config_menu.edit", return_value=EditResult(revoked)),
              mock.patch.object(cli, "config_show"),
              self.inspect_agy_box(box, running=False),
              contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO())):
            cli.config_interactive()
        self.assertFalse(config_module.load_config().agents.agy.workflow_permissions)
        self.assertEqual(upgrades.APPLIED_PACKAGE.read_bytes(), marker)
        for root in (host, box):
            self.assertEqual(json.loads(paths.agy_settings_path(root).read_text()), owned_settings)
            self.assertEqual(json.loads(paths.agy_hooks_path(root).read_text()), owned_hooks)
        for root, container in ((host, False), (box, True)):
            before = _tree(root)
            with (mock.patch.dict(os.environ, {"AGENT_BOX_RUNTIME_CONFIG": str(directory / "config.json")}),
                  mock.patch.object(runtime, "inside_box", return_value=container),
                  mock.patch.object(paths, "CONTAINER_AGY_ROOT", root),
                  mock.patch.object(agy, "state_mounted", return_value=container),
                  mock.patch.object(agy_settings, "reconcile_settings", side_effect=AssertionError("shared write"))):
                cli.config_apply()
            self.assertEqual(_tree(root), before)
        with mock.patch.object(runtime, "apply_config", side_effect=AssertionError("reapplied unchanged package")):
            upgrades.before_launch()

    def test_linked_antigravity_profile_defers_refresh_and_other_integrations_complete(self):
        """Telegram plus a linked profile leaves package application retryable and unrelated launches available."""
        saved = self._fully_enabled()
        saved.agents.agy.statusline = True
        config_module.save_config(saved)
        target = self.root / "personal"
        target.mkdir()
        (target / "unrelated").write_text("user contents")
        before = _tree(target)
        profile = paths.CONTAINER_AGY_ROOT
        profile.parent.mkdir(parents=True, exist_ok=True)
        profile.symlink_to(target, target_is_directory=True)
        with (mock.patch.object(upgrades, "in_session", return_value=False),
              contextlib.redirect_stderr(io.StringIO()) as log):
            upgrades.before_launch()
            for name in ("settings.json", "hooks.json", "skills.json", "agent-box config apply"):
                self.assertIn(name, log.getvalue())
            self.assertIn("refresh pending", log.getvalue())
            self.assertNotIn("applied updated agent-box package", log.getvalue())
            self.assertFalse(upgrades.APPLIED_PACKAGE.exists())
            self.assertEqual(_tree(target), before)
            self.assertTrue(profile.is_symlink())
            self.assertTrue((runtime.CODEX_HOME / "agents/ab-worker-1.toml").is_file())
            self.assertTrue((self.shared / "ab-tracker/SKILL.md").is_file())
            profile.unlink()
            upgrades.before_launch()
        self.assertTrue(upgrades.APPLIED_PACKAGE.exists())
        self.assertIn(agy_settings.NOTIFY_KEY, paths.agy_hooks_path().read_text())
        self.assertIn("statusLine", paths.agy_settings_path().read_text())

    def test_antigravity_hook_conflict_still_allows_skill_reconciliation_and_retry(self):
        """A concurrent shared-file save cannot advance the package marker."""
        config_module.save_config(self._fully_enabled())
        with (mock.patch.object(upgrades, "in_session", return_value=False),
              mock.patch.object(agy_settings, "reconcile_hooks", side_effect=SharedFileConflict("concurrent save")),
              mock.patch("time.sleep"),
              contextlib.redirect_stderr(io.StringIO()) as log):
            upgrades.before_launch()
        self.assertIn("concurrent save", log.getvalue())
        self.assertTrue(paths.agy_skills_config_path().is_file())
        self.assertFalse(upgrades.APPLIED_PACKAGE.exists())

    def test_antigravity_workspace_receipt_write_failure_keeps_launch_and_retry_available(self):
        """A receipt write can fail after settings apply and still leave package refresh pending."""
        saved = self._enabled()
        saved.agents.agy.statusline = True
        config_module.save_config(saved)
        root = paths.agy_state_root(self.state, "0123456789abcdef")
        root.mkdir(parents=True)
        receipt = root / agy_settings.WORKSPACE_SETUP
        with (self.inspect_agy_box(root) as container,
              mock.patch.object(runtime, "host_main",
                                side_effect=lambda *_, before_launch, **__: before_launch() or 0) as launch,
              mock.patch("agent_box.project_config.load", return_value={}),
              mock.patch.object(upgrades, "in_session", return_value=False),
              mock.patch.object(cli.sys, "argv", ["agent-box", "--host", "codex"]),
              contextlib.redirect_stderr(io.StringIO()) as log):
            with mock.patch.object(runtime, "write_shared_text", side_effect=PermissionError("receipt denied")):
                with self.assertRaises(SystemExit) as result:
                    cli.main()
                self.assertEqual(result.exception.code, 0)
                launch.assert_called_once()
                self.assertIn("Antigravity configuration refresh pending", log.getvalue())
                self.assertIn(str(receipt), log.getvalue())
                self.assertIn("receipt denied", log.getvalue())
                self.assertFalse(upgrades.APPLIED_PACKAGE.exists())
                self.assertFalse(receipt.exists())
                self.assertTrue(paths.agy_settings_path(root).is_file())
                with (mock.patch.object(cli.sys, "argv", ["agent-box", "config", "apply"]),
                      contextlib.redirect_stderr(io.StringIO()) as manual_log,
                      self.assertRaises(SystemExit) as manual):
                    cli.main()
                self.assertEqual(manual.exception.code, 1)
                self.assertIn(str(receipt), manual_log.getvalue())
                self.assertIn("receipt denied", manual_log.getvalue())
                self.assertFalse(upgrades.APPLIED_PACKAGE.exists())
            with self.assertRaises(SystemExit) as retried:
                cli.main()
            self.assertEqual(retried.exception.code, 0)
            self.assertIn("applied updated agent-box package", log.getvalue())
            self.assertEqual(receipt.read_text(), f'{container["Id"]}\n')
            self.assertTrue(upgrades.APPLIED_PACKAGE.exists())

    def test_antigravity_workflow_resolution_loop_leaves_package_refresh_retryable(self):
        """A pathlib symlink loop defers the grant while the rest of package apply completes."""
        config = self._fully_enabled()
        config.agents.agy.workflow_permissions = True
        config_module.save_config(config)
        state = self.state / "workflow"
        resolve = Path.resolve

        def resolve_with_loop(path, *args, **kwargs):
            if path == state:
                raise RuntimeError("Symlink loop")
            return resolve(path, *args, **kwargs)

        with (mock.patch.object(upgrades, "in_session", return_value=False),
              mock.patch.object(paths, "WORKFLOW_STATE", state),
              contextlib.redirect_stderr(io.StringIO()) as log):
            with mock.patch.object(Path, "resolve", resolve_with_loop):
                upgrades.before_launch()
            self.assertIn("Unsafe Antigravity workflow directory", log.getvalue())
            self.assertIn(str(state), log.getvalue())
            self.assertIn("agent-box config apply", log.getvalue())
            self.assertFalse(upgrades.APPLIED_PACKAGE.exists())
            self.assertFalse(paths.agy_settings_path().exists())
            self.assertTrue((self.shared / "ab-tracker/SKILL.md").is_file())
            upgrades.before_launch()
        self.assertTrue(upgrades.APPLIED_PACKAGE.exists())
        self.assertIn(f"read_file({state})", paths.agy_settings_path().read_text())

    def test_host_opt_in_installs_one_documented_grant_and_disable_restores_personal_text(self):
        """All projects share a grant only by choice. Removing it must leave independent consent intact."""
        config = self._enabled()
        config.workflow.enabled = True
        codex, claude = runtime.CODEX_HOME / "AGENTS.md", self.claude / "CLAUDE.md"
        runtime.apply_config(config)
        self.assertFalse(codex.exists())
        self.assertFalse(claude.exists())
        personal = "\ufeff# Café\r\nI authorize agent-box to delegate reviews for one project.".encode()
        claude.write_bytes(personal)
        claude.chmod(0o640)
        config.workflow.delegation_grant = True
        config_module.save_config(config)
        report = upgrades.reconcile(force=True)
        self.assertTrue(any("hand-written" in line and str(claude) in line for line in report))
        block = codex.read_bytes()
        self.assertEqual(block.count(b"<!-- BEGIN AGENT-BOX delegation "), 1)
        guide = (Path(__file__).resolve().parents[1] / "docs/integrations/workflow.md").read_text()
        example = guide.split("### Delegation approvals\n", 1)[1].split("\n## ", 1)[0]
        self.assertEqual(block.decode().splitlines()[1:-1],
                         [line[2:] for line in example.splitlines() if line.startswith("> ")])
        self.assertEqual(claude.read_bytes(), personal[:3] + block + personal[3:])
        self.assertEqual(claude.stat().st_mode & 0o777, 0o640)
        again = runtime.apply_config(config)
        self.assertFalse(any("hand-written" in line and str(codex) in line for line in again))
        self.assertEqual(codex.read_bytes(), block)
        self.assertEqual(claude.read_bytes(), personal[:3] + block + personal[3:])
        config.workflow.delegation_grant = False
        runtime.apply_config(config)
        self.assertEqual(codex.read_bytes(), b"")
        self.assertEqual(claude.read_bytes(), personal)

    def test_grant_changes_without_file_leases_report_recoverable_personal_files(self):
        """Late editor saves must remain recoverable without leaving a revoked grant active."""
        config = self._enabled()
        path = runtime.CODEX_HOME / "AGENTS.md"
        path.parent.mkdir(parents=True)
        personal = b"Personal instructions\r\n"
        path.write_bytes(personal)
        with mock.patch("agent_box.atomicio._can_discard_profile", return_value=False):
            config.workflow.delegation_grant = True
            installed = runtime.apply_config(config)
            granted = path.read_bytes()
            self.assertIn(b"<!-- BEGIN AGENT-BOX delegation ", granted)
            config.workflow.delegation_grant = False
            removed = runtime.apply_config(config)
        self.assertEqual(path.read_bytes(), personal)
        copies = {copy.read_bytes(): copy for copy in path.parent.glob("*/AGENTS.md.saved")}
        self.assertIn(str(copies[personal]), "\n".join(installed))
        self.assertIn(str(copies[granted]), "\n".join(removed))

    def test_permission_wording_counts_as_a_possible_hand_written_grant(self):
        """Revocation leaves user prose in place, so common consent wording must still draw the overlap warning."""
        self.assertTrue(delegation_grant._possible_grant(
            "I give agent-box permission to share code with the reviewer."))
        self.assertFalse(delegation_grant._possible_grant("agent-box builds images for the reviewer."))

    def test_non_utf8_instructions_need_a_warning_only_for_possible_grant_changes(self):
        """An undecodable file is safe to ignore only when cleanup has no marker to check."""
        config = self._enabled()
        path = runtime.CODEX_HOME / "AGENTS.md"
        path.parent.mkdir(parents=True)
        personal = b"<!-- notes -->\r\nUse agent-box for caf\xe9"
        for enabled, original, warn in ((False, personal, False), (True, personal, True),
                                        (False, personal + b"\n<!-- end  agent-box delegation -->", True)):
            with self.subTest(enabled=enabled, original=original):
                config.workflow.delegation_grant = enabled
                path.write_bytes(original)
                report = runtime.apply_config(config)
                self.assertEqual(any("grant unchanged" in line and str(path) in line for line in report), warn)
                self.assertEqual(path.read_bytes(), original)

    def test_package_refresh_replaces_only_an_intact_grant_between_user_sections(self):
        """A retired authorization must not survive a package update or consume adjacent line breaks."""
        from agent_box.repo_binding import block_text

        config = self._enabled()
        config.workflow.delegation_grant = True
        config_module.save_config(config)
        path = runtime.CODEX_HOME / "AGENTS.md"
        path.parent.mkdir(parents=True)
        before, after = b"before\r\n\r\n", b"\nlocal rules\r\nno trailing newline"
        path.write_bytes(before + block_text("Old grant\n", "delegation").encode() + after)
        with mock.patch.object(upgrades, "in_session", return_value=False):
            upgrades.reconcile()
            self.assertEqual(upgrades.reconcile(), [])
        block = (self.claude / "CLAUDE.md").read_bytes()
        self.assertIn(b"I authorize agent-box", block)
        self.assertEqual(path.read_bytes(), before + block + after)
        config.workflow.delegation_grant = False
        runtime.apply_config(config)
        self.assertEqual(path.read_bytes(), before + after)

    def test_unverifiable_delegation_markers_never_authorize_replacement_or_removal(self):
        """Both enabling and disabling must surface ambiguous ownership without guessing a range."""
        from agent_box.repo_binding import block_text

        config = self._enabled()
        path = runtime.CODEX_HOME / "AGENTS.md"
        path.parent.mkdir(parents=True)
        block = block_text("Old grant\n", "delegation")
        first, _, last = block.splitlines(keepends=True)
        for damaged in (first, last, block + block, first + block, block + last,
                        block.replace("sha256=", "wrong="), block.replace("Old", "Edited"),
                        block.rstrip() + "user suffix\n", "prefix " + block):
            with self.subTest(damaged=damaged):
                path.write_text(damaged)
                for enabled in (True, False):
                    config.workflow.delegation_grant = enabled
                    report = runtime.apply_config(config)
                    self.assertTrue(any("grant unchanged" in line and str(path) in line for line in report))
                    self.assertEqual(path.read_text(), damaged)

    def test_failed_revocation_preserves_other_home_warnings_and_retries_the_package(self):
        """A retry cannot repeat the overlap warning for a grant already removed from the other home."""
        from agent_box import delegation_grant

        config = self._enabled()
        config.box.tools.groups["freehand"] = True
        config.workflow.delegation_grant = True
        runtime.apply_config(config)
        grant = paths.FREEHAND_HOME / "AGENTS.md"
        self.assertIn("BEGIN AGENT-BOX delegation", grant.read_text())
        config.workflow.delegation_grant = False
        config_module.save_config(config)
        codex, claude = runtime.CODEX_HOME / "AGENTS.md", self.claude / "CLAUDE.md"
        original = codex.read_bytes()
        personal = b"I authorize agent-box to delegate reviews for one project.\n"
        claude.write_bytes(claude.read_bytes() + personal)
        writer = delegation_grant.write_shared_text

        def conflict(path, *args, **kwargs):
            if path == codex:
                raise SharedFileConflict("busy editor")
            writer(path, *args, **kwargs)

        with mock.patch.object(upgrades, "in_session", return_value=False):
            with mock.patch.object(delegation_grant, "write_shared_text", side_effect=conflict), mock.patch("time.sleep"):
                with self.assertRaisesRegex(AgentBoxError, "AGENTS.md.*busy editor") as failure:
                    upgrades.reconcile()
            self.assertIn(f"overlapping hand-written delegation grant in {claude}", str(failure.exception))
            self.assertFalse(upgrades.APPLIED_PACKAGE.exists())
            self.assertEqual(codex.read_bytes(), original)
            self.assertEqual(claude.read_bytes(), personal)
            self.assertEqual(grant.read_bytes(), b"")
            upgrades.reconcile()
        self.assertEqual(codex.read_bytes(), b"")
        self.assertTrue(upgrades.APPLIED_PACKAGE.exists())

    def test_symlinked_personal_instructions_do_not_redirect_the_grant(self):
        """A link to shared instructions cannot authorize changing their target."""
        config = self._enabled()
        config.workflow.delegation_grant = True
        self.claude.mkdir(parents=True)
        path = self.claude / "CLAUDE.md"
        target = self.root / "shared.md"
        target.write_bytes(b"personal")
        path.symlink_to(target)
        report = runtime.apply_config(config)
        self.assertTrue(any("preserved" in line and str(path) in line for line in report))
        self.assertTrue(path.is_symlink())
        self.assertEqual(target.read_bytes(), b"personal")

    def test_host_session_apply_revokes_freehand_grant_despite_a_stale_snapshot(self):
        """A current package will not retry a saved revocation skipped in a host session."""
        from agent_box import freehand_settings

        saved = self._enabled()
        saved.box.tools.groups["freehand"] = True
        saved.box.browser.enabled = True
        saved.workflow.delegation_grant = True
        config_module.save_config(saved)
        with mock.patch.object(upgrades, "in_session", return_value=False):
            upgrades.reconcile()
        marker = upgrades.APPLIED_PACKAGE.read_bytes()
        snapshot = runtime.session_runtime(saved, container=False)
        home = paths.FREEHAND_HOME
        grant = home / "AGENTS.md"
        settings = home / "config.json"
        skill = home / "skills/ab-tracker"
        self.assertIn("BEGIN AGENT-BOX delegation", grant.read_text())
        self.assertIn("agent_box_browser", json.loads(settings.read_bytes())["mcp_servers"])
        self.assertTrue(skill.is_dir())

        revoked = Config()
        revoked.host.notifications = config_module.NotificationsConfig(True, "token", "42")
        config_module.save_config(revoked)
        with (mock.patch.dict(os.environ, {"AGENT_BOX_RUNTIME_CONFIG": str(snapshot)}),
              contextlib.redirect_stdout(io.StringIO())):
            cli.config_apply()
        self.assertEqual(grant.read_bytes(), b"")
        data = json.loads(settings.read_bytes())
        self.assertNotIn("mcp_servers", data)
        self.assertIn(freehand_settings.NOTIFY_COMMAND, data["hooks"]["post_turn"])
        self.assertFalse(skill.exists())
        self.assertEqual(upgrades.APPLIED_PACKAGE.read_bytes(), marker)

    def test_host_session_apply_preserves_grants_if_saved_configuration_disappears(self):
        """Falling back to defaults after the initial host check could silently revoke grants."""
        saved = self._enabled()
        saved.box.tools.groups["freehand"] = True
        saved.workflow.delegation_grant = True
        config_module.save_config(saved)
        runtime.apply_config(saved)
        snapshot = runtime.session_runtime(saved, container=False)
        grant = paths.FREEHAND_HOME / "AGENTS.md"
        before = grant.read_bytes()
        with (mock.patch.dict(os.environ, {"AGENT_BOX_RUNTIME_CONFIG": str(snapshot)}),
              mock.patch.object(config_module, "migrate_config", side_effect=config_module.CONFIG_FILE.unlink),
              contextlib.redirect_stdout(io.StringIO()), self.assertRaises(AgentBoxError)):
            cli.config_apply()
        self.assertEqual(grant.read_bytes(), before)

    def test_freehand_only_the_saved_host_choice_can_install_the_shared_profile(self):
        """A fresh host, a project override and a rendered session cannot silently opt in."""
        home = paths.FREEHAND_HOME
        config = self._enabled()
        config.box.browser.enabled = True
        runtime.apply_config(config)
        self.assertFalse(home.exists())
        config.box.tools.groups["freehand"] = True
        runtime.apply_config(config, session=True)
        self.assertFalse(home.exists())
        runtime.apply_config(config)
        path = home / "config.json"
        self.assertIn("agent_box_browser", json.loads(path.read_bytes())["mcp_servers"])
        before = _tree(home)
        runtime.apply_config(Config(), session=True)
        overlay = Config()
        overlay._project_base = config
        runtime.apply_config(overlay)
        self.assertEqual(_tree(home), before)
        runtime.apply_config(Config())
        self.assertEqual(json.loads(path.read_bytes()), {})
        self.assertFalse((home / "skills/ab-tracker").exists())

    def test_shared_memory_owns_only_its_skill_in_a_fresh_freehand_home(self):
        """A global memory choice must not create other grants on an unused profile."""
        settings = Config()
        settings.agents.funes = True
        settings.host.tool_skills = False
        settings.workflow.delegation_grant = True
        settings.box.browser.enabled = True
        home = paths.FREEHAND_HOME
        with (mock.patch.object(runtime, "MANAGED_SKILLS_SOURCE", paths.MANAGED_SKILLS_SOURCE),
              mock.patch.object(runtime.funes, "reconcile", return_value=[]) as apply):
            runtime.apply_config(settings)
            apply.assert_called_once_with(True)
            self.assertFalse(home.exists())
            skill = self.shared / "ab-memory/SKILL.md"
            text = skill.read_text()
            self.assertTrue(text.startswith("---\nname: ab-memory\ndescription: "))
            self.assertIn("where we left off", text.splitlines()[2])
            self.assertTrue((self.claude / "skills/ab-memory").is_symlink())
            self.assertEqual((self.claude / "skills/ab-memory/SKILL.md").resolve(), skill)
            runtime.apply_config(settings, freehand_memory_only=True)
            self.assertEqual([entry.name for entry in home.iterdir()], ["skills"])
            self.assertEqual([entry.name for entry in (home / "skills").iterdir()], ["ab-memory"])
            custom = home / "skills/ab-memory/SKILL.md"
            self.assertEqual(custom.read_text(), text)
            custom.write_text("personal memory skill")
            disabled = Config()
            # A global opt-out still takes effect when project skills cannot be retired.
            with mock.patch("agent_box.personal_config.enabled_anywhere", return_value=(disabled, ["unreadable"])):
                runtime.apply_config(disabled)
            self.assertEqual(apply.call_args.args, (False,))
            self.assertEqual(custom.read_text(), "personal memory skill")
            self.assertFalse((self.claude / "skills/ab-memory").is_symlink())
            runtime.apply_config(settings, session=True)
            self.assertFalse((self.shared / "ab-memory").exists())
            self.assertEqual(apply.call_count, 2)

    def test_shared_memory_never_claims_a_personal_ab_memory_skill(self):
        """Opting in and out must preserve unmarked skills in shared and native homes."""
        skills = [root / "ab-memory" for root in (self.shared, self.claude / "skills", paths.FREEHAND_HOME / "skills")]
        for skill in skills:
            skill.mkdir(parents=True)
            (skill / "SKILL.md").write_text("my memory skill")
        settings = Config()
        with (mock.patch.object(runtime, "MANAGED_SKILLS_SOURCE", paths.MANAGED_SKILLS_SOURCE),
              mock.patch.object(runtime.funes, "reconcile", return_value=[]), mock.patch.object(runtime, "warn")):
            for enabled in (True, False):
                settings.agents.funes = enabled
                runtime.apply_config(settings)
                for skill in skills:
                    self.assertFalse(skill.is_symlink())
                    self.assertEqual(_tree(skill), {"SKILL.md": ("file", b"my memory skill")})

    def test_freehand_preserves_an_unmarked_skill_even_if_its_name_matches_a_shipped_skill(self):
        """A name collision must neither claim a personal skill on install nor delete it on opt-out."""
        skill = paths.FREEHAND_HOME / "skills/ab-tracker"
        skill.mkdir(parents=True)
        (skill / "SKILL.md").write_text("my local tracker")
        before = _tree(skill)
        with contextlib.redirect_stderr(io.StringIO()):
            runtime.apply_config(self._enabled())
        self.assertEqual(_tree(skill), before)
        runtime.apply_config(Config())
        self.assertEqual(_tree(skill), before)

    def test_freehand_serializes_with_native_trust_edits_before_reading_and_through_publication(self):
        """A project trusted while apply waits must still be trusted after the atomic replace."""
        home = paths.FREEHAND_HOME
        home.mkdir(parents=True)
        path = home / "config.json"
        path.write_text("{}")
        lock = home / "config.lock"
        lock.touch()
        saved = self._enabled()
        saved.box.browser.enabled = True
        acquire = fcntl.flock
        publish = agy_settings.write_shared_text

        def trust_before_acquisition(fd, operation):
            number = fd if isinstance(fd, int) else fd.fileno()
            if operation == fcntl.LOCK_EX and os.path.samestat(os.fstat(number), lock.stat()):
                path.write_text('{"projects":{"/new":"trusted"}}')
            return acquire(fd, operation)

        def check_locked(target, *args, **kwargs):
            if target == path:
                with lock.open() as contender, self.assertRaises(BlockingIOError):
                    acquire(contender, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return publish(target, *args, **kwargs)

        with (mock.patch.object(fcntl, "flock", side_effect=trust_before_acquisition),
              mock.patch.object(agy_settings, "write_shared_text", side_effect=check_locked)):
            runtime.apply_config(saved)
        data = json.loads(path.read_bytes())
        self.assertEqual(data["projects"], {"/new": "trusted"})
        self.assertIn("agent_box_browser", data["mcp_servers"])

    def test_freehand_rejects_invalid_profiles_without_repairing_them(self):
        """An unreadable account or malformed hook list must remain available for the owner to repair."""
        home = paths.FREEHAND_HOME
        home.mkdir(parents=True)
        path = home / "config.json"
        saved = self._enabled()
        saved.box.browser.enabled = True
        for original in (b"", b"[1]", b"{", b"null", b"\xff", b'{"hooks":{"post_turn":{}}}',
                         b'{"mcp_servers":[]}', b'{"projects":{},"projects":{}}'):
            with self.subTest(original=original):
                path.write_bytes(original)
                with self.assertRaisesRegex(AgentBoxError, "Freehand"):
                    runtime.apply_config(saved)
                self.assertEqual(path.read_bytes(), original)
        path.unlink()
        path.symlink_to(self.root / "missing")
        with self.assertRaisesRegex(AgentBoxError, "Freehand"):
            runtime.apply_config(saved)
        self.assertTrue(path.is_symlink())
        self.assertFalse(path.exists())

    def test_refused_freehand_home_defers_only_automatic_refresh_and_never_writes_through_a_link(self):
        """Other homes must refresh safely while a refused Freehand home awaits repair and retry."""
        saved = self._enabled()
        saved.workflow.delegation_grant = True
        saved.box.browser.enabled = True
        config_module.save_config(saved)
        home = paths.FREEHAND_HOME
        target = self.root / "redirected"
        target.mkdir()
        home.symlink_to(target, target_is_directory=True)
        with (mock.patch.object(upgrades, "in_session", return_value=False),
              contextlib.redirect_stderr(io.StringIO()) as log):
            upgrades.before_launch()
            self.assertIn("Freehand configuration refresh pending", log.getvalue())
            self.assertIn("symbolic link", log.getvalue())
            self.assertIn("BEGIN AGENT-BOX delegation", (runtime.CODEX_HOME / "AGENTS.md").read_text())
            with self.assertRaisesRegex(FreehandRefreshError, "symbolic link"):
                upgrades.reconcile(force=True)
            self.assertTrue(home.is_symlink())
            self.assertEqual(list(target.iterdir()), [])
            self.assertFalse(upgrades.APPLIED_PACKAGE.exists())
            home.unlink()
            home.mkdir()
            with mock.patch.object(runtime.freehand, "prepare_home", side_effect=AgentBoxError("home refused")):
                upgrades.before_launch()
                self.assertIn("home refused", log.getvalue())
                self.assertEqual(list(home.iterdir()), [])
                self.assertFalse(upgrades.APPLIED_PACKAGE.exists())
            upgrades.before_launch()
        self.assertTrue(upgrades.APPLIED_PACKAGE.exists())
        self.assertIn("agent_box_browser", json.loads((home / "config.json").read_bytes())["mcp_servers"])

    def test_native_profile_conflict_still_refreshes_freehand_hooks_browser_and_skills(self):
        """An editor holding a native role must not leave an unrelated Freehand session without its tools."""
        from agent_box import agent_profiles, freehand_settings

        saved = self._enabled()
        saved.box.tools.groups["freehand"] = True
        saved.box.browser.enabled = True
        saved.host.notifications = config_module.NotificationsConfig(True, "token", "42")
        config_module.save_config(saved)
        with (mock.patch.object(upgrades, "in_session", return_value=False),
              mock.patch.object(agent_profiles, "sync", side_effect=ProfileRefreshError("busy role")),
              contextlib.redirect_stderr(io.StringIO()) as log):
            upgrades.before_launch()
            self.assertIn("Native profile refresh pending", log.getvalue())
            self.assertIn("busy role", log.getvalue())
            home = paths.FREEHAND_HOME
            data = json.loads((home / "config.json").read_bytes())
            self.assertIn(freehand_settings.NOTIFY_COMMAND, data["hooks"]["post_turn"])
            self.assertEqual(data["mcp_servers"]["agent_box_browser"], freehand_settings.BROWSER_SERVER)
            self.assertEqual((home / "skills/ab-tracker/SKILL.md").read_text(), "# vikunja\n")
            with self.assertRaisesRegex(ProfileRefreshError, "busy role"):
                upgrades.reconcile(force=True)
            self.assertFalse(upgrades.APPLIED_PACKAGE.exists())

    def test_later_apply_failures_report_the_revocation_warning_once(self):
        """A retry cannot warn about independent consent once the managed grant is gone."""
        from agent_box import agent_profiles

        saved = self._enabled()
        saved.box.browser.enabled = True
        home = paths.FREEHAND_HOME
        home.mkdir()
        settings = home / "config.json"
        settings.write_text("[")
        grant = home / "AGENTS.md"
        personal = "I authorize agent-box to delegate reviews for one project.\n"
        grant.write_text(personal)
        bad_toml = AgentBoxError("malformed Codex config")
        for text, conflict, retire, error in (("[", None, None, FreehandRefreshError),
                                              ("[", ProfileRefreshError("busy role"), None, ProfileRefreshError),
                                              ("{}", ProfileRefreshError("busy role"), None, ProfileRefreshError),
                                              ("{}", None, bad_toml, AgentBoxError)):
            with self.subTest(settings=text, conflict=conflict, retire=retire):
                settings.write_text(text)
                delegation_grant.reconcile(grant, True, [])
                with (mock.patch.object(agent_profiles, "sync", return_value=[], side_effect=conflict),
                      mock.patch.object(codex_settings, "retire_notify", return_value=[], side_effect=retire),
                      self.assertRaises(error) as failure):
                    runtime.apply_config(saved)
                self.assertEqual(grant.read_text(), personal)
                message = str(failure.exception)
                if text == "[":
                    self.assertIn(str(settings), message)
                self.assertEqual(message.count(f"overlapping hand-written delegation grant in {grant}"), 1)

    def test_native_and_freehand_failures_are_both_reported_before_retry(self):
        """A second deferred failure must stay visible on both automatic and explicit apply."""
        from agent_box import agent_profiles

        saved = self._enabled()
        saved.box.browser.enabled = True
        config_module.save_config(saved)
        paths.FREEHAND_HOME.mkdir()
        path = paths.FREEHAND_HOME / "config.json"
        path.write_text("[")
        with (mock.patch.object(upgrades, "in_session", return_value=False),
              mock.patch.object(agent_profiles, "sync", side_effect=ProfileRefreshError("busy role")),
              contextlib.redirect_stderr(io.StringIO()) as log):
            upgrades.before_launch()
            with self.assertRaises(AgentBoxError) as failure:
                upgrades.reconcile(force=True)
            for message in (log.getvalue(), str(failure.exception)):
                self.assertIn("busy role", message)
                self.assertIn(str(path), message)
            self.assertFalse(upgrades.APPLIED_PACKAGE.exists())
            self.assertEqual(path.read_text(), "[")

    def test_freehand_invalid_profile_defers_the_upgrade_without_blocking_other_agents(self):
        """An unrelated launch can proceed, but the next launch must retry after the owner repairs the file."""
        saved = self._enabled()
        saved.box.browser.enabled = True
        config_module.save_config(saved)
        home = paths.FREEHAND_HOME
        home.mkdir(parents=True)
        path = home / "config.json"
        path.write_bytes(b"[")
        with (mock.patch.object(upgrades, "in_session", return_value=False),
              contextlib.redirect_stderr(io.StringIO()) as log):
            upgrades.before_launch()
            self.assertIn("Freehand configuration refresh pending", log.getvalue())
            self.assertFalse(upgrades.APPLIED_PACKAGE.exists())
            self.assertEqual(path.read_bytes(), b"[")
            path.write_text("{}")
            upgrades.before_launch()
        self.assertTrue(upgrades.APPLIED_PACKAGE.exists())
        self.assertIn("agent_box_browser", json.loads(path.read_text())["mcp_servers"])

    def test_freehand_refresh_replaces_only_previously_installed_commands(self):
        """After a package change, old commands must retire without accumulating a second callback."""
        from agent_box import freehand_settings

        home = paths.FREEHAND_HOME
        home.mkdir(parents=True)
        path = home / "config.json"
        path.write_text('{"hooks":{"post_turn":["mine"]}}')
        saved = self._enabled()
        saved.box.browser.enabled = True
        saved.host.notifications = config_module.NotificationsConfig(True, "token", "42")
        with mock.patch.multiple(freehand_settings, NOTIFY_COMMAND="old hook", BROWSER_SERVER={"command": "old"}):
            runtime.apply_config(saved)
        runtime.apply_config(saved)
        data = json.loads(path.read_bytes())
        self.assertEqual(data["hooks"]["post_turn"], ["mine", freehand_settings.NOTIFY_COMMAND])
        server = data["mcp_servers"]["agent_box_browser"]
        self.assertIn("_browser freehand", server["args"][-1])
        self.assertEqual(server["env"]["AGENT_BOX_FREEHAND_BROWSER_SOCKET"],
                         "${AGENT_BOX_FREEHAND_BROWSER_SOCKET}")
        runtime.apply_config(Config())
        self.assertEqual(json.loads(path.read_bytes()), {"hooks": {"post_turn": ["mine"]}})

    def test_freehand_owned_defaults_yield_to_customized_and_identical_user_entries(self):
        """A user can take over the local bell, replace the server, or supply an identical hook."""
        from agent_box import freehand_settings

        home = paths.FREEHAND_HOME
        home.mkdir(parents=True)
        path = home / "config.json"
        saved = self._enabled()
        saved.box.browser.enabled = True
        saved.host.notifications = config_module.NotificationsConfig(True, "token", "42")
        path.write_text('{"hooks":{"post_turn":[]},"mcp_servers":{}}')
        runtime.apply_config(saved)
        data = json.loads(path.read_bytes())
        self.assertEqual(data["notify"], "off")
        runtime.apply_config(Config())
        self.assertEqual(json.loads(path.read_bytes()), {"hooks": {"post_turn": []}, "mcp_servers": {}})
        path.write_text(json.dumps(data))
        runtime.apply_config(saved)
        runtime.apply_config(Config())
        self.assertEqual(json.loads(path.read_bytes()), data)
        path.write_text("{}")
        runtime.apply_config(saved)
        data = json.loads(path.read_bytes())
        data["notify"] = "bell"
        data["mcp_servers"]["agent_box_browser"] = {"command": "my-browser"}
        data["hooks"]["post_turn"] = [{"command": freehand_settings.NOTIFY_COMMAND, "timeout_s": 6}]
        path.write_text(json.dumps(data))
        report = runtime.apply_config(saved)
        self.assertTrue(any("preserved" in line and "agent_box_browser" in line for line in report))
        runtime.apply_config(Config())
        self.assertEqual(json.loads(path.read_bytes()), data)

    def test_failed_codex_notification_write_does_not_complete_package_application(self):
        """A transient integration write failure must retry on an unchanged package."""
        from agent_box import claude_settings
        saved = self._enabled()
        saved.host.notifications.enabled = True
        saved.host.notifications.telegram_token = "123456:fixture"
        saved.host.notifications.telegram_chat_id = "42"
        config_module.save_config(saved)
        marker = upgrades.APPLIED_PACKAGE
        writer = claude_settings.write_shared_json

        def fail_codex(path, *args, **kwargs):
            if path == runtime.CODEX_HOME / "hooks.json":
                raise OSError("denied")
            return writer(path, *args, **kwargs)

        with mock.patch.object(upgrades, "in_session", return_value=False):
            with mock.patch.object(claude_settings, "write_shared_json", side_effect=fail_codex):
                with self.assertRaisesRegex(AgentBoxError, "preserved .*hooks.json"):
                    upgrades.reconcile()
            self.assertFalse(marker.exists())
            upgrades.reconcile()
            self.assertTrue(marker.exists())
            hooks = json.loads((runtime.CODEX_HOME / "hooks.json").read_bytes())
            self.assertEqual(hooks["hooks"]["Stop"], [codex_settings.NOTIFY_HOOK])

    def test_failed_codex_config_read_does_not_complete_package_application(self):
        """Read access recovery must trigger a retry without requiring another upgrade."""
        saved = self._enabled()
        saved.host.notifications.enabled = True
        config_module.save_config(saved)
        path = runtime.CODEX_HOME / "config.toml"
        path.parent.mkdir(parents=True)
        original = 'model = "fixture"\n'
        path.write_text(codex_settings.NOTIFY_BLOCK + original)
        with mock.patch.object(upgrades, "in_session", return_value=False):
            with mock.patch.object(codex_settings, "read_shared_file", side_effect=PermissionError("denied")):
                with self.assertRaisesRegex(AgentBoxError, "Cannot read Codex config"):
                    upgrades.reconcile()
            self.assertFalse(upgrades.APPLIED_PACKAGE.exists())
            upgrades.reconcile()
            self.assertTrue(upgrades.APPLIED_PACKAGE.exists())
            self.assertEqual(path.read_text(), original)
            hooks = json.loads((runtime.CODEX_HOME / "hooks.json").read_bytes())
            self.assertEqual(hooks["hooks"]["Stop"], [codex_settings.NOTIFY_HOOK])

    def test_a_save_that_raced_a_running_cli_is_applied_again(self):
        """Retry against the editor's bytes and keep a persistent conflict eligible for a later refresh."""
        config = self._fully_enabled()
        config_module.save_config(config)
        exchange = atomicio._exchange_files
        settings = self.claude / "settings.json"
        notify = runtime.CODEX_HOME / "config.toml"
        notify.parent.mkdir(parents=True)
        notify.write_text('notify = ["custom"]\n')
        for path in (settings, runtime.CODEX_HOME / "hooks.json"):
            path.parent.mkdir(parents=True, exist_ok=True)
            for persistent in (False, True):
                settings.write_text("{}")
                path.write_text("{}")
                writes = 0

                def save(staged, destination):
                    nonlocal writes
                    if destination == path:
                        writes += 1
                        if persistent or writes == 1:
                            path.write_text(json.dumps({"editor": writes}))
                    exchange(staged, destination)

                with (self.subTest(path=path, persistent=persistent),
                      mock.patch.object(atomicio, "_exchange_files", side_effect=save),
                      mock.patch.object(runtime, "warn") as warn, mock.patch("time.sleep")):
                    if persistent:
                        with (mock.patch.object(upgrades, "in_session", return_value=False),
                              mock.patch.object(cli.sys, "argv", ["agent-box", "config", "apply"]),
                              contextlib.redirect_stderr(io.StringIO()) as log, self.assertRaises(SystemExit) as result):
                            cli.main()
                        self.assertEqual(result.exception.code, 1)
                        self.assertRegex(log.getvalue(), "changed during apply.*agent-box config apply")
                        output = log.getvalue()
                        self.assertFalse(upgrades.APPLIED_PACKAGE.exists())
                        self.assertEqual(writes, 3)
                        self.assertEqual(json.loads(path.read_text()), {"editor": 3})
                    else:
                        output = "\n".join(runtime.apply_config(config))
                        if path == settings:
                            self.assertIn(f"skills updated in {self.shared}", output)
                        self.assertEqual(writes, 2)
                        merged = json.loads(path.read_text())
                        self.assertEqual(merged["editor"], 1)
                        self.assertIn("Stop", merged["hooks"])
                    self.assertEqual(output.count(f"preserved custom Codex notify in {notify}"), 1)
                    if path != settings:
                        self.assertEqual(output.count(f"reconciled {settings}"), 1)
                    self.assertEqual(sum("trying again" in str(call) for call in warn.call_args_list), writes - 1)

    def test_desktop_retry_reports_menus_already_updated_before_a_later_save(self):
        """Retrying the second menu cannot rediscover a change already made in the first."""
        config = Config()
        first, second = self.root / "desktop", self.root / "other-desktop"
        profiles = {}
        for directory in (first, second):
            directory.mkdir()
            paths.herdr_programs(directory).write_text("{}")
            profiles[directory] = (directory / "marker", {})
        for enabled in (True, False):
            config.host.herdr_desktop = enabled
            with (self.subTest(enabled=enabled), self.editor_save(paths.herdr_programs(second)),
                  mock.patch.object(runtime.herdr, "remembered_registrations", return_value=profiles)):
                report = runtime.apply_config(config, desktop_only=True, desktop_app_dir=first)
                for directory in (first, second):
                    self.assertEqual(report.count(f"updated Herdr Desktop launch entries in {paths.herdr_programs(directory)}"), 1)

    def test_provider_error_reports_do_not_hide_a_single_editor_save(self):
        """An edit during the first read can be merged before reporting an incomplete refresh."""
        config = self._fully_enabled()
        config.workflow.delegation_grant = True
        config.box.tools.groups["freehand"] = True
        grant = self.claude / "CLAUDE.md"
        hooks = paths.agy_hooks_path()
        freehand = paths.FREEHAND_HOME / "config.json"
        for path in (grant, hooks, freehand):
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("{}")
        # Disabling Desktop gives its independent cleanup pass the first read of hooks.json.
        for target, expected, desktop in ((grant, "BEGIN AGENT-BOX delegation", True), (hooks, agy_settings.NOTIFY_KEY, True),
                                          (freehand, "post_turn", True), (hooks, agy_settings.NOTIFY_KEY, False)):
            config.host.herdr_desktop = desktop
            with self.subTest(path=target, desktop=desktop), self.editor_save(target, contents=b'{"editor": true}'):
                runtime.apply_config(config)
                self.assertIn('"editor": true', target.read_text())
                self.assertIn(expected, target.read_text())

    def test_antigravity_maintenance_rechecks_busy_receipts_and_idle_browser_registrations(self):
        """A concurrent save can finish while cleanup is waiting. Recheck ownership on retry."""
        root = paths.agy_state_root(self.state, "0123456789abcdef")
        root.mkdir(parents=True)
        runtime.mark_agy_box_setup(root, "b" * 64)
        receipt = root / agy_settings.WORKSPACE_SETUP
        registry = self._temporary_agy_browser(root)
        with self.editor_save(registry, receipt) as warn, self.inspect_agy_box(root) as container:
            runtime.apply_config(Config())
            self.assertEqual(receipt.read_text().strip(), container["Id"])
            self.assertEqual(json.loads(registry.read_text()), {"mcpServers": {"mine": {"command": "/mine"}}})
            self.assertIn(str(registry), str(warn.call_args_list))
        with self.editor_save(receipt), mock.patch.object(runtime, "agy_workspace_inventory", return_value=[]):
            runtime.apply_config(Config())
            self.assertFalse(receipt.exists())

    def test_a_customized_profile_does_not_delay_every_apply(self):
        """An owner edit needs a decision and cannot be cleared by a retry."""
        with (mock.patch("agent_box.agent_profiles.sync", side_effect=ProfileRefreshError("kept")) as sync,
              self.assertRaises(ProfileRefreshError)):
            runtime.apply_config(Config())
        sync.assert_called_once()

    def test_a_competing_profile_writer_only_delays_apply_while_it_holds_the_directory(self):
        """A workspace has no host package lock. Recheck the shared lock before writing any roles."""
        directory = runtime.CODEX_HOME / "agents"
        directory.mkdir(parents=True)
        profile = directory / "ab-worker-1.toml"
        fd = os.open(directory, os.O_DIRECTORY)
        self.addCleanup(os.close, fd)
        fcntl.flock(fd, fcntl.LOCK_EX)
        with (mock.patch("time.sleep") as pause, mock.patch.object(runtime, "warn"),
              self.assertRaisesRegex(ProfileRefreshError, "busy")):
            runtime.apply_config(self._fully_enabled())
        self.assertEqual(pause.call_count, 2)
        self.assertFalse(profile.exists())
        with (mock.patch("time.sleep", side_effect=lambda _: fcntl.flock(fd, fcntl.LOCK_UN)) as pause,
              mock.patch.object(runtime, "warn")):
            runtime.apply_config(self._fully_enabled())
        pause.assert_called_once()
        self.assertIn("chosen-model", profile.read_text())

    def test_a_profile_save_before_reconciliation_rechecks_ownership(self):
        """A single save must leave the user's edit in place without deferring every native role."""
        config = self._fully_enabled()
        runtime.apply_config(config)
        path = runtime.CODEX_HOME / "agents/ab-worker-1.toml"
        marker = path.with_name(path.name + ".agent-box")
        with self.editor_save(path), mock.patch("time.sleep", side_effect=lambda _: marker.unlink()):
            report = runtime.apply_config(Config())
        self.assertIn(f"Preserved user-owned or edited agent profile: {path}", report)
        self.assertIn("chosen-model", path.read_text())
        with self.editor_save(path, contents=b"# mine\n"):
            report = runtime.apply_config(config)
        self.assertIn(f"Preserved user-owned or edited agent profile: {path}", report)
        self.assertEqual(path.read_bytes(), b"# mine\n")

    def test_a_profile_saved_unchanged_during_publication_is_still_updated(self):
        """An editor's save of the same bytes replaces the inode, but ownership is unchanged."""
        from agent_box import agent_profiles
        config = self._fully_enabled()
        runtime.apply_config(config)
        path = runtime.CODEX_HOME / "agents/ab-worker-1.toml"
        config.workflow.worker.tiers["1"][0]["model"] = "next-model"
        write = agent_profiles.write_shared_text
        pending = [path.name]

        def save_first(target, *args, **kwargs):
            if target.name in pending:
                pending.remove(target.name)
                copy = path.with_suffix(".save")
                copy.write_bytes(path.read_bytes())
                copy.replace(path)
            return write(target, *args, **kwargs)

        with (mock.patch.object(agent_profiles, "write_shared_text", save_first), mock.patch("time.sleep"),
              mock.patch.object(runtime, "warn")):
            runtime.apply_config(config)
        self.assertFalse(pending)
        self.assertIn("next-model", path.read_text())

    def test_a_later_failure_keeps_independent_profile_and_desktop_errors_visible(self):
        """A broken menu, native profile or Codex config must not hide an earlier repair."""
        config = self._fully_enabled()
        config_module.save_config(config)
        toml = runtime.CODEX_HOME / "config.toml"
        toml.parent.mkdir(parents=True)
        toml.write_text("model = [\n")
        hooks = paths.agy_hooks_path()
        hooks.parent.mkdir(parents=True)
        hooks.write_text("[")
        with (mock.patch.object(upgrades, "in_session", return_value=False),
              contextlib.redirect_stderr(io.StringIO()) as log):
            upgrades.before_launch()
            with self.assertRaises(AgentBoxError) as failure:
                upgrades.reconcile(force=True)
        for message in (log.getvalue(), str(failure.exception)):
            self.assertIn(str(toml), message)
            self.assertIn(str(hooks), message)
        self.assertFalse(upgrades.APPLIED_PACKAGE.exists())
        with (mock.patch("agent_box.agent_profiles.sync", side_effect=ProfileRefreshError("role problem")),
              self.assertRaisesRegex(ProfileRefreshError, "role problem") as failure):
            runtime.apply_config(config)
        self.assertIn(str(hooks), str(failure.exception))
        self.assertIn(str(toml), str(failure.exception))

    def test_a_desktop_failure_keeps_collected_repairs_from_all_earlier_steps(self):
        """Desktop registration errors and failed host checks can precede a fatal hook error."""
        config = self._fully_enabled()
        config.host.herdr_desktop = True
        toml = runtime.CODEX_HOME / "config.toml"
        toml.parent.mkdir(parents=True)
        toml.write_text("model = [\n")
        profile = paths.agy_state_root(self.state, "0123456789abcdef")
        profile.mkdir(parents=True)
        self.claude.mkdir(parents=True)
        settings = self.claude / "settings.json"
        settings.write_text("[")
        with (mock.patch.object(runtime.herdr, "remembered_registrations",
                                side_effect=lambda *args, errors: errors.append("broken registration") or {}),
              self.assertRaises(HerdrApplyError) as failure):
            runtime.apply_config(config)
        message = str(failure.exception)
        for detail in (str(toml), "Podman is unavailable", "broken registration", str(settings)):
            self.assertIn(detail, message)
        with (mock.patch.object(runtime, "sync_tracker_runtime", side_effect=PermissionError(13, "Permission denied")),
              self.assertRaises(AgentBoxError) as failure):
            upgrades.reconcile(force=True)
        self.assertIn(str(toml), str(failure.exception))
        self.assertIn("Permission denied", str(failure.exception))

    def test_broken_codex_config_does_not_block_other_launches(self):
        """A Claude launch has no use for the Codex file, so its repair is deferred and retried, not demanded."""
        saved = self._enabled()
        config_module.save_config(saved)
        path = runtime.CODEX_HOME / "config.toml"
        path.parent.mkdir(parents=True)
        path.write_text("model = [\n")
        with (mock.patch.object(upgrades, "in_session", return_value=False),
              contextlib.redirect_stderr(io.StringIO()) as log):
            upgrades.before_launch()
        self.assertIn("Codex configuration refresh pending", log.getvalue())
        self.assertFalse(upgrades.APPLIED_PACKAGE.exists())
        self.assertEqual(path.read_text(), "model = [\n")

    def test_ordinary_package_refresh_completes_with_an_unchanged_claude_settings_link(self):
        """A user-owned link requires no write when its target already matches the host settings."""
        saved = Config()
        config_module.save_config(saved)
        self.claude.mkdir(parents=True)
        target = self.root / "owned-settings.json"
        target.write_bytes(b'{"statusLine":{"type":"command","command":"my-statusline"}}\n')
        original = target.read_bytes()
        stat = target.stat()
        link = self.claude / "settings.json"
        link.symlink_to(target)
        link_stat = link.lstat()
        with (mock.patch.object(upgrades, "in_session", return_value=False),
              mock.patch.object(paths, "STATE_ROOT", self.state)):
            self.assertIn("applied updated agent-box package", upgrades.reconcile())
            self.assertTrue(upgrades.APPLIED_PACKAGE.exists())
            with mock.patch.object(runtime, "apply_config", side_effect=AssertionError("reapplied unchanged package")):
                self.assertEqual(upgrades.reconcile(), [])
            with mock.patch.object(runtime, "apply_config", wraps=runtime.apply_config) as forced:
                # Forced application runs again and, with nothing to change, reports nothing.
                self.assertEqual(upgrades.reconcile(force=True), [])
            forced.assert_called_once()
        self.assertEqual(link.lstat().st_ino, link_stat.st_ino)
        self.assertEqual(link.readlink(), target)
        self.assertEqual(target.stat().st_ino, stat.st_ino)
        self.assertEqual(target.read_bytes(), original)

    def test_it_links_the_shared_tree_for_claude(self):
        runtime.apply_config(self._enabled())
        self.assertTrue((self.claude / "skills/ab-tracker").is_symlink())

    def test_the_link_switch_is_honoured(self):
        config = self._enabled()
        config.host.claude_skill_links = False
        runtime.apply_config(config)
        self.assertFalse((self.claude / "skills/ab-tracker").exists())

    def test_it_installs_the_status_line(self):
        runtime.apply_config(Config())
        settings = json.loads((self.claude / "settings.json").read_text())
        self.assertTrue(claude_settings.statusline_is_ours(settings))

    def test_the_status_line_override_is_honoured(self):
        """AGENT_BOX_STATUSLINE=0 applies everything except that one slot."""
        import os
        with mock.patch.dict(os.environ, {claude_settings.STATUSLINE_ENV: "0"}):
            report = runtime.apply_config(self._enabled())
        self.assertFalse((self.claude / "settings.json").exists())
        self.assertTrue(any("status line left untouched" in line for line in report))
        self.assertTrue((self.shared / "ab-tracker/SKILL.md").is_file())

    def test_it_renders_the_vikunja_credentials(self):
        runtime.apply_config(self._enabled())
        self.assertTrue((self.state / "runtime/tracker/config.json").is_file())

    def test_it_is_idempotent(self):
        runtime.apply_config(self._enabled())
        before = _tree(self.root)
        runtime.apply_config(self._enabled())
        self.assertEqual(_tree(self.root), before)
        self.assertTrue((self.shared / "ab-tracker/SKILL.md").is_file())

    def test_turning_an_integration_off_and_applying_again_removes_it(self):
        runtime.apply_config(self._enabled())
        runtime.apply_config(Config())
        self.assertFalse((self.shared / "ab-tracker").exists())
        self.assertFalse((self.state / "runtime/tracker").exists())

    def test_the_report_names_what_was_installed(self):
        report = " ".join(runtime.apply_config(self._enabled()))
        self.assertIn("ab-tracker", report)
        self.assertIn(str(self.claude / "settings.json"), report)

    def test_apply_report_never_opens_a_claude_settings_fifo(self):
        """Opening the path for a before/after comparison would wait indefinitely for a writer."""
        self.claude.mkdir(parents=True)
        settings = self.claude / "settings.json"
        os.mkfifo(settings)
        read_bytes = Path.read_bytes

        def guarded_read(path):
            self.assertNotEqual(path, settings, "unsafe read of the settings FIFO")
            return read_bytes(path)

        with (mock.patch.object(Path, "read_bytes", guarded_read),
              mock.patch("time.sleep") as pause,
              self.assertRaisesRegex(HerdrApplyError, "non-regular settings file")):
            runtime.apply_config(Config())
        pause.assert_not_called()
        self.assertTrue(settings.is_fifo())

    def test_a_repeated_apply_reports_no_change(self):
        """Naming untouched files and skills as applied hides the run that really changed something."""
        runtime.apply_config(self._enabled())
        self.assertEqual(runtime.apply_config(self._enabled()), [])

    def test_project_menu_inherits_main_but_saves_only_in_the_task_worktree(self):
        """Starting with an empty draft would detach the task from its tracker on save."""
        from agent_box import project_config

        main = self.root / ".agent-box.json"
        local = self.root / "task" / main.name
        local.parent.mkdir()
        inherited = {"tracker": {"project": "12"}, "workflow": {"auto_push": False}}
        project_config.save(main, inherited)
        original = main.read_bytes()

        def edit(config, *, project):
            return EditResult(config, project={**project, "box": {"browser": {"enabled": True}}})

        with (mock.patch.object(project_config, "project_path", return_value=local),
              mock.patch("agent_box.workflow_state.managed_main_checkout", return_value=self.root),
              mock.patch("agent_box.config_menu.edit", side_effect=edit)):
            cli.config_interactive(project=True)
        self.assertEqual(project_config.load(local), {**inherited, "box": {"browser": {"enabled": True}}})
        self.assertEqual(main.read_bytes(), original)

    def test_bad_hand_edits_name_the_setting_before_applying_integrations(self):
        """Neither fallback values nor invalid opt-ins may reach the integration writer."""
        for path, value in (
            ("workflow.auto_push", "false"),
            ("workflow.enabled", 1),
            ("credentials.github.config", "true"),
            ("agents.host_env.api_keys", []),
            ("host.notifications.telegram_token", {"value": "private-marker"}),
            ("workflow.review.max_files", "5"),
            ("workflow.review.ignored_paths", ["docs/**", 1]),
            ("workflow.cleanup_ignored_paths", ["target/**", 1]),
            ("workflow.worker.models", [{"provider": "codex", "model": ["private-marker"], "speed": "fast"}]),
            ("workflow.merge_mode", ""),
            ("agents.default", "private-marker"),
            ("host.personal_browser.browser", "private-marker"),
            ("host.personal_browser.profiles", ["Profiles/private-marker"]),
            ("host.notifications", {"telegram_control": True, "telegram_user_id": "@private-marker"}),
            ("host.notifications", {"telegram_control": True, "telegram_user_id": "7", "telegram_chat_id": "@private-marker"}),
            ("tracker.provider", "private-marker"),
            ("tracker.connections.vikunja.token", False),
            ("tracker.connections.vikunja.url", "https://me:private-marker@tasks.example"),
            ("agents.proxy.url", "https://me:private-marker@proxy.example"),
            ("workflow.review.policy", "private-marker"),
            ("workflow.reserve_percent", 100),
            ("agents.codex.native_agent_wait.interval_seconds", 0),
            ("box.network.mode", "private-marker"),
            ("box.k3s.ready_timeout", "60"),
            ("box.env.set", {"NAME": ["private-marker"]}),
            ("credentials.kubernetes.files", ["../private-marker"]),
            ("agents.external_apis.lab.enabled", True),
        ):
            data = value
            for key in reversed(path.split(".")):
                data = {key: data}
            original = json.dumps({"version": config_module.VERSION, **data})
            config_module.CONFIG_FILE.write_text(original)
            with self.subTest(path=path), mock.patch.object(runtime, "apply_config", return_value=[]) as apply:
                with self.assertRaises(AgentBoxError) as raised:
                    cli.config_apply()
                self.assertIn(path, str(raised.exception))
                self.assertNotIn("private-marker", str(raised.exception))
                apply.assert_not_called()
                self.assertFalse(upgrades.APPLIED_PACKAGE.exists())
                self.assertEqual(config_module.CONFIG_FILE.read_text(), original)

    def test_config_apply_applies_the_saved_configuration(self):
        """The one command for a config.json somebody edited by hand."""
        config_module.save_config(self._enabled())
        cli.config_apply()
        self.assertTrue((self.shared / "ab-tracker/SKILL.md").is_file())

    def test_config_apply_acknowledges_a_silent_tracker_refresh(self):
        """A changed tracker token reaches the runtime even when no integration reports a change."""
        config = self._enabled()
        runtime.apply_config(config)
        config.tracker.connections["vikunja"].token = "renewed"
        config_module.save_config(config)
        with contextlib.redirect_stdout(io.StringIO()) as output:
            cli.config_apply()
        self.assertIn("renewed", (runtime.TRACKER_RUNTIME_DIR / "config.json").read_text())
        self.assertEqual(output.getvalue(), "agent-box: configuration applied\n")

    def test_first_funes_opt_in_in_a_host_session_saves_the_choice_and_defers_home_selection(self):
        before = Config()
        config_module.save_config(before)
        snapshot = runtime.session_runtime(before, container=False)
        enabled = Config()
        enabled.agents.funes = True
        default, override = self.root / "default", self.root / "project"
        with (mock.patch.dict(os.environ, {"AGENT_BOX_RUNTIME_CONFIG": str(snapshot)}),
              mock.patch.multiple(paths, FUNES_HOME=override, DEFAULT_FUNES_HOME=default),
              mock.patch("agent_box.config_menu.edit", return_value=EditResult(enabled)),
              mock.patch.object(runtime, "MANAGED_SKILLS_SOURCE", runtime.PACKAGE_ROOT / "skills"),
              mock.patch.object(runtime.funes, "_install") as install,
              self.assertRaisesRegex(runtime.funes.FunesRefreshError, "deferred.*config apply.*outside agent-box")):
            cli.config_interactive()
        self.assertTrue(config_module.load_config().agents.funes)
        install.assert_not_called()
        self.assertFalse(default.exists())
        self.assertFalse(override.exists())
        self.assertFalse(paths.funes_root().exists())

    def test_rendered_host_apply_names_skipped_funes_setup_even_when_no_other_changes_are_reported(self):
        """An agent session cannot retry provisioning or infer a trusted FUNES_HOME."""
        saved = Config()
        saved.agents.funes = True
        config_module.save_config(saved)
        snapshot = runtime.session_runtime(saved, container=False)
        with (mock.patch.dict(os.environ, {"AGENT_BOX_RUNTIME_CONFIG": str(snapshot)}),
              mock.patch.object(runtime.funes, "reconcile") as setup,
              mock.patch.object(runtime, "MANAGED_SKILLS_SOURCE", runtime.PACKAGE_ROOT / "skills"),
              contextlib.redirect_stdout(io.StringIO())):
            cli.config_apply()
            with contextlib.redirect_stdout(io.StringIO()) as output:
                cli.config_apply()
        setup.assert_not_called()
        self.assertIn("Antigravity settings and Funes setup", output.getvalue())
        self.assertIn("agent-box config apply from a host terminal outside agent-box", output.getvalue())
        self.assertNotIn("configuration applied", output.getvalue())

    def test_saved_defaults_make_setup_available_without_workflow(self):
        """A regular session can discover setup after the first save, even on a tracker-free host."""
        with (mock.patch.object(upgrades, "in_session", return_value=False),
              mock.patch("agent_box.personal_config.used", return_value=False),
              mock.patch.object(runtime, "MANAGED_SKILLS_SOURCE", runtime.PACKAGE_ROOT / "skills")):
            self.assertEqual(upgrades.reconcile(), [])
            self.assertEqual(list(self.shared.iterdir()), [])
            config_module.save_config(Config())
            upgrades.reconcile()
        skill = self.shared / "ab-setup/SKILL.md"
        self.assertTrue(skill.is_file())
        self.assertTrue((self.shared / "ab-setup/board-preparation.md").is_file())
        self.assertEqual((self.claude / "skills/ab-setup/SKILL.md").resolve(), skill)
        self.assertEqual({entry.name for entry in self.shared.iterdir()}, {"ab-setup", "ab-kubernetes"})  # Its tool is on by default.

    def test_config_apply_reports_an_incomplete_integration(self):
        """Turning Vikunja on without a URL must not look like it worked."""
        broken = Config()
        broken.tracker.enabled = True
        errors = io.StringIO()
        config_module.save_config(broken)
        with contextlib.redirect_stderr(errors):
            cli.config_apply()
        self.assertIn("warning", errors.getvalue())

    def test_config_apply_in_a_session_refreshes_skills_and_leaves_host_sections_alone(self):
        """The 2026-09-13 incident: applying from a box must not remove host integrations."""
        config = self._fully_enabled()
        config.workflow.delegation_grant = True
        with contextlib.redirect_stderr(io.StringIO()):
            runtime.apply_config(config)
        self.assertTrue((runtime.CODEX_HOME / "AGENTS.md").is_file())
        self.assertTrue((self.claude / "CLAUDE.md").is_file())
        # Every kind of artifact the incident lost, present before the session apply.
        self.assertTrue((self.shared / "ab-tracker/SKILL.md").is_file())
        self.assertTrue((self.shared / "ab-tracker/.agent-box-managed.json").is_file())
        self.assertTrue((self.claude / "skills/ab-tracker").is_symlink())
        self.assertTrue((self.claude / "settings.json").is_file())
        codex_hooks = json.loads((self.root / "home/.codex/hooks.json").read_text())["hooks"]
        self.assertIn(codex_settings.NOTIFY_HOOK, codex_hooks["Stop"])
        self.assertTrue((self.root / "home/.codex/agents/ab-worker-1.toml").is_file())
        (self.shipped / "ab-tracker/SKILL.md").write_text("# vikunja v2\n")
        snapshot = self.root / "session/config.json"
        snapshot.parent.mkdir(parents=True)
        rendered = json.loads((runtime.TRACKER_RUNTIME_DIR / "config.json").read_bytes())
        self.assertIs(rendered["workflow"]["delegation_grant"], True)
        # A session launched before opt-in must not revoke the host's newer grant.
        rendered["workflow"]["delegation_grant"] = False
        snapshot.write_text(json.dumps(rendered))
        before = _tree(self.root)
        saved = self.root / "host/config.json"  # never mounted inside a session box
        output = io.StringIO()
        with mock.patch.dict(os.environ, {"AGENT_BOX_RUNTIME_CONFIG": str(snapshot)}), \
             mock.patch.object(config_module, "CONFIG_FILE", saved), \
             contextlib.redirect_stderr(io.StringIO()), contextlib.redirect_stdout(output):
            cli.config_apply()
        self.assertEqual((self.shared / "ab-tracker/SKILL.md").read_text(), "# vikunja v2\n")
        after = _tree(self.root)
        changed = {name for name in set(before) | set(after) if before.get(name) != after.get(name)}
        # Only the refreshed skill moved: notifications, hooks, status line,
        # credentials, PATH and Claude links stayed exactly as the host left them.
        self.assertEqual(changed, {
            "home/.agents/skills/ab-tracker/SKILL.md",
            "home/.agents/skills/ab-tracker/.agent-box-managed.json",
        })
        self.assertIn(f"applying the rendered session configuration {snapshot}", output.getvalue())
        self.assertIn("Host-only integrations are untouched", output.getvalue())
        self.assertIn("Funes setup", output.getvalue())

    def test_session_apply_renders_shared_profiles_from_the_saved_layer_not_a_project_overlay(self):
        """Profiles live in the host-backed agent homes and are matched against saved lists at launch.

        Rendering one repository's overlaid list into them made a launch hand a
        pick to a profile that runs another model.
        """
        from agent_box import project_config
        config = self._fully_enabled()
        with contextlib.redirect_stderr(io.StringIO()):
            runtime.apply_config(config)
        profile = self.root / "home/.codex/agents/ab-worker-1.toml"
        before = profile.read_text()
        self.assertIn("chosen-model", before)
        overlaid = project_config.apply(config, {"workflow": {"worker": {"tiers": {"1": [
            {"provider": "codex", "model": "project-model", "effort": "medium", "speed": "inherit", "api_provider": ""}]}}}})
        with contextlib.redirect_stderr(io.StringIO()):
            runtime.apply_config(overlaid, session=True)
        self.assertEqual(profile.read_text(), before)

    def test_interactive_config_refuses_in_the_same_session(self):
        """The menu edits the saved file, which a session box does not mount."""
        snapshot = self.root / "session/config.json"
        snapshot.parent.mkdir(parents=True)
        snapshot.write_text(json.dumps(self._enabled().to_dict()))
        saved = self.root / "host/config.json"
        errors = io.StringIO()
        with mock.patch.dict(os.environ, {"AGENT_BOX_RUNTIME_CONFIG": str(snapshot)}), \
             mock.patch.object(config_module, "CONFIG_FILE", saved), \
             mock.patch("agent_box.config_menu.edit", side_effect=AssertionError("menu opened")), \
             mock.patch.object(runtime, "apply_config", side_effect=AssertionError("session apply")), \
             contextlib.redirect_stderr(errors), self.assertRaises(SystemExit):
            cli.config_interactive()
        self.assertIn("refusing to edit", errors.getvalue())

    def test_interactive_config_still_opens_when_the_saved_file_is_present(self):
        """A host session on the real host has the file; the menu must still open."""
        config = self._enabled()
        saved = self.root / "host/config.json"
        saved.parent.mkdir(parents=True)
        saved.write_text(json.dumps(config.to_dict()))
        snapshot = self.root / "session/config.json"
        snapshot.parent.mkdir(parents=True)
        snapshot.write_text(json.dumps(config.to_dict()))
        output = io.StringIO()
        with mock.patch.dict(os.environ, {"AGENT_BOX_RUNTIME_CONFIG": str(snapshot)}), \
             mock.patch.object(config_module, "CONFIG_FILE", saved), \
             mock.patch("agent_box.config_menu.edit", return_value=None), \
             contextlib.redirect_stdout(output):
            cli.config_interactive()
        self.assertIn("Configuration unchanged.", output.getvalue())

    def test_rendered_box_with_visible_saved_config_cannot_apply_desktop_settings(self):
        """An explicit bind of the global config does not turn a workspace into the host."""
        saved, snapshot = self.root / "saved.json", self.root / "rendered.json"
        config = self._enabled()
        config.workflow.delegation_grant = True
        saved.write_text(json.dumps(config.to_dict()))
        snapshot.write_text(saved.read_text())
        with (mock.patch.dict(os.environ, {"AGENT_BOX_RUNTIME_CONFIG": str(snapshot)}),
              mock.patch.object(config_module, "CONFIG_FILE", saved),
              mock.patch.object(runtime, "inside_box", return_value=True),
              mock.patch.object(runtime, "apply_desktop_settings", side_effect=AssertionError("host settings writer")),
              contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO())):
            cli.config_apply()
        self.assertFalse((runtime.CODEX_HOME / "AGENTS.md").exists())
        self.assertFalse((self.claude / "CLAUDE.md").exists())

    def test_box_without_rendered_snapshot_refuses_to_apply_a_mounted_host_config(self):
        """Clearing the snapshot variable inside a real workspace must never enable host writers."""
        with (mock.patch.dict(os.environ), mock.patch.object(runtime, "inside_box", return_value=True),
              mock.patch.object(cli, "load_config", side_effect=AssertionError("read host config")),
              contextlib.redirect_stderr(io.StringIO()) as errors, self.assertRaises(SystemExit)):
            os.environ.pop("AGENT_BOX_RUNTIME_CONFIG", None)
            cli.config_apply()
        self.assertIn("requires a rendered session configuration", errors.getvalue())

    def test_config_apply_still_applies_when_the_saved_file_is_present(self):
        """A host session on the real host keeps applying: the file is mounted there."""
        config = self._enabled()
        saved = self.root / "host/config.json"
        saved.parent.mkdir(parents=True)
        saved.write_text(json.dumps(config.to_dict()))
        snapshot = self.root / "session/config.json"
        snapshot.parent.mkdir(parents=True)
        snapshot.write_text(json.dumps(config.to_dict()))
        output = io.StringIO()
        with mock.patch.dict(os.environ, {"AGENT_BOX_RUNTIME_CONFIG": str(snapshot)}), \
             mock.patch.object(config_module, "CONFIG_FILE", saved), \
             contextlib.redirect_stdout(output):
            cli.config_apply()
        self.assertTrue((self.shared / "ab-tracker/SKILL.md").is_file())
        self.assertIn("skills updated", output.getvalue())
        self.assertNotIn("rendered session configuration", output.getvalue())

    def test_apply_is_the_only_config_verb_that_writes(self):
        """`config show` and `config check` are questions, not actions."""
        with mock.patch.object(cli, "config_apply") as apply_config:
            with self.assertRaises(SystemExit):
                cli.config_command(["nonsense"])
        self.assertFalse(apply_config.called)


class LaunchAppliesNothingTests(unittest.TestCase):
    """The whole point of keeping applying out of the launch path."""

    def _launch(self, config: Config, tmp: Path):
        workspace = Workspace(tmp, tmp)
        with mock.patch.object(runtime.host_podman, "require"), \
             mock.patch.object(runtime, "resolve_workspace", return_value=workspace), \
             mock.patch.object(runtime, "ensure_state_dirs"), \
             mock.patch.object(runtime, "POLICY_RUNTIME_DIR", tmp / "runtime/policy"), \
             mock.patch.object(runtime, "ensure_refresh_token"), \
             mock.patch.object(runtime, "load_config", return_value=config), \
             mock.patch.object(runtime, "ensure_workspace_image", return_value="sha256:test-image"), \
             mock.patch.object(runtime, "existing_workspace_spec", return_value=None), \
             mock.patch.object(runtime, "launch_in_workspace_container", return_value=0), \
             self.assertRaises(SystemExit):
            runtime.runtime_main(["claude"], runtime.PACKAGE_ROOT)

    def test_a_launch_installs_no_skill_and_writes_no_settings(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            claude, shared = root / "claude", root / "agents/skills"
            shared.mkdir(parents=True)
            shipped = root / "shipped"
            (shipped / "ab-tracker").mkdir(parents=True)
            (shipped / "ab-tracker/SKILL.md").write_text("# vikunja\n")
            config = Config()
            config.tracker.enabled = True
            with mock.patch.multiple(
                runtime, CLAUDE_HOME=claude, AGENT_SKILLS_DIR=shared,
                MANAGED_SKILLS_SOURCE=shipped, TRACKER_RUNTIME_DIR=root / "runtime/tracker",
                WORKFLOW_STATE=root / "workflow",
            ):
                self._launch(config, root)
            self.assertFalse((shared / "ab-tracker").exists())
            self.assertFalse((claude / "settings.json").exists())

    def test_a_launch_calls_no_apply(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            with mock.patch.object(runtime, "apply_config") as apply_config:
                self._launch(Config(), root)
            apply_config.assert_not_called()


if __name__ == "__main__":
    unittest.main()
