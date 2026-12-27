import subprocess
import tempfile
import unittest
from contextlib import nullcontext
from pathlib import Path
import os
from unittest import mock

from agent_box import runtime, project_config
from agent_box.config import effective_config
from agent_box.launch_options import LaunchOptions
from agent_box.errors import AgentBoxError
from agent_box.mounts import MountSpec
from agent_box.workspace import Workspace


class WorkspaceContainerIdentityTests(unittest.TestCase):
    def test_temporary_directory_sharing_requires_an_explicit_mount(self):
        """Even old settings must leave /tmp private; explicit file access remains available."""
        config = runtime.Config.from_dict({'box': {'host_tmp': True}})
        workspace = Workspace(Path('/project'), Path('/project'))
        # The suite's temporary home lives under /tmp; a real home never does.
        with (mock.patch.object(runtime, 'XDG_CACHE_HOME', runtime.HOST_HOME / '.cache'),
              mock.patch.object(runtime.paths, 'FREEHAND_HOME', Path('/home/user/.freehand'))):
            normal = runtime.build_mounts(workspace, [], runtime.PACKAGE_ROOT, config)
            self.assertNotIn('type=bind,src=/tmp,dst=/tmp', normal)
            for read_only in (False, True):
                with self.subTest(read_only=read_only):
                    mounts = runtime.build_mounts(
                        workspace, [MountSpec(Path('/tmp'), read_only)], runtime.PACKAGE_ROOT, config)
                    expected = 'type=bind,src=/tmp,dst=/tmp' + (',ro=true' if read_only else '')
                    self.assertEqual(mounts.count(expected), 1)

    def test_canonical_workspace_has_a_stable_collision_safe_container_name(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            first = Workspace(root / "a" / "project", root / "a" / "project")
            second = Workspace(root / "b" / "project", root / "b" / "project")
            first.host_root.mkdir(parents=True)
            second.host_root.mkdir(parents=True)

            first_name = runtime.workspace_container_name(first)
            self.assertEqual(first_name, runtime.workspace_container_name(first))
            self.assertNotEqual(first_name, runtime.workspace_container_name(second))
            self.assertTrue(first_name.startswith("agent-box-project-"))
            self.assertLessEqual(len(first_name), 63)

    def test_weird_workspace_name_is_safe_for_podman(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "weird name_[]!"
            root.mkdir()
            name = runtime.workspace_container_name(Workspace(root, root))
        self.assertRegex(name, r"^[a-z0-9][a-z0-9_.-]*$")

    def test_different_workspaces_render_distinct_git_and_cli_snapshot_sources(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            first_root = root / "first"
            second_root = root / "second"
            first_root.mkdir()
            second_root.mkdir()
            config = runtime.Config()
            script_dir = runtime.PACKAGE_ROOT
            first = runtime.workspace_container_spec(
                Workspace(first_root, first_root), [], script_dir, config,
            )
            second = runtime.workspace_container_spec(
                Workspace(second_root, second_root), [], script_dir, config,
            )

            def source_for(spec, destination):
                mount = next(arg for arg in spec.create_argv if f"dst={destination}" in arg)
                return mount.split("src=", 1)[1].split(",", 1)[0]

            self.assertNotEqual(
                source_for(first, runtime.HOST_HOME / ".config/git"),
                source_for(second, runtime.HOST_HOME / ".config/git"),
            )
            self.assertNotEqual(
                source_for(first, runtime.HOST_HOME / ".config/gh"),
                source_for(second, runtime.HOST_HOME / ".config/gh"),
            )
            self.assertNotEqual(
                source_for(first, runtime.HOST_HOME / ".config/glab-cli"),
                source_for(second, runtime.HOST_HOME / ".config/glab-cli"),
            )


class WorkspaceContainerLifecycleTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        state = Path(self.tmp.name) / "state"
        for patch in (
            mock.patch.object(runtime, "STATE_ROOT", state),
            mock.patch.object(runtime, "BUILD_STATE", state / "build"),
            mock.patch.object(runtime, "TRACKER_RUNTIME_DIR", state / "runtime/tracker"),
            mock.patch.object(runtime, "POLICY_RUNTIME_DIR", state / "runtime/policy"),
            mock.patch.object(runtime, "WORKFLOW_STATE", state / "workflow"),
            mock.patch.object(runtime, "inside_box", return_value=False),
            mock.patch.object(runtime, "CLAUDE_HOME", state / "claude"),
            mock.patch.object(runtime, "CODEX_HOME", state / "codex"),
            mock.patch.object(runtime, "XDG_CACHE_HOME", state / "cache"),
            mock.patch.object(runtime, "NOTIFY_CREDENTIALS", state / "runtime/notify.json"),
            mock.patch.object(runtime, "container_has_keeper", return_value=True),
            mock.patch.object(runtime, "image_tool_groups", return_value=None),
            # No nested Podman volume exists; its lifecycle has its own tests.
            mock.patch.object(runtime, "_nested_podman_volume_owner", return_value=None),
        ):
            patch.start()
            self.addCleanup(patch.stop)
        root = Path(self.tmp.name) / "project"
        root.mkdir()
        self.workspace = Workspace(root, root)
        self.config = runtime.Config()
        self.script_dir = runtime.PACKAGE_ROOT
        self.spec = runtime.workspace_container_spec(self.workspace, [], self.script_dir, self.config)

    def _container(self, state="running", base_hash=None, extra_mounts_hash=None):
        return {"State": {"Status": state}, "Config": {"Labels": {
            runtime.WORKSPACE_CONTAINER_LABEL: "true",
            runtime.WORKSPACE_RUNTIME_LABEL: runtime.runtime_bundle.identity(self.script_dir),
            runtime.WORKSPACE_CONTAINER_WORKSPACE_LABEL: self.spec.workspace_id,
            runtime.WORKSPACE_CONTAINER_SCHEMA_LABEL: runtime.WORKSPACE_CONTAINER_SCHEMA,
            runtime.WORKSPACE_CONTAINER_POLICY_LABEL: self.spec.policy_id,
            runtime.WORKSPACE_CONTAINER_BASE_CONFIG_LABEL: base_hash or self.spec.base_config_hash,
            runtime.WORKSPACE_CONTAINER_EXTRA_MOUNTS_LABEL: extra_mounts_hash or self.spec.extra_mounts_hash,
        }}}

    def _live_box(self, config=None, extra_mounts=()):
        config = config or self.config
        spec = runtime.workspace_container_spec(self.workspace, list(extra_mounts), self.script_dir, config)
        policy = runtime.workspace_box_policy(spec)
        spec.runtime_state.root.mkdir(parents=True, exist_ok=True)
        runtime.atomic_write_json(runtime.box_policy_path(spec.runtime_state.root), policy, 0o600)
        container = self._container(base_hash=spec.base_config_hash, extra_mounts_hash=spec.extra_mounts_hash)
        container["Config"]["Labels"][runtime.WORKSPACE_CONTAINER_POLICY_LABEL] = spec.policy_id
        container["Config"]["Labels"][runtime.WORKSPACE_CONTAINER_ACCESS_LABEL] = runtime.workspace_access_hash(policy)
        container.update(Id="live-container-id", Image="sha256:creation-image", HostConfig={"Devices": [], "NetworkMode": "host" if config.box.network.mode == "host" else "pasta", "PortBindings": {}})
        container["Config"]["CreateCommand"] = spec.create_argv
        source, destination, _ = policy["session_mount"]
        container["Mounts"] = [{"Source": source, "Destination": destination, "RW": False},
                               *[{"Type": "bind", "Source": str(m.path), "Destination": str(m.path), "RW": not m.read_only}
                                 for m in extra_mounts]]
        if config.box.links.enabled:
            directory = str(runtime.links.directory(spec.workspace_id))
            container["Mounts"].append({"Type": "bind", "Source": directory, "Destination": directory, "RW": False})
        return container, policy

    def test_claude_telegram_credentials_are_masked_for_shared_and_disposable_boxes(self):
        """Every box must keep the host bot credential hidden, including shell launches."""
        directory = runtime.CLAUDE_HOME / "channels/telegram"
        mask = f"--security-opt=mask={directory}"
        self.assertNotIn(mask, self.spec.create_argv)
        self.assertFalse(directory.parent.exists())
        directory.mkdir(parents=True)
        credential = directory / ".env"
        credential.write_text("TELEGRAM_BOT_TOKEN=fixture\n")

        spec = runtime.workspace_container_spec(self.workspace, [], self.script_dir, self.config)
        with (mock.patch.object(runtime, "prepare_container_lifetime_state"),
              mock.patch.object(runtime, "protect_mounts")):
            disposable = runtime.container_argv(self.workspace, [], self.script_dir, ["bash"],
                                                self.config)

        self.assertIn(mask, spec.create_argv)
        self.assertIn(mask, disposable)
        self.assertIn(f"type=bind,src={runtime.CLAUDE_HOME},dst={runtime.CLAUDE_HOME}", spec.create_argv)
        self.assertNotEqual(self.spec.base_config_hash, spec.base_config_hash)
        self.assertEqual(credential.read_text(), "TELEGRAM_BOT_TOKEN=fixture\n")

    def test_shared_box_join_requires_the_mask_when_the_directory_appears(self):
        """A box started before host bot setup must be restarted before another client joins."""
        container, _ = self._live_box()
        home = runtime.CLAUDE_HOME
        container["Config"]["Env"] = [f"CLAUDE_CONFIG_DIR={home}"]
        (home / "channels/telegram").mkdir(parents=True)
        with (mock.patch.object(runtime, "CLAUDE_HOME", home.with_name("another-profile")),
              mock.patch.object(runtime, "inspect_workspace_container", return_value=container)):
            admitted = runtime.existing_workspace_spec(self.workspace, LaunchOptions())
            with self.assertRaisesRegex(AgentBoxError, "Claude Telegram credential mask.*agent-box stop"):
                runtime.ensure_workspace_container(admitted)

        container, _ = self._live_box()
        with (mock.patch.object(runtime, "inspect_workspace_container", return_value=container),
              mock.patch.object(runtime, "protect_mounts")):
            admitted = runtime.existing_workspace_spec(self.workspace, LaunchOptions())
            runtime.ensure_workspace_container(admitted)

    def test_funes_on_join_uses_the_box_profiles_and_per_launch_overrides(self):
        """A new host shell can have different accounts from the box it joins."""
        container, _ = self._live_box()
        codex = self.workspace.cwd / "original"
        selected = self.workspace.cwd / "selected"
        container["State"]["Pid"] = os.getpid()
        container["Config"]["Env"] = [f"CODEX_HOME={codex}", "CLAUDE_CONFIG_DIR=/previous", "TOKEN=secret"]
        self.config.agents.funes = True
        with (mock.patch.object(runtime.host_podman, "require"),
              mock.patch.object(runtime, "resolved_workspace", return_value=self.workspace),
              mock.patch.object(runtime, "load_config", return_value=self.config),
              mock.patch.object(runtime, "linked_common_directory", return_value=None),
              mock.patch.object(project_config, "load", return_value={}),
              mock.patch("agent_box.personal_config.current", return_value=({}, [])),
              mock.patch.object(runtime, "inspect_workspace_container", return_value=container),
              mock.patch.object(runtime, "ensure_state_dirs"),
              mock.patch.object(runtime, "ensure_refresh_token"),
              mock.patch.object(runtime, "warn"),
              mock.patch.object(runtime.funes, "launch", side_effect=AgentBoxError("refresh")) as refresh,
              self.assertRaisesRegex(AgentBoxError, "refresh")):
            runtime.runtime_main(["claude"], self.script_dir, LaunchOptions(env=[("CLAUDE_CONFIG_DIR", str(selected))]))
        self.assertEqual(refresh.call_args.kwargs["profiles"], {"CODEX_HOME": codex, "CLAUDE_CONFIG_DIR": selected})
        self.assertEqual(refresh.call_args.kwargs["running"]["State"]["Pid"], os.getpid())
        self.assertNotIn("secret", repr(refresh.call_args.kwargs))

    def test_join_refuses_a_running_box_from_a_different_installed_runtime(self):
        """A new install must not combine its protocol with a live old Python bundle."""
        container, _ = self._live_box()
        container["Config"]["Labels"][runtime.WORKSPACE_RUNTIME_LABEL] = "old-runtime"
        with mock.patch.object(runtime, "inspect_workspace_container", return_value=container):
            with self.assertRaisesRegex(AgentBoxError, "different agent-box runtime.*agent-box stop"):
                runtime.existing_workspace_spec(self.workspace, LaunchOptions())

    def test_existing_and_last_minute_paused_boxes_refuse_admission_without_removal(self):
        """A paused box still owns its panes and the admitted creation policy."""
        box = self._container(state="paused")
        with (mock.patch.object(runtime, "inspect_workspace_container", return_value=box),
              mock.patch.object(runtime, "remove_workspace_container_then_confirm_absent") as remove):
            with self.assertRaisesRegex(AgentBoxError, "box is paused"):
                runtime.existing_workspace_spec(self.workspace, LaunchOptions())
            with self.assertRaisesRegex(AgentBoxError, "box is paused"):
                runtime.ensure_workspace_container(self.spec)
        remove.assert_not_called()

    def test_join_retains_nested_podman_with_rootless_device_binding(self):
        """The owned box's policy must survive a rootless inspection that omits its device."""
        config = runtime.Config()
        config.box.tools.groups["podman"] = True
        with (mock.patch.object(runtime, "image_tool_groups", return_value=["podman"]),
              mock.patch.object(runtime, "nested_podman_args", return_value=["--device=/dev/net/tun"])):
            container, creation_policy = self._live_box(config)
            self.assertEqual(container["HostConfig"]["Devices"], [])
            with mock.patch.object(runtime, "inspect_workspace_container", return_value=container):
                spec = runtime.existing_workspace_spec(self.workspace, LaunchOptions())
                self.assertTrue(spec.creation_config.box.tools.groups["podman"])
                self.assertEqual(spec.creation_config._box_policy, creation_policy)
                container["Config"]["CreateCommand"] = []
                without_device = runtime.existing_workspace_spec(self.workspace, LaunchOptions())
                self.assertFalse(without_device.creation_config.box.tools.groups["podman"])

    def test_temporary_host_network_requires_explicit_authorization_on_every_join(self):
        """An ordinary invocation must not inherit a previous session's wider localhost access."""
        config = runtime.Config()
        config.box.network.mode = "host"
        container, _ = self._live_box(config)
        with mock.patch.object(runtime, "inspect_workspace_container", return_value=container), \
             mock.patch.object(runtime, "runtime_config_base", return_value=runtime.Config()), \
             mock.patch.object(project_config, "load", return_value={}):
            with self.assertRaisesRegex(AgentBoxError, "network.*agent-box stop"):
                runtime.existing_workspace_spec(self.workspace, LaunchOptions())
            first = runtime.existing_workspace_spec(self.workspace, LaunchOptions(network="host"))
            second = runtime.existing_workspace_spec(self.workspace, LaunchOptions(network="host"))
            self.assertEqual(first.admitted_id, second.admitted_id)
            with self.assertRaises(AgentBoxError):
                runtime.existing_workspace_spec(self.workspace, LaunchOptions(network="default"))
            container["HostConfig"]["NetworkMode"] = "pasta"
            with self.assertRaisesRegex(AgentBoxError, "expected host"):
                runtime.existing_workspace_spec(self.workspace, LaunchOptions(network="host"))

    def test_changed_k3s_ports_join_the_running_box_unless_it_exposes_more(self):
        """A saved port edit can wait for the next box; an exposure the owner withdrew cannot be joined."""
        for published, refused in (("8080:80", False), ("0.0.0.0:8080:80", True)):
            config = runtime.Config()
            config.box.k3s.enabled = True
            config.box.k3s.ports = [published]
            with self.subTest(published=published), \
                 mock.patch.object(runtime.k3s, "api_port", return_value=41234):
                container, _ = self._live_box(config)
                saved = runtime.Config()
                saved.box.k3s.enabled = True
                with mock.patch.object(runtime, "inspect_workspace_container", return_value=container), \
                     mock.patch.object(runtime, "runtime_config_base", return_value=saved), \
                     mock.patch.object(project_config, "load", return_value={}), \
                     mock.patch.object(runtime, "joined_cluster_endpoint", return_value=None), \
                     mock.patch.object(runtime.networking, "inspection_problem", return_value=None), \
                     mock.patch.object(runtime, "warn") as warn:
                    if refused:
                        with self.assertRaisesRegex(AgentBoxError, "no longer allow"):
                            runtime.existing_workspace_spec(self.workspace, LaunchOptions())
                    else:
                        self.assertIsNotNone(runtime.existing_workspace_spec(self.workspace, LaunchOptions()))
                        self.assertIn("keeps its k3s published ports", warn.call_args.args[0])

    def test_join_refuses_unrequested_lan_publications_and_host_forwards(self):
        """Only an omitted loopback publication can be inherited without fresh authorization."""
        for setting, mapping, flag in (("ports", "0.0.0.0:8080:80", "--publish"),
                                       ("host_ports", "5432:15432", "--host-port")):
            config = runtime.Config()
            setattr(config.box.network, setting, [mapping])
            container, _ = self._live_box(config)
            with (self.subTest(setting=setting),
                  mock.patch.object(runtime, "inspect_workspace_container", return_value=container),
                  mock.patch.object(runtime, "runtime_config_base", return_value=runtime.Config()),
                  mock.patch.object(project_config, "load", return_value={}),
                  self.assertRaisesRegex(AgentBoxError, flag)):
                runtime.existing_workspace_spec(self.workspace, LaunchOptions())

    def test_join_reuses_an_omitted_loopback_publication_and_names_explicit_conflicts(self):
        """An existing local listener is reusable, while changing ports needs a new box."""
        config = runtime.Config()
        config.box.network.ports = ["8080:80"]
        container, _ = self._live_box(config)
        container["HostConfig"]["PortBindings"] = {"80/tcp": [{"HostIp": "127.0.0.1", "HostPort": "8080"}]}
        with (mock.patch.object(runtime, "inspect_workspace_container", return_value=container),
              mock.patch.object(runtime, "runtime_config_base", return_value=runtime.Config()),
              mock.patch.object(project_config, "load", return_value={})):
            omitted = runtime.existing_workspace_spec(self.workspace, LaunchOptions())
            same = runtime.existing_workspace_spec(self.workspace, LaunchOptions(publish=["8080:80"]))
            self.assertEqual(omitted.admitted_id, same.admitted_id)
            self.assertEqual(omitted.creation_config.box.network.ports, ["8080:80"])
            with self.assertRaisesRegex(AgentBoxError, "--no-publish conflicts"):
                runtime.existing_workspace_spec(self.workspace, LaunchOptions(publish=[]))
            with self.assertRaisesRegex(AgentBoxError, "Run plain agent-box"):
                runtime.existing_workspace_spec(self.workspace, LaunchOptions(network="host"), plain_launch=True)

    def test_saved_host_network_authorizes_join_but_explicit_default_requires_restart(self):
        """Saved user opt-in is sufficient; withdrawing it cannot alter other running sessions."""
        config = runtime.Config()
        config.box.network.mode = "host"
        container, _ = self._live_box(config)
        with mock.patch.object(runtime, "inspect_workspace_container", return_value=container), \
             mock.patch.object(runtime, "runtime_config_base", return_value=config), \
             mock.patch.object(project_config, "load", return_value={}):
            self.assertIsNotNone(runtime.existing_workspace_spec(self.workspace, LaunchOptions()))
            with self.assertRaisesRegex(AgentBoxError, "network.*agent-box stop"):
                runtime.existing_workspace_spec(self.workspace, LaunchOptions(network="default"))

    def test_narrowed_k3s_publication_requires_stop_instead_of_retaining_lan_exposure(self):
        """Shared sidecar mappings need renewed agreement just like workspace mappings."""
        config = runtime.Config()
        config.box.k3s.enabled = True
        config.box.k3s.ports = ["0.0.0.0:8080:80"]
        with mock.patch.object(runtime.k3s, "api_port", return_value=24443):
            container, policy = self._live_box(config)
        changed = runtime.Config.from_dict(config.to_dict())
        changed.box.k3s.ports = ["8080:80"]
        with mock.patch.object(runtime, "inspect_workspace_container", return_value=container), \
             mock.patch.object(runtime, "runtime_config_base", return_value=changed), \
             mock.patch.object(project_config, "load", return_value={}), \
             mock.patch.object(runtime.k3s, "running_instance", return_value=("sidecar", "start")), \
             mock.patch.object(runtime.k3s, "api_port", return_value=24443):
            with self.assertRaisesRegex(AgentBoxError, "k3s.*ports.*stop"):
                runtime.existing_workspace_spec(self.workspace, LaunchOptions())
            policy["box"]["k3s"]["ports"] = changed.box.k3s.ports
            runtime.atomic_write_json(runtime.box_policy_path(self.spec.runtime_state.root), policy, 0o600)
            with self.assertRaisesRegex(AgentBoxError, "access.*agent-box stop"):
                runtime.existing_workspace_spec(self.workspace, LaunchOptions())

    def test_join_commands_use_box_access_and_new_process_policy_after_saved_config_changes(self):
        """A shell or new agent must not remove a neighbour's selected logins."""
        original = runtime.Config()
        original.workflow.enabled = original.tracker.enabled = True
        original.credentials.registries.enabled = True
        original.credentials.registries.hosts = ["original.example"]
        original.credentials.kubernetes.enabled = True
        original.credentials.kubernetes.files = ["original.yaml"]
        original.credentials.cloud.enabled = True
        original.credentials.cloud.yc = ["original"]
        original.credentials.cloud.aws = ["aws-original"]
        original.credentials.git.full_config = original.credentials.github.config = original.credentials.gitlab.config = True
        original.box.links.enabled = True
        original.box.tools.groups["yc"] = True
        original.box.tools.groups["aws"] = True
        original.box.k3s.enabled = True
        original.box.k3s.lifetime = "box"
        with mock.patch.object(runtime.k3s, "api_port", return_value=12345):
            container, policy = self._live_box(original)
        changed = runtime.Config()
        changed.agents.default = "codex"
        changed.workflow.enabled = True
        changed.workflow.review.policy = "off"
        changed.box.k3s.lifetime = "persistent"
        changed.credentials.kubernetes.files = ["different.yaml"]
        changed.credentials.cloud.yc = ["different"]
        changed.credentials.cloud.aws = ["aws-different"]
        commands = ((["shell", "-c", "true"], ""), (["doctor"], ""), (["claude", "--version"], ""),
                    (["codex", "--version"], ""), ([], ""), (["claude", "--version"], "synthetic"),
                    (["codex", "--version"], "synthetic"))
        for args, api in commands:
            with self.subTest(args=args), \
                 mock.patch.object(runtime.host_podman, "require"), \
                 mock.patch.object(runtime, "resolve_workspace", return_value=self.workspace), \
                 mock.patch.object(runtime, "load_config", return_value=changed), \
                 mock.patch.object(project_config, "load", return_value={}), \
                 mock.patch.object(runtime, "inspect_workspace_container", return_value=container), \
                 mock.patch.object(runtime.k3s, "running_instance", return_value=("sidecar", "start")), \
                 mock.patch.object(runtime.k3s, "api_port", return_value=12345), \
                 mock.patch("agent_box.external_launch.selected_model"), \
                 mock.patch.object(runtime, "external_command", side_effect=lambda command, *args, **kwargs: command), \
                 mock.patch.object(runtime, "prepare_k3s") as prepare, \
                 mock.patch.object(runtime, "ensure_workspace_image", side_effect=AssertionError("join queried image tag")), \
                 mock.patch.object(runtime, "browser_session", return_value=None), \
                 mock.patch.object(runtime, "tmux_enabled", return_value=False), \
                 mock.patch.object(runtime, "invocation_env", return_value=([], {})), \
                 mock.patch.object(runtime, "launch_in_workspace_container", return_value=0) as launch, \
                 self.assertRaises(SystemExit) as exited:
                runtime.runtime_main(args, self.script_dir, api_provider=api)
            self.assertEqual(exited.exception.code, 0)
            prepare.assert_not_called()
            spec = launch.call_args.args[0]
            if prepare_invocation := launch.call_args.kwargs.get("prepare_invocation"):
                with mock.patch.object(runtime, "running_box_checkout", return_value=None), \
                        mock.patch.object(runtime, "invocation_env", return_value=([], {})):
                    command, env, _, _ = prepare_invocation()
            else:
                _, _, command, env, _ = launch.call_args.args
            self.assertEqual(spec.admitted_id, "live-container-id")
            self.assertEqual(command[0], "bash" if args and args[0] in {"shell", "doctor"} else "claude" if args and args[0] == "claude" else "codex")
            path = Path(next(item.split("=", 1)[1] for item in env if item.startswith("AGENT_BOX_RUNTIME_CONFIG=")))
            source, destination, _ = policy["session_mount"]
            path = Path(source) / path.relative_to(destination)
            with mock.patch.dict(os.environ, {"AGENT_BOX_RUNTIME_CONFIG": str(path)}), \
                 mock.patch.object(project_config, "load", return_value={"box": {"k3s": {"enabled": False}}}):
                snapshot = effective_config()
            self.assertEqual(snapshot.credentials.registries.hosts, ["original.example"])
            self.assertEqual(snapshot.credentials.kubernetes.files, ["original.yaml"])
            self.assertEqual(snapshot.credentials.cloud.yc, ["original"])
            self.assertEqual(snapshot.credentials.cloud.aws, ["aws-original"])
            self.assertTrue(snapshot.credentials.git.full_config)
            self.assertTrue(snapshot.credentials.github.config)
            self.assertTrue(snapshot.credentials.gitlab.config)
            self.assertTrue(snapshot.box.links.enabled)
            self.assertEqual(snapshot.box.k3s.lifetime, "box")
            self.assertTrue(snapshot.box.k3s.enabled)
            self.assertEqual(snapshot.workflow.review.policy, "off")
            if args == ["doctor"]:
                self.assertIn("AGENT_BOX_IMAGE=sha256:creation-image", env)
                self.assertIn("AGENT_BOX_K3S=1", env)

    def test_join_rechecks_cluster_under_the_admission_lock(self):
        """A keeper can survive a sidecar exit or a restart on the same API port."""
        self.config.box.k3s.enabled = True
        sidecar = {"Id": "original", "State": {"Status": "running", "StartedAt": "first"}}
        with (mock.patch.object(runtime.k3s, "api_port", return_value=12345) as port,
              mock.patch.object(runtime.k3s, "inspect", return_value=sidecar) as inspect):
            container, _ = self._live_box(self.config)
            with mock.patch.object(runtime, "inspect_workspace_container", return_value=container):
                spec = runtime.existing_workspace_spec(self.workspace, LaunchOptions())
                for current, api in ((None, 12345), (dict(sidecar, Id="other"), 12345),
                                     (dict(sidecar, State=dict(sidecar["State"], StartedAt="second")), 12345),
                                     (sidecar, 23456), (sidecar, 12345)):
                    port.return_value = api
                    inspect.return_value = current
                    unchanged = current == sidecar and api == 12345
                    with (self.subTest(sidecar=current, port=api),
                          mock.patch.object(runtime.host_k3s, "record_box", side_effect=AgentBoxError("admitted")) as admit,
                          mock.patch.object(runtime, "cleanup_workspace_container_if_idle"),
                          mock.patch.object(runtime.subprocess, "Popen") as spawn,
                          self.assertRaisesRegex(AgentBoxError, "admitted" if unchanged else "k3s")):
                        runtime.launch_in_workspace_container(spec, self.workspace)
                    self.assertEqual(admit.called, unchanged)
                    spawn.assert_not_called()

    def test_join_refreshes_only_creation_selections_and_retains_broker_and_k3s_policy(self):
        """Refreshing an old selection is allowed; switching a neighbour's access is not."""
        original = runtime.Config()
        original.credentials.kubernetes.enabled = True
        original.credentials.kubernetes.files = ["kept.yaml"]
        original.box.links.enabled = True
        container, _ = self._live_box(original)
        with mock.patch.object(runtime, "inspect_workspace_container", return_value=container):
            spec = runtime.existing_workspace_spec(self.workspace, LaunchOptions())
        process = mock.Mock()
        process.poll.return_value = None
        process.wait.return_value = 0
        with mock.patch.object(runtime, "inspect_workspace_container", return_value=container), \
             mock.patch.object(runtime, "prepare_container_lifetime_state") as seed, \
             mock.patch.object(runtime, "confirm_k3s") as confirm, \
             mock.patch.object(runtime.links, "reattach") as reattach, \
             mock.patch.object(runtime.links, "ensure") as ensure, \
             mock.patch.object(runtime.registries, "sync", return_value=[]) as registry, \
             mock.patch.object(runtime.kubeconfigs, "sync", return_value=[]) as kube, \
             mock.patch.object(runtime.cloud, "sync", return_value=[]) as cloud, \
             mock.patch.object(runtime.subprocess, "Popen", return_value=process), \
             mock.patch.object(runtime, "container_has_workloads", return_value=True), \
             mock.patch.object(runtime, "cleanup_workspace_container_if_idle"), \
             mock.patch.object(runtime, "release_k3s") as release:
            self.assertEqual(runtime.launch_in_workspace_container(spec, self.workspace, ["bash"], []), 0)
        seed.assert_not_called()
        confirm.assert_not_called()
        ensure.assert_not_called()
        reattach.assert_called_once_with(spec.workspace_id, spec.name)
        self.assertEqual(kube.call_args.args[0].credentials.kubernetes.files, ["kept.yaml"])
        self.assertIs(registry.call_args.args[0], spec.creation_config)
        self.assertIs(cloud.call_args.args[0], spec.creation_config)
        self.assertIs(release.call_args.args[1], spec.creation_config)

    def _box_with_desktop_links(self, *, open_browser):
        links = runtime.links
        self.enterContext(mock.patch.object(links, "LINKS_RUNTIME_DIR", Path(self.tmp.name) / "links"))
        self.config.box.links.enabled = True
        self.config.box.links.open_browser = open_browser
        container, _ = self._live_box()
        self.enterContext(mock.patch.object(runtime, "inspect_workspace_container", return_value=container))
        spec = runtime.existing_workspace_spec(self.workspace, LaunchOptions())
        links.prepare(spec.workspace_id)
        local = {"desktop": True, "ssh": "", "ssh_port": 22, "coder": ""}
        with mock.patch.object(links, "remote_context", return_value=local), mock.patch.object(links, "ping", return_value=True):
            links.ensure(spec.workspace_id, spec.name, self.config.box.links)
        self.enterContext(mock.patch.object(runtime, "container_has_workloads", return_value=True))
        self.enterContext(mock.patch.object(runtime, "cleanup_workspace_container_if_idle"))
        return spec, local

    def test_remote_join_must_withdraw_stale_desktop_access_if_the_context_save_fails(self):
        """A broker already serving the box reads its opening policy again for each URL."""
        links = runtime.links
        spec, local = self._box_with_desktop_links(open_browser=True)
        path = links.context_file(spec.workspace_id)
        broker = links.Broker(spec.name, local, True, path)
        with (mock.patch.object(links, "remote_context", return_value={**local, "desktop": False}),
              mock.patch.object(links, "atomic_write_json", side_effect=OSError("disk full")),
              mock.patch.object(runtime.subprocess, "Popen") as launch,
              mock.patch.object(runtime, "warn") as warn):
            launch.return_value.wait.return_value = 0
            with (mock.patch.object(Path, "unlink", side_effect=PermissionError("read only")),
                  self.assertRaisesRegex(AgentBoxError, "host browser.*read only")):
                runtime.launch_in_workspace_container(spec, self.workspace, ["bash"], [])
            with (mock.patch.object(Path, "unlink", side_effect=PermissionError("read only")),
                  mock.patch.object(runtime.host_podman, "require"),
                  mock.patch.object(runtime.sys.stdin, "isatty", return_value=True),
                  mock.patch.object(runtime.sys.stdout, "isatty", return_value=True),
                  mock.patch.object(runtime, "resolved_workspace", return_value=self.workspace),
                  mock.patch.object(runtime, "tmux_sessions", return_value=["claude-9"]),
                  self.assertRaisesRegex(AgentBoxError, "host browser.*read only")):
                runtime.attach_main([])
            launch.assert_not_called()
            self.assertEqual(runtime.launch_in_workspace_container(spec, self.workspace, ["bash"], []), 0)
            self.assertIn("disk full", str(warn.call_args_list))
            with self.assertRaises(FileNotFoundError):
                broker.handle({"url": "https://example.invalid/"})
        links.endpoint(spec.workspace_id).touch()
        with (mock.patch.object(links, "remote_context", return_value=local),
              mock.patch.object(links, "ping", return_value=True),
              mock.patch.object(runtime.subprocess, "Popen") as launch):
            launch.return_value.wait.return_value = 0
            self.assertEqual(runtime.launch_in_workspace_container(spec, self.workspace, ["bash"], []), 0)
            with mock.patch.object(links, "Relay") as relay:
                broker.handle({"url": "http://127.0.0.1:42121/callback"})
                relay.assert_called_once()
            self.assertFalse(broker.context["desktop"], "a local join must not restore host opening for the remote session")
            launch.assert_called_once()

    def test_remote_join_can_keep_a_read_only_context_when_the_broker_cannot_open_links(self):
        """A broker started with browser opening disabled needs no desktop revocation."""
        links = runtime.links
        spec, _ = self._box_with_desktop_links(open_browser=False)
        with (mock.patch.object(links, "remote_context", return_value={"desktop": False}),
              mock.patch.object(links, "atomic_write_json", side_effect=OSError("read only")),
              mock.patch.object(Path, "unlink", side_effect=PermissionError("read only")),
              mock.patch.object(runtime.subprocess, "Popen") as launch, mock.patch.object(runtime, "warn") as warn):
            launch.return_value.wait.return_value = 0
            self.assertEqual(runtime.launch_in_workspace_container(spec, self.workspace, ["bash"], []), 0)
            self.assertIn("read only", str(warn.call_args_list))

    def test_explicit_shared_flags_match_existing_box_or_name_the_conflict(self):
        """Matching flags are useful for scripts; opposite access switches require a new box."""
        enabled = runtime.Config()
        enabled.credentials.registries.enabled = enabled.credentials.kubernetes.enabled = enabled.credentials.cloud.enabled = True
        enabled.credentials.registries.hosts = ["one"]
        enabled.credentials.kubernetes.files = ["one"]
        enabled.credentials.cloud.yc = ["one"]
        enabled.credentials.git.full_config = enabled.credentials.github.config = enabled.credentials.gitlab.config = enabled.box.links.enabled = True
        enabled.box.k3s.enabled = True
        for config, value in ((enabled, True), (runtime.Config(), False)):
            with mock.patch.object(runtime.k3s, 'api_port', return_value=24443):
                container, _ = self._live_box(config)
            for name in ("registries", "kubeconfigs", "cloud-profiles", "links", "git-config", "gh-config", "glab-config", "k3s"):
                with self.subTest(name=name, value=value), \
                     mock.patch.object(runtime, "runtime_config_base", return_value=enabled), \
                     mock.patch.object(runtime.k3s, "running_instance", return_value=("sidecar", "start")), \
                     mock.patch.object(runtime.k3s, "api_port", return_value=24443), \
                     mock.patch.object(runtime, "inspect_workspace_container", return_value=container):
                    self.assertIsNotNone(runtime.existing_workspace_spec(self.workspace, LaunchOptions(overrides={name: value})))
                    if name == "links" and not value:
                        continue  # A box without forwarding is joined with a warning.
                    with self.assertRaisesRegex(AgentBoxError, f"{name}.*agent-box stop"):
                        runtime.existing_workspace_spec(self.workspace, LaunchOptions(overrides={name: not value}))

    def test_join_with_empty_credential_selections_warns_without_activating_old_choices(self):
        """An empty selection needs no mount, even if the box remembers unused names or switches."""
        flags = ("registries", "kubeconfigs", "cloud-profiles")
        for enabled in (False, True):
            original = runtime.Config()
            credentials = original.credentials
            credentials.registries.enabled = credentials.kubernetes.enabled = credentials.cloud.enabled = enabled
            if not enabled:
                credentials.registries.helm_repositories = ["old"]
                credentials.kubernetes.files = ["old"]
                credentials.cloud.aws = ["old"]
            container, _ = self._live_box(original)
            with (self.subTest(enabled=enabled), mock.patch.object(runtime, "runtime_config_base", return_value=runtime.Config()),
                  mock.patch.object(project_config, "load", return_value={}),
                  mock.patch.object(runtime, "inspect_workspace_container", return_value=container)):
                options = LaunchOptions(overrides=dict.fromkeys(flags, True))
                spec = runtime.existing_workspace_spec(self.workspace, options)
                config = runtime.launch_config(options, box_policy=spec.creation_config._box_policy)
                warnings = runtime.ineffective(config, options.overrides)
                for key in flags:
                    self.assertTrue(any(f"--{key} has nothing to forward" in line for line in warnings))
                self.assertFalse(config.credentials.registries.active or config.credentials.kubernetes.active
                                 or config.credentials.cloud.active)
                runtime.existing_workspace_spec(self.workspace, LaunchOptions(overrides=dict.fromkeys(flags, False)))

    def test_join_cannot_substitute_other_credentials_for_an_explicit_selection(self):
        """A matching switch cannot supply a missing profile, kubeconfig or registry login."""
        saved = runtime.Config()
        saved.credentials.registries.helm_repositories = ["wanted"]
        saved.credentials.kubernetes.files = ["wanted"]
        saved.credentials.cloud.aws = ["wanted"]
        original = runtime.Config()
        original.credentials.registries.enabled = original.credentials.kubernetes.enabled = original.credentials.cloud.enabled = True
        original.credentials.registries.hosts = ["other"]
        original.credentials.kubernetes.files = ["other"]
        original.credentials.cloud.yc = ["other"]
        container, _ = self._live_box(original)
        with (mock.patch.object(runtime, "runtime_config_base", return_value=saved),
              mock.patch.object(project_config, "load", return_value={}),
              mock.patch.object(runtime, "inspect_workspace_container", return_value=container)):
            for name in ("registries", "kubeconfigs", "cloud-profiles"):
                with self.subTest(name=name), self.assertRaisesRegex(AgentBoxError, f"{name}.*agent-box stop"):
                    runtime.existing_workspace_spec(self.workspace, LaunchOptions(overrides={name: True}))

    def test_box_cannot_rewrite_its_credential_grants_to_match_a_new_request(self):
        """A writable record cannot select new host logins or excuse a conflicting flag."""
        saved = runtime.Config()
        saved.credentials.kubernetes.files = ["requested"]
        for flag in ("kubeconfigs", "glab-config"):
            container, policy = self._live_box()
            if flag == "kubeconfigs":
                policy["credentials"]["kubernetes"].update(enabled=True, files=["requested"])
            else:
                policy["missing_snapshots"] = ["glab-config"]
            runtime.atomic_write_json(runtime.box_policy_path(self.spec.runtime_state.root), policy, 0o600)
            with (self.subTest(flag=flag), mock.patch.object(runtime, "runtime_config_base", return_value=saved),
                  mock.patch.object(runtime, "inspect_workspace_container", return_value=container),
                  self.assertRaisesRegex(AgentBoxError, "access.*agent-box stop")):
                runtime.existing_workspace_spec(self.workspace, LaunchOptions(overrides={flag: True}))

    def test_join_ignores_credential_order_except_for_yc_profile_precedence(self):
        """A different first available yc profile may direct commands to another account."""
        original = runtime.Config()
        credentials = original.credentials
        credentials.registries.enabled = credentials.kubernetes.enabled = credentials.cloud.enabled = True
        credentials.registries.hosts = ["one.example", "docker.io"]
        credentials.registries.helm_repositories = ["charts", "tools"]
        credentials.kubernetes.files = ["dev", "test"]
        credentials.cloud.aws = ["personal", "work"]
        credentials.cloud.yc = ["a", "b"]
        container, _ = self._live_box(original)
        saved = runtime.Config.from_dict(original.to_dict())
        saved.credentials.registries.hosts = ["index.docker.io", "one.example"]
        saved.credentials.registries.helm_repositories.reverse()
        saved.credentials.kubernetes.files.reverse()
        saved.credentials.cloud.aws.reverse()
        with (mock.patch.object(runtime, "runtime_config_base", return_value=saved),
              mock.patch.object(project_config, "load", return_value={}),
              mock.patch.object(runtime, "inspect_workspace_container", return_value=container)):
            for key in ("registries", "kubeconfigs", "cloud-profiles"):
                with self.subTest(key=key):
                    options = LaunchOptions(overrides={key: True})
                    joined = runtime.existing_workspace_spec(self.workspace, options)
                    self.assertEqual(joined.creation_config.credentials, credentials)
            saved.credentials.cloud.yc.reverse()
            with self.assertRaisesRegex(AgentBoxError, "cloud-profiles.*agent-box stop"):
                runtime.existing_workspace_spec(self.workspace, LaunchOptions(overrides={"cloud-profiles": True}))

    def test_explicit_mount_and_kvm_requests_are_checked_against_live_capabilities(self):
        """A matching subset of existing mounts can be requested without repeating all of them."""
        extra = Path(self.tmp.name) / "extra"
        extra.mkdir()
        other = Path(self.tmp.name) / "other"
        other.mkdir()
        child = other / "nested"
        child.mkdir()
        container, _ = self._live_box(extra_mounts=[MountSpec(extra, True), MountSpec(other, False)])
        with mock.patch.object(runtime, "inspect_workspace_container", return_value=container):
            self.assertIsNotNone(runtime.existing_workspace_spec(self.workspace, LaunchOptions(mounts=[f"{extra}:ro"])))
            self.assertIsNotNone(runtime.existing_workspace_spec(self.workspace, LaunchOptions(mounts=[str(child)])))
            with self.assertRaisesRegex(AgentBoxError, "--mount.*read-only.*writable") as failure:
                runtime.existing_workspace_spec(self.workspace, LaunchOptions(mounts=[f"{child}:ro"]), plain_launch=True)
            self.assertNotIn("plain agent-box", str(failure.exception))
            with self.assertRaisesRegex(AgentBoxError, "--mount.*agent-box stop"):
                runtime.existing_workspace_spec(self.workspace, LaunchOptions(mounts=[str(extra)]))
            container["HostConfig"]["Devices"] = [{"PathOnHost": "/dev/kvm"}]
            with self.assertRaisesRegex(AgentBoxError, "--no-kvm.*agent-box stop"):
                runtime.existing_workspace_spec(self.workspace, LaunchOptions(kvm=False))

    def test_join_rechecks_box_id_before_any_shared_refresh_or_exec(self):
        """A keeper exit between policy selection and admission must never execute in a replacement."""
        container, _ = self._live_box()
        with mock.patch.object(runtime, "inspect_workspace_container", return_value=container):
            spec = runtime.existing_workspace_spec(self.workspace, LaunchOptions())
        for replacement in (None, {**container, "Id": "replacement"}):
            with self.subTest(replacement=replacement), \
                 mock.patch.object(runtime, "inspect_workspace_container", return_value=replacement), \
                 mock.patch.object(runtime.registries, "sync") as sync, \
                 mock.patch.object(runtime.subprocess, "Popen") as process, \
                 self.assertRaisesRegex(runtime.LaunchRaced, "ended or changed"):
                runtime.launch_in_workspace_container(spec, self.workspace, ["bash"], [])
            sync.assert_not_called()
            process.assert_not_called()

    def test_box_created_after_lookup_refuses_before_replacing_the_winners_credentials(self):
        """Equal mounts do not make two different kubeconfig selections interchangeable."""
        first = runtime.Config()
        first.credentials.kubernetes.enabled = True
        first.credentials.kubernetes.files = ["first.yaml"]
        spec = runtime.workspace_container_spec(self.workspace, [], self.script_dir, first)
        winner = runtime.Config.from_dict(first.to_dict())
        winner.credentials.kubernetes.files = ["winner.yaml"]
        container, _ = self._live_box(winner)
        self.assertEqual(container["Config"]["Labels"][runtime.WORKSPACE_CONTAINER_BASE_CONFIG_LABEL], spec.base_config_hash)
        process = mock.Mock()
        process.poll.return_value = None
        process.wait.return_value = 0
        with mock.patch.object(runtime, "inspect_workspace_container", return_value=container), \
             mock.patch.object(runtime.registries, "sync", return_value=[]) as registry, \
             mock.patch.object(runtime.kubeconfigs, "sync", return_value=[]) as kube, \
             mock.patch.object(runtime.cloud, "sync", return_value=[]) as cloud, \
             mock.patch.object(runtime.subprocess, "Popen", return_value=process) as start, \
             mock.patch.object(runtime, "container_has_workloads", return_value=True), \
             mock.patch.object(runtime, "cleanup_workspace_container_if_idle"), \
             mock.patch.object(runtime, "release_k3s"), \
             self.assertRaisesRegex(runtime.LaunchRaced, "appeared"):
            runtime.launch_in_workspace_container(spec, self.workspace, ["bash"], [])
        registry.assert_not_called()
        kube.assert_not_called()
        cloud.assert_not_called()
        start.assert_not_called()

    def test_selection_refuses_foreign_container_without_touching_it(self):
        container, _ = self._live_box()
        container["Config"]["Labels"][runtime.WORKSPACE_CONTAINER_WORKSPACE_LABEL] = "other-workspace"
        with mock.patch.object(runtime, "inspect_workspace_container", return_value=container), \
             mock.patch.object(runtime, "remove_workspace_container_then_confirm_absent") as remove, \
             self.assertRaisesRegex(AgentBoxError, "foreign container"):
            runtime.existing_workspace_spec(self.workspace, LaunchOptions())
        remove.assert_not_called()

    def test_join_uses_the_actual_writable_workflow_bind_for_handoff_preparation(self):
        """Changing the next launch's environment cannot change the live container's mounted source."""
        subprocess.run(["git", "init", "-q", str(self.workspace.host_root)], check=True)
        container, _ = self._live_box()
        container["Mounts"].append({"Type": "bind", "Source": str(self.workspace.host_root),
                                    "Destination": str(self.workspace.host_root), "RW": True})
        root = self.workspace.host_root
        checkout = (root, root / ".git", root / ".git")
        source = root / "original-store"
        mount = {"Type": "bind", "Source": str(source), "Destination": str(runtime.CONTAINER_WORKFLOW_STATE), "RW": True}
        container["Mounts"].append(mount)
        with mock.patch.object(runtime, "inspect_workspace_container", return_value=container):
            self.assertEqual(runtime.workflow_mount_source(runtime.existing_workspace_spec(self.workspace, LaunchOptions()).binds, self.workspace.cwd, checkout), source)
            mount["RW"] = False
            self.assertIsNone(runtime.workflow_mount_source(runtime.existing_workspace_spec(self.workspace, LaunchOptions()).binds, self.workspace.cwd, checkout))

    def test_join_without_workflow_mount_keeps_entry_available_and_refuses_explicit_workflow(self):
        container, policy = self._live_box()
        changed = runtime.Config()
        changed.workflow.enabled = True
        with mock.patch.object(runtime, "load_config", return_value=changed), \
             mock.patch.object(project_config, "load", return_value={}):
            implicit = runtime.launch_config(LaunchOptions(), box_policy=policy)
            self.assertFalse(implicit.workflow.enabled)
            with self.assertRaisesRegex(AgentBoxError, "--review.*mount.*agent-box stop"):
                runtime.launch_config(LaunchOptions(overrides={"review": "always"}), box_policy=policy)

    def test_join_snapshot_uses_live_image_tools_and_the_new_process_browser_choice(self):
        """An installed browser need not start MCP; a missing tool must not be advertised."""
        container, _ = self._live_box()
        changed = runtime.Config()
        changed.box.browser.enabled = False
        changed.box.tools.groups["yc"] = True
        with mock.patch.object(runtime, "inspect_workspace_container", return_value=container), \
             mock.patch.object(runtime, "image_tool_groups", return_value=["browser", "kubernetes", "podman"]) as image:
            spec = runtime.existing_workspace_spec(self.workspace, LaunchOptions())
        image.assert_called_once_with("sha256:creation-image")
        with mock.patch.object(runtime, "load_config", return_value=changed), \
             mock.patch.object(project_config, "load", return_value={}):
            config = runtime.launch_config(LaunchOptions(), box_policy=spec.creation_config._box_policy)
            self.assertFalse(config.box.browser.active())
            self.assertFalse(config.box.tools.groups["yc"])
            self.assertFalse(config.box.tools.groups["podman"])
            self.assertTrue(config.box.tools.groups["kubernetes"])
            path = runtime.session_runtime(config, runtime_state=spec.runtime_state)
            with mock.patch.dict(os.environ, {"AGENT_BOX_RUNTIME_CONFIG": str(path)}):
                snapshot = effective_config()
            self.assertFalse(snapshot.box.browser.active())
            self.assertTrue(snapshot.box.tools.groups["kubernetes"])

    def test_join_keeps_creation_cache_mounts_after_saved_or_project_settings_change(self):
        """A second session may not change the shared cache underneath its live neighbour."""
        for retained in (False, True):
            with self.subTest(retained=retained):
                original = runtime.Config()
                original.box.persistent_cache = retained
                container, policy = self._live_box(original)
                self.assertEqual(policy["box"]["persistent_cache"], retained)
                with mock.patch.object(runtime, "inspect_workspace_container", return_value=container):
                    spec = runtime.existing_workspace_spec(self.workspace, LaunchOptions())
                changed = runtime.Config()
                changed.box.persistent_cache = not retained
                with mock.patch.object(runtime, "load_config", return_value=changed), \
                        mock.patch.object(project_config, "load", return_value={"box": {"persistent_cache": not retained}}):
                    joined = runtime.launch_config(LaunchOptions(), box_policy=spec.creation_config._box_policy)
                self.assertEqual(joined.box.persistent_cache, retained)

    def _create_command(self):
        # The creation outcome is added after seeding the planned mounts.
        return ["podman", "create", mock.ANY, *self.spec.create_argv[2:]]

    def test_first_launch_creates_then_starts_one_workspace_container(self):
        with mock.patch.object(runtime, "inspect_workspace_container", return_value=None), \
             mock.patch.object(runtime.subprocess, "run", return_value=mock.Mock(returncode=0, stderr="")) as run:
            runtime.ensure_workspace_container(self.spec)
        podman_calls = [call.args[0] for call in run.call_args_list if call.args[0][0] == "podman"]
        self.assertEqual(podman_calls, [self._create_command(), ["podman", "start", self.spec.name]])
        self.assertIn("--init", self.spec.create_argv)
        self.assertIn("--rm", self.spec.create_argv)
        self.assertEqual(self.spec.create_argv[-3], "bash")
        self.assertEqual(self.spec.create_argv[-2], str(runtime.KEEPER_PATH))

    def test_confirmed_absence_permits_snapshot_reseed_and_creation(self):
        with mock.patch.object(runtime, "workspace_container_exists", return_value=False), \
             mock.patch.object(runtime, "prepare_container_lifetime_state") as prepare, \
             mock.patch.object(runtime.subprocess, "run", return_value=mock.Mock(returncode=0, stderr="")) as run:
            runtime.ensure_workspace_container(self.spec)

        prepare.assert_called_once_with(
            self.spec.creation_config, runtime_state=self.spec.runtime_state, workflow_seed=self.spec.workflow_seed,
        )
        self.assertEqual(
            [call.args[0] for call in run.call_args_list],
            [self._create_command(), ["podman", "start", self.spec.name]],
        )

    def test_container_exists_operational_failure_fails_closed_before_reseed(self):
        with mock.patch.object(
            runtime.subprocess, "run", return_value=mock.Mock(returncode=125, stderr="storage failure"),
        ) as run, mock.patch.object(runtime, "prepare_container_lifetime_state") as prepare:
            with self.assertRaisesRegex(AgentBoxError, "could not determine workspace container state"):
                runtime.ensure_workspace_container(self.spec)

        prepare.assert_not_called()
        self.assertEqual([call.args[0] for call in run.call_args_list], [
            ["podman", "container", "exists", self.spec.name],
        ])

    def test_inspect_operational_failure_after_exists_fails_closed(self):
        responses = [
            mock.Mock(returncode=0, stdout="", stderr=""),
            mock.Mock(returncode=125, stdout="", stderr="inspect failed"),
            mock.Mock(returncode=0, stdout="", stderr=""),
        ]
        with mock.patch.object(runtime.subprocess, "run", side_effect=responses) as run, \
             mock.patch.object(runtime, "prepare_container_lifetime_state") as prepare:
            with self.assertRaisesRegex(AgentBoxError, "could not inspect workspace container"):
                runtime.ensure_workspace_container(self.spec)

        prepare.assert_not_called()
        self.assertEqual([call.args[0] for call in run.call_args_list], [
            ["podman", "container", "exists", self.spec.name],
            ["podman", "container", "inspect", self.spec.name],
            ["podman", "container", "exists", self.spec.name],
        ])

    def test_container_disappearing_between_exists_and_inspect_is_rechecked_before_creation(self):
        responses = [
            mock.Mock(returncode=0, stdout="", stderr=""),
            mock.Mock(returncode=125, stdout="", stderr="no such container"),
            mock.Mock(returncode=1, stdout="", stderr=""),
            mock.Mock(returncode=0, stdout="", stderr=""),
            mock.Mock(returncode=0, stdout="", stderr=""),
        ]
        with mock.patch.object(runtime.subprocess, "run", side_effect=responses) as run, \
             mock.patch.object(runtime, "prepare_container_lifetime_state") as prepare:
            runtime.ensure_workspace_container(self.spec)

        prepare.assert_called_once()
        self.assertEqual([call.args[0] for call in run.call_args_list], [
            ["podman", "container", "exists", self.spec.name],
            ["podman", "container", "inspect", self.spec.name],
            ["podman", "container", "exists", self.spec.name],
            self._create_command(),
            ["podman", "start", self.spec.name],
        ])

    def test_cleanup_query_failure_leaves_container_untouched(self):
        with mock.patch.object(runtime, "inspect_workspace_container", side_effect=AgentBoxError("query failed")), \
             mock.patch.object(runtime.subprocess, "run") as run:
            with self.assertRaisesRegex(AgentBoxError, "query failed"):
                runtime.cleanup_workspace_container_if_idle(self.spec.name, self.spec.runtime_state)
        run.assert_not_called()

    def test_idle_cleanup_stops_the_browser_for_an_exact_container_id(self):
        """A browser broker that exited early can leave a workspace-owned browser to collect."""
        box_id = "a" * 64
        state = self.spec.runtime_state
        (state.root / "browser").mkdir(parents=True)
        for box in (self._container("exited"), None):
            with (self.subTest(box_present=bool(box)),
                  mock.patch.object(runtime, "inspect_workspace_container", side_effect=[box, None]),
                  mock.patch.object(runtime.browser, "stop") as stop,
                  mock.patch.object(runtime.subprocess, "run", return_value=mock.Mock(returncode=0)) as remove):
                self.assertTrue(runtime.cleanup_workspace_container_if_idle(box_id, state))
            stop.assert_called_once_with(self.spec.workspace_id, "workspace")
            if box:
                remove.assert_called_once_with(["podman", "rm", "-f", box_id], text=True, capture_output=True)
            else:
                remove.assert_not_called()

    def test_stale_container_must_be_confirmed_absent_before_snapshot_reseed(self):
        stale = self._container("exited")
        with mock.patch.object(runtime, "inspect_workspace_container", side_effect=[stale, stale]), \
             mock.patch.object(runtime, "prepare_container_lifetime_state") as prepare, \
             mock.patch.object(runtime.subprocess, "run", return_value=mock.Mock(returncode=0, stderr="")) as run:
            with self.assertRaisesRegex(AgentBoxError, "container still exists after removal"):
                runtime.ensure_workspace_container(self.spec)

        prepare.assert_not_called()
        self.assertEqual([call.args[0] for call in run.call_args_list], [
            ["podman", "rm", "-f", self.spec.name],
        ])

    def test_ambiguous_keeper_query_refuses_to_admit_work_into_a_dying_box(self):
        with mock.patch.object(runtime, "inspect_workspace_container", return_value=self._container()), \
             mock.patch.object(runtime, "container_has_keeper", return_value=None), \
             mock.patch.object(runtime, "prepare_container_lifetime_state") as prepare, \
             mock.patch.object(runtime.subprocess, "run") as run:
            with self.assertRaisesRegex(AgentBoxError, "could not determine workspace keeper state"):
                runtime.ensure_workspace_container(self.spec)

        prepare.assert_not_called()
        run.assert_not_called()

    def test_exiting_keeper_rechecks_until_old_box_is_confirmed_absent(self):
        with mock.patch.object(runtime, "inspect_workspace_container", return_value=None), \
             mock.patch.object(runtime, "container_has_keeper", return_value=False), \
             mock.patch.object(runtime.time, "monotonic", side_effect=[0, 0]), \
             mock.patch.object(runtime.time, "sleep"):
            self.assertIsNone(runtime._wait_for_exiting_keeper(self.spec.name, self._container()))

    def test_spec_calculation_preserves_existing_git_and_cli_source_directory_inodes(self):
        """Catches reseeding a live bind source while merely attaching."""
        git_source = self.spec.runtime_state.git
        gh_source = self.spec.runtime_state.gh
        git_source.mkdir(parents=True, exist_ok=True)
        gh_source.mkdir(parents=True, exist_ok=True)
        (git_source / "config").write_text("[user]\n\tname = live identity\n")
        (gh_source / "hosts.yml").write_text("github.com:\n")
        glab_source = self.spec.runtime_state.glab
        glab_source.mkdir(parents=True, exist_ok=True)
        (glab_source / "config.yml").write_text("host: live.example\n")
        glab_inode = glab_source.stat().st_ino
        before = (git_source.stat().st_ino, gh_source.stat().st_ino)

        runtime.workspace_container_spec(self.workspace, [], self.script_dir, self.config)

        self.assertEqual((git_source.stat().st_ino, gh_source.stat().st_ino), before)
        self.assertIn("live identity", (git_source / "config").read_text())
        self.assertTrue((gh_source / "hosts.yml").is_file())
        self.assertEqual(glab_source.stat().st_ino, glab_inode)
        self.assertEqual((glab_source / "config.yml").read_text(), "host: live.example\n")

    def test_preparing_second_workspace_preserves_first_snapshot_inode_and_contents(self):
        first_state = self.spec.runtime_state
        second_root = Path(self.tmp.name) / "second-project"
        second_root.mkdir()
        second_spec = runtime.workspace_container_spec(
            Workspace(second_root, second_root), [], self.script_dir, self.config,
        )
        runtime.prepare_container_lifetime_state(
            self.config, runtime_state=first_state,
        )
        (first_state.git / "config").write_text("[user]\n\tname = workspace-a\n")
        (first_state.gh / "hosts.yml").write_text("workspace-a\n")
        (first_state.glab / "config.yml").write_text("workspace-a\n")
        glab_inode = first_state.glab.stat().st_ino
        before = (first_state.git.stat().st_ino, first_state.gh.stat().st_ino)

        runtime.prepare_container_lifetime_state(
            self.config, runtime_state=second_spec.runtime_state,
        )

        self.assertEqual((first_state.git.stat().st_ino, first_state.gh.stat().st_ino), before)
        self.assertIn("workspace-a", (first_state.git / "config").read_text())
        self.assertEqual((first_state.gh / "hosts.yml").read_text(), "workspace-a\n")
        self.assertNotEqual(first_state.git, second_spec.runtime_state.git)
        self.assertNotEqual(first_state.gh, second_spec.runtime_state.gh)
        self.assertNotEqual(first_state.glab, second_spec.runtime_state.glab)
        self.assertEqual(first_state.glab.stat().st_ino, glab_inode)
        self.assertEqual((first_state.glab / "config.yml").read_text(), "workspace-a\n")

    def test_preparing_recreated_workspace_reseeds_its_own_snapshot(self):
        config = runtime.Config()
        config.credentials.git.identity = False
        state = self.spec.runtime_state
        runtime.prepare_container_lifetime_state(
            config, runtime_state=state,
        )
        (state.git / "old-box").write_text("stale")
        (state.gh / "old-box").write_text("stale")
        (state.glab / "old-box").write_text("stale")

        runtime.prepare_container_lifetime_state(
            config, runtime_state=state,
        )

        self.assertFalse((state.git / "old-box").exists())
        self.assertFalse((state.gh / "old-box").exists())
        self.assertFalse((state.glab / "old-box").exists())

    def test_uncopyable_glab_login_is_left_out_of_the_box(self):
        """A join must report failed snapshots even if the host login has since recovered."""
        config = self.config
        config.credentials.gitlab.config = config.credentials.github.config = config.credentials.git.full_config = True
        container, _ = self._live_box(config)
        spec = runtime.workspace_container_spec(self.workspace, [], self.script_dir, config)
        state = spec.runtime_state
        with (mock.patch.object(runtime, "HOST_HOME", Path(self.tmp.name) / "empty"),
              mock.patch.object(runtime, "inspect_workspace_container", return_value=None),
              mock.patch.object(runtime.subprocess, "run", return_value=mock.Mock(returncode=0)) as run,
              mock.patch.object(runtime.glab_config, "snapshot_config", side_effect=AgentBoxError("keyring is locked")),
              mock.patch.object(runtime, "warn") as warn):
            runtime.ensure_workspace_container(spec)
        command = next(call.args[0] for call in run.call_args_list if call.args[0][:2] == ["podman", "create"])
        container["Config"]["Labels"] = dict(arg.removeprefix("--label=").split("=", 1) for arg in command
                                              if arg.startswith("--label="))
        self.assertEqual(list(state.glab.iterdir()), [])
        self.assertIn("glab configuration not forwarded", str(warn.call_args_list))
        flags = ("glab-config", "gh-config", "git-config")
        with (mock.patch.object(runtime, "inspect_workspace_container", return_value=container),
              mock.patch.object(runtime, "warn") as warn,
              mock.patch.object(runtime, "prepare_container_lifetime_state") as seed):
            options = LaunchOptions(overrides=dict.fromkeys(flags, True))
            joined = runtime.existing_workspace_spec(self.workspace, options)
            launched = runtime.launch_config(options, box_policy=joined.creation_config._box_policy)
            for flag in flags:
                self.assertTrue(any(f"--{flag}" in line and "agent-box stop" in line
                                    for (line,), _ in warn.call_args_list), flag)
            self.assertFalse(launched.credentials.gitlab.config or launched.credentials.github.config
                             or launched.credentials.git.full_config)
            runtime.existing_workspace_spec(self.workspace, LaunchOptions(overrides=dict.fromkeys(flags, False)))
            seed.assert_not_called()

    def test_running_workspace_is_reused_without_create_or_start(self):
        with mock.patch.object(runtime, "inspect_workspace_container", return_value=self._container()), \
             mock.patch.object(runtime.subprocess, "run") as run:
            runtime.ensure_workspace_container(self.spec)
        run.assert_not_called()

    def test_failed_replacement_cannot_override_the_previous_clusters_storage_policy(self):
        """A refused create or start has no authority over a running disposable cluster."""
        original = runtime.Config()
        original.box.k3s.enabled = True
        original.box.k3s.persistent_data = False
        kept = runtime.Config()
        kept.box.k3s.enabled = True
        with mock.patch.object(runtime.k3s, "api_port", return_value=41234):
            self._live_box(original)
            spec = runtime.workspace_container_spec(self.workspace, [], self.script_dir, kept)
        for stage in ("create", "start"):
            def run(argv, **kwargs):
                return mock.Mock(returncode=int(argv[:2] == ["podman", stage]), stderr="refused")

            with (self.subTest(stage=stage), mock.patch.object(runtime, "inspect_workspace_container", return_value=None),
                  mock.patch.object(runtime.subprocess, "run", side_effect=run)):
                with self.assertRaisesRegex(AgentBoxError, "refused"):
                    runtime.ensure_workspace_container(spec)
                self.assertFalse(runtime.last_box_config(spec.runtime_state, kept).box.k3s.persistent_data)

    def test_stopped_or_unstarted_workspace_is_removed_and_recreated(self):
        """A crash between create and start must be as retryable as a clean exit."""
        for state in ("exited", "created", "initialized"):
            with (self.subTest(state=state),
                  mock.patch.object(runtime, "inspect_workspace_container",
                                    side_effect=[self._container(state), self._container(state), None]),
                  mock.patch.object(runtime.subprocess, "run", return_value=mock.Mock(returncode=0, stderr="")) as run):
                self.assertIsNone(runtime.existing_workspace_spec(self.workspace, LaunchOptions()))
                runtime.ensure_workspace_container(self.spec)
            podman_calls = [call.args[0] for call in run.call_args_list if call.args[0][0] == "podman"]
            self.assertEqual(podman_calls[:2], [["podman", "rm", "-f", self.spec.name], self._create_command()])

    def test_unpublished_replacement_cannot_join_under_its_predecessors_policy(self):
        """Both admission paths must reject a box started just before the launcher died."""
        box, _ = self._live_box()
        box["Config"]["Labels"][runtime.WORKSPACE_CONTAINER_POLICY_LABEL] = self.spec.policy_id
        with mock.patch.object(runtime, "inspect_workspace_container", return_value=box):
            with self.assertRaisesRegex(AgentBoxError, "different creation policy"):
                runtime.existing_workspace_spec(self.workspace, LaunchOptions())
            with self.assertRaisesRegex(AgentBoxError, "different creation policy"):
                runtime.host_k3s.box_policy(self.spec.runtime_state.root, self.workspace)

    def test_publication_failure_removes_only_the_unadmitted_keeper_before_cluster_rollback(self):
        """A live keeper would block the failed start's release until after the caller exits."""
        state = self.spec.runtime_state
        self.spec.creation_config.box.k3s.enabled = True
        self.spec.creation_config.box.k3s.lifetime = "box"
        runtime.k3s_state_dir(state).mkdir(parents=True, exist_ok=True)
        start = runtime.k3s.PreparedCluster(("sidecar", "started"), False, True)
        for replaced in (False, True):
            current = {}

            def run(argv, **kwargs):
                if argv[:2] == ["podman", "start"]:
                    current.update(self._container(), Id="new-id")
                    if replaced:
                        current["Config"]["Labels"][runtime.WORKSPACE_CONTAINER_POLICY_LABEL] = "different"
                return subprocess.CompletedProcess(argv, 0, "", "")

            with (self.subTest(replaced=replaced),
                  mock.patch.object(runtime, "inspect_workspace_container", side_effect=lambda name: current or None),
                  mock.patch.object(runtime, "prepare_container_lifetime_state"),
                  mock.patch.object(runtime.subprocess, "run", side_effect=run),
                  mock.patch.object(runtime.migrations, "write", side_effect=OSError("disk full")),
                  mock.patch.object(runtime, "remove_workspace_container_then_confirm_absent",
                                    side_effect=lambda *args, **kwargs: current.clear()) as remove,
                  mock.patch.object(runtime.k3s, "running_instance", return_value=start.instance),
                  mock.patch.object(runtime.k3s, "stop", return_value=False) as stop):
                with self.assertRaisesRegex(OSError, "disk full"):
                    runtime.ensure_workspace_container(self.spec)
                runtime.release_k3s(self.workspace, self.spec.creation_config, state, failed_start=start)
                if replaced:
                    remove.assert_not_called()
                    stop.assert_not_called()
                else:
                    remove.assert_called_once_with("new-id", workspace_id=self.spec.workspace_id)
                    stop.assert_called_once()

    def test_replacement_publishes_one_policy_only_after_start(self):
        """An interruption must never leave cleanup choosing between random policy IDs."""
        self._live_box()
        state = self.spec.runtime_state
        self.spec.creation_config.box.k3s.enabled = True
        self.spec.creation_config.box.k3s.lifetime = "persistent"
        observed = []

        def run(argv, **kwargs):
            if argv[:2] == ["podman", "start"]:
                observed.append(len(list(state.root.glob("box-*.json"))))
                observed.append(runtime.last_box_config(state, runtime.Config()).box.k3s.enabled)
            return subprocess.CompletedProcess(argv, 0, "", "")

        with (mock.patch.object(runtime, "inspect_workspace_container", return_value=None),
              mock.patch.object(runtime, "prepare_container_lifetime_state"),
              mock.patch.object(runtime.subprocess, "run", side_effect=run)):
            runtime.ensure_workspace_container(self.spec)
        self.assertEqual(observed, [1, False])
        self.assertTrue(runtime.last_box_config(state, runtime.Config()).box.k3s.enabled)
        self.assertEqual(len(list(state.root.glob("box-*.json"))), 1)

    def test_recreation_preserves_unsupported_policies_before_mutating_workspace_state(self):
        """Rejected records must survive even if a newer readable record masks them."""
        root = self.spec.runtime_state.root
        root.mkdir(parents=True, exist_ok=True)
        rejected = root / "box-a.json"
        latest = root / "box-z.json"
        for container in (None, self._container("exited")):
            for original in (b'{}', b'{"format_version":1}', b'{"format_version":999}', b'{broken'):
                for with_latest in (False, True):
                    with self.subTest(container=container is not None, original=original, latest=with_latest):
                        rejected.write_bytes(original)
                        if with_latest:
                            runtime.atomic_write_json(latest, runtime.workspace_box_policy(self.spec), 0o600)
                        else:
                            latest.unlink(missing_ok=True)
                        before = {p.name: p.read_bytes() for p in root.glob("box-*.json")}
                        with mock.patch.object(runtime, "inspect_workspace_container", return_value=container), \
                             mock.patch.object(runtime, "remove_workspace_container_then_confirm_absent") as remove, \
                             mock.patch.object(runtime, "remove_nested_podman_volume") as volume, \
                             mock.patch.object(runtime, "prepare_container_lifetime_state") as prepare, \
                             mock.patch.object(runtime.subprocess, "run") as run:
                            with self.assertRaisesRegex(AgentBoxError, "unreadable or unsupported creation policy"):
                                runtime.ensure_workspace_container(self.spec)
                        remove.assert_not_called()
                        volume.assert_not_called()
                        prepare.assert_not_called()
                        run.assert_not_called()
                        self.assertEqual({p.name: p.read_bytes() for p in root.glob("box-*.json")}, before)

    def test_stopped_incompatible_workspace_is_removed_and_recreated(self):
        with mock.patch.object(runtime, "inspect_workspace_container", side_effect=[self._container("exited", base_hash="old"), None]), \
             mock.patch.object(runtime.subprocess, "run", return_value=mock.Mock(returncode=0, stderr="")) as run:
            runtime.ensure_workspace_container(self.spec)
        podman_calls = [call.args[0] for call in run.call_args_list if call.args[0][0] == "podman"]
        self.assertEqual(podman_calls[:2], [["podman", "rm", "-f", self.spec.name], self._create_command()])

    def test_stopped_prior_schema_workspace_is_recreated(self):
        stale = self._container("exited")
        stale["Config"]["Labels"][runtime.WORKSPACE_CONTAINER_SCHEMA_LABEL] = "1"
        with mock.patch.object(runtime, "inspect_workspace_container", side_effect=[stale, None]), \
             mock.patch.object(runtime.subprocess, "run", return_value=mock.Mock(returncode=0, stderr="")) as run:
            runtime.ensure_workspace_container(self.spec)
        self.assertEqual(run.call_args_list[0].args[0], ["podman", "rm", "-f", self.spec.name])

    def test_explicit_incompatible_mounts_refuse_a_live_box(self):
        extra = Path(self.tmp.name) / "extra"
        extra.mkdir()
        incompatible = runtime.workspace_container_spec(
            self.workspace, [MountSpec(extra, False)], self.script_dir, self.config,
        )
        with mock.patch.object(runtime, "inspect_workspace_container", return_value=self._container()), \
             self.assertRaisesRegex(AgentBoxError, "different mount"):
            runtime.ensure_workspace_container(incompatible)

    def test_omitted_mounts_attach_to_an_existing_configured_box(self):
        with mock.patch.object(runtime, "inspect_workspace_container", return_value=self._container(extra_mounts_hash="older")), \
             mock.patch.object(runtime.subprocess, "run") as run:
            runtime.ensure_workspace_container(self.spec)
        run.assert_not_called()

    def test_parent_extra_mount_and_omitted_mount_have_the_same_base_configuration(self):
        parent = Path(self.tmp.name) / "code"
        project = parent / "project"
        project.mkdir(parents=True)
        workspace = Workspace(project, project)
        mounted = runtime.workspace_container_spec(
            workspace, [MountSpec(parent, False)], self.script_dir, self.config,
        )
        omitted = runtime.workspace_container_spec(workspace, [], self.script_dir, self.config)
        self.assertEqual(mounted.base_config_hash, omitted.base_config_hash)
        self.assertNotEqual(mounted.extra_mounts_hash, omitted.extra_mounts_hash)
        running = {"State": {"Status": "running"}, "Config": {"Labels": {
            runtime.WORKSPACE_CONTAINER_LABEL: "true",
            runtime.WORKSPACE_RUNTIME_LABEL: runtime.runtime_bundle.identity(self.script_dir),
            runtime.WORKSPACE_CONTAINER_WORKSPACE_LABEL: mounted.workspace_id,
            runtime.WORKSPACE_CONTAINER_SCHEMA_LABEL: runtime.WORKSPACE_CONTAINER_SCHEMA,
            runtime.WORKSPACE_CONTAINER_BASE_CONFIG_LABEL: mounted.base_config_hash,
            runtime.WORKSPACE_CONTAINER_EXTRA_MOUNTS_LABEL: mounted.extra_mounts_hash,
            runtime.WORKSPACE_CONTAINER_POLICY_LABEL: omitted.policy_id,
        }}}
        with mock.patch.object(runtime, "inspect_workspace_container", return_value=running), \
             mock.patch.object(runtime.subprocess, "run") as run:
            runtime.ensure_workspace_container(omitted)
        run.assert_not_called()

    def test_equivalent_explicit_parent_mount_has_one_identity(self):
        parent = Path(self.tmp.name) / "code"
        project = parent / "project"
        project.mkdir(parents=True)
        workspace = Workspace(project, project)
        first = runtime.workspace_container_spec(
            workspace, [MountSpec(parent, False)], self.script_dir, self.config,
        )
        second = runtime.workspace_container_spec(
            workspace, [MountSpec(parent, False)], self.script_dir, self.config,
        )
        self.assertEqual(first.base_config_hash, second.base_config_hash)
        self.assertEqual(first.extra_mounts_hash, second.extra_mounts_hash)

    def test_child_extra_mount_does_not_change_base_configuration(self):
        project = Path(self.tmp.name) / "project-with-child"
        child = project / "nested"
        child.mkdir(parents=True)
        workspace = Workspace(project, project)
        child_spec = runtime.workspace_container_spec(
            workspace, [MountSpec(child, False)], self.script_dir, self.config,
        )
        plain_spec = runtime.workspace_container_spec(workspace, [], self.script_dir, self.config)
        self.assertEqual(child_spec.base_config_hash, plain_spec.base_config_hash)
        self.assertNotEqual(child_spec.extra_mounts_hash, plain_spec.extra_mounts_hash)

    def test_explicit_ro_mount_does_not_join_live_rw_mount(self):
        extra = Path(self.tmp.name) / "extra-mode"
        extra.mkdir()
        rw = runtime.workspace_container_spec(
            self.workspace, [MountSpec(extra, False)], self.script_dir, self.config,
        )
        ro = runtime.workspace_container_spec(
            self.workspace, [MountSpec(extra, True)], self.script_dir, self.config,
        )
        running = {"State": {"Status": "running"}, "Config": {"Labels": {
            runtime.WORKSPACE_CONTAINER_LABEL: "true",
            runtime.WORKSPACE_RUNTIME_LABEL: runtime.runtime_bundle.identity(self.script_dir),
            runtime.WORKSPACE_CONTAINER_WORKSPACE_LABEL: rw.workspace_id,
            runtime.WORKSPACE_CONTAINER_SCHEMA_LABEL: runtime.WORKSPACE_CONTAINER_SCHEMA,
            runtime.WORKSPACE_CONTAINER_BASE_CONFIG_LABEL: rw.base_config_hash,
            runtime.WORKSPACE_CONTAINER_EXTRA_MOUNTS_LABEL: rw.extra_mounts_hash,
        }}}
        with mock.patch.object(runtime, "inspect_workspace_container", return_value=running):
            with self.assertRaisesRegex(AgentBoxError, "different mount configuration"):
                runtime.ensure_workspace_container(ro)

    def test_running_box_is_not_reseeded_while_attaching(self):
        with mock.patch.object(runtime, "inspect_workspace_container", return_value=self._container()), \
             mock.patch.object(runtime, "prepare_container_lifetime_state") as prepare:
            runtime.ensure_workspace_container(self.spec)
        prepare.assert_not_called()

    def test_running_box_rejects_a_different_base_configuration(self):
        with mock.patch.object(runtime, "inspect_workspace_container", return_value=self._container(base_hash="other")):
            with self.assertRaisesRegex(AgentBoxError, "incompatible container-level configuration"):
                runtime.ensure_workspace_container(self.spec)

    def test_codex_home_change_is_a_running_base_configuration_mismatch(self):
        first = Path(self.tmp.name) / "codex-a"
        second = Path(self.tmp.name) / "codex-b"
        first.mkdir()
        second.mkdir()
        with mock.patch.object(runtime, "CODEX_HOME", first):
            old_spec = runtime.workspace_container_spec(self.workspace, [], self.script_dir, self.config)
        with mock.patch.object(runtime, "CODEX_HOME", second):
            new_spec = runtime.workspace_container_spec(self.workspace, [], self.script_dir, self.config)
        self.assertNotEqual(old_spec.base_config_hash, new_spec.base_config_hash)
        with mock.patch.object(runtime, "inspect_workspace_container", return_value=self._container(base_hash=old_spec.base_config_hash)):
            with self.assertRaisesRegex(AgentBoxError, "incompatible container-level configuration"):
                runtime.ensure_workspace_container(new_spec)

    def test_claude_home_change_is_a_running_base_configuration_mismatch(self):
        first = Path(self.tmp.name) / "claude-a"
        second = Path(self.tmp.name) / "claude-b"
        first.mkdir()
        second.mkdir()
        with mock.patch.object(runtime, "CLAUDE_HOME", first):
            old_spec = runtime.workspace_container_spec(self.workspace, [], self.script_dir, self.config)
        with mock.patch.object(runtime, "CLAUDE_HOME", second):
            new_spec = runtime.workspace_container_spec(self.workspace, [], self.script_dir, self.config)
        self.assertNotEqual(old_spec.base_config_hash, new_spec.base_config_hash)
        with mock.patch.object(runtime, "inspect_workspace_container", return_value=self._container(base_hash=old_spec.base_config_hash)):
            with self.assertRaisesRegex(AgentBoxError, "incompatible container-level configuration"):
                runtime.ensure_workspace_container(new_spec)

    def test_kvm_change_is_a_running_base_configuration_mismatch(self):
        with mock.patch.object(runtime, "kvm_args", return_value=[]):
            without_kvm = runtime.workspace_container_spec(self.workspace, [], self.script_dir, self.config)
        with mock.patch.object(runtime, "kvm_args", return_value=["--device=/dev/kvm"]):
            with_kvm = runtime.workspace_container_spec(self.workspace, [], self.script_dir, self.config)
        self.assertNotEqual(without_kvm.base_config_hash, with_kvm.base_config_hash)
        with mock.patch.object(runtime, "inspect_workspace_container", return_value=self._container(base_hash=without_kvm.base_config_hash)):
            with self.assertRaisesRegex(AgentBoxError, "incompatible container-level configuration"):
                runtime.ensure_workspace_container(with_kvm)

    def test_audio_change_is_a_running_base_configuration_mismatch(self):
        """A running box cannot gain or lose a bind mount, so flipping audio
        must recreate it rather than report sound that is not there."""
        pulse = self.script_dir / "pulse"
        with (mock.patch.object(runtime, "PULSE_DIR", pulse),
              mock.patch("pathlib.Path.is_socket", side_effect=lambda path=None: True)):
            self.config.box.audio = False
            without_audio = runtime.workspace_container_spec(self.workspace, [], self.script_dir, self.config)
            self.config.box.audio = True
            with_audio = runtime.workspace_container_spec(self.workspace, [], self.script_dir, self.config)
        self.assertEqual(with_audio.binds[pulse], (pulse, True))
        self.assertNotEqual(without_audio.base_config_hash, with_audio.base_config_hash)
        with mock.patch.object(runtime, "inspect_workspace_container", return_value=self._container(base_hash=without_audio.base_config_hash)):
            with self.assertRaisesRegex(AgentBoxError, "incompatible container-level configuration"):
                runtime.ensure_workspace_container(with_audio)

    def test_image_change_is_a_running_base_configuration_mismatch(self):
        with mock.patch.object(runtime, "IMAGE", "localhost/agent-box:old"):
            old_spec = runtime.workspace_container_spec(self.workspace, [], self.script_dir, self.config)
        with mock.patch.object(runtime, "IMAGE", "localhost/agent-box:new"):
            new_spec = runtime.workspace_container_spec(self.workspace, [], self.script_dir, self.config)
        self.assertNotEqual(old_spec.base_config_hash, new_spec.base_config_hash)
        with mock.patch.object(runtime, "inspect_workspace_container", return_value=self._container(base_hash=old_spec.base_config_hash)):
            with self.assertRaisesRegex(AgentBoxError, "incompatible container-level configuration"):
                runtime.ensure_workspace_container(new_spec)

    def test_equivalent_explicit_mount_order_has_one_configuration_identity(self):
        first = Path(self.tmp.name) / "first"
        second = Path(self.tmp.name) / "second"
        first.mkdir()
        second.mkdir()
        forward = runtime.workspace_container_spec(
            self.workspace, [MountSpec(first, False), MountSpec(second, True)], self.script_dir, self.config,
        )
        reverse = runtime.workspace_container_spec(
            self.workspace, [MountSpec(second, True), MountSpec(first, False)], self.script_dir, self.config,
        )
        self.assertEqual(forward.base_config_hash, reverse.base_config_hash)
        self.assertEqual(forward.extra_mounts_hash, reverse.extra_mounts_hash)

    def test_daemon_workload_keeps_container_after_launcher_exits(self):
        with mock.patch.object(runtime, "inspect_workspace_container", return_value=self._container()), \
             mock.patch.object(runtime, "container_has_workloads", return_value=True), \
             mock.patch.object(runtime.subprocess, "run") as run:
            runtime.cleanup_workspace_container_if_idle(self.spec.name, self.spec.runtime_state)
        run.assert_not_called()

    def test_idle_container_is_removed(self):
        with mock.patch.object(runtime, "inspect_workspace_container", side_effect=[self._container(), None]), \
             mock.patch.object(runtime, "container_has_workloads", return_value=False), \
             mock.patch.object(runtime.subprocess, "run") as run:
            runtime.cleanup_workspace_container_if_idle(self.spec.name, self.spec.runtime_state)
        self.assertEqual(run.call_args.args[0], ["podman", "rm", "-f", self.spec.name])

    def test_process_table_filters_only_init_and_keeper(self):
        self.assertFalse(runtime.parse_top_workloads("PID PPID COMMAND\n1 0 catatonit\n2 1 bash keeper.sh\n"))
        self.assertEqual(
            runtime.parse_top_workloads("PID PPID COMMAND\n1 0 catatonit\n2 1 bash keeper.sh\n17 1 codex app-server\n"),
            [(17, "codex app-server")],
        )

    def test_keeper_child_is_not_a_workload(self):
        self.assertFalse(runtime.parse_top_workloads(
            "PID PPID COMMAND\n1 0 catatonit\n2 1 bash keeper.sh\n3 2 sleep 1\n"
        ))

    def test_podman_pause_process_does_not_keep_the_box_alive(self):
        """One nested `podman` call leaves `catatonit -P` holding its user
        namespace for good; counting it would keep the box up forever."""
        self.assertFalse(runtime.parse_top_workloads(
            "PID PPID COMMAND\n1 0 catatonit\n2 1 bash keeper.sh\n540 1 catatonit -P\n"
        ))

    def test_nested_container_beside_the_pause_process_is_still_a_workload(self):
        """Only the pause-mode argv is exempt: a running inner container, even
        one using catatonit as its init, is real work."""
        self.assertEqual(runtime.parse_top_workloads(
            "PID PPID COMMAND\n1 0 catatonit\n2 1 bash keeper.sh\n540 1 catatonit -P\n"
            "600 1 /usr/bin/conmon --api-version 1\n601 600 catatonit -- sleep 60\n"
        ), [(600, "/usr/bin/conmon --api-version 1"), (601, "catatonit -- sleep 60")])

    def test_exec_barrier_waits_for_a_real_workload_not_a_keeper_child(self):
        process = mock.Mock()
        process.poll.side_effect = [None, None]
        process.wait.return_value = 0
        with mock.patch.object(runtime, "workspace_transition_lock", side_effect=lambda _workspace: nullcontext()), \
             mock.patch.object(runtime, "ensure_workspace_container"), \
             mock.patch.object(runtime.subprocess, "Popen", return_value=process) as popen, \
             mock.patch.object(runtime, "container_has_workloads", side_effect=[False, True]) as workloads, \
             mock.patch.object(runtime, "cleanup_workspace_container_if_idle"):
            self.assertEqual(runtime.launch_in_workspace_container(self.spec, self.workspace, ["bash"], []), 0)
        self.assertEqual(workloads.call_count, 2)
        popen.assert_called_once()

    def test_missing_link_broker_does_not_stop_the_launch(self):
        """A join retries the original one-time grant even when saved links are off."""
        links = runtime.links
        self.enterContext(mock.patch.object(links, "LINKS_RUNTIME_DIR", Path(self.tmp.name) / "links"))
        links.prepare(self.spec.workspace_id)
        self.spec.creation_config.box.links.enabled = True
        self.spec.creation_config.box.links.ssh_destination = "saved"
        self.spec.creation_config.box.network.mode = "host"
        process = mock.Mock()
        process.poll.return_value = None
        process.wait.return_value = 0
        with mock.patch.object(runtime, "workspace_transition_lock", side_effect=lambda _workspace: nullcontext()), \
             mock.patch.object(runtime, "ensure_workspace_container"), \
             mock.patch.object(runtime.subprocess, "Popen", return_value=process), \
             mock.patch.object(runtime, "container_has_workloads", side_effect=[False, True]), \
             mock.patch.object(runtime.links, "ensure", side_effect=OSError("port in use")), \
             mock.patch.object(runtime, "warn") as warn, \
             mock.patch.object(runtime, "cleanup_workspace_container_if_idle"):
            self.assertEqual(runtime.launch_in_workspace_container(self.spec, self.workspace, ["bash"], []), 0)
        self.assertTrue(any("link forwarding is unavailable" in str(call) for call in warn.call_args_list))
        container, _ = self._live_box(self.spec.creation_config)
        self.enterContext(mock.patch.object(runtime, "inspect_workspace_container", return_value=container))
        self.enterContext(mock.patch.object(runtime, "load_config", return_value=runtime.Config()))
        join = runtime.existing_workspace_spec(self.workspace, LaunchOptions(network="host"))
        with (mock.patch.object(runtime.subprocess, "Popen", return_value=process),
              mock.patch.object(runtime, "container_has_workloads", return_value=True),
              mock.patch.object(runtime, "cleanup_workspace_container_if_idle"),
              mock.patch.object(links, "ping", return_value=True)):
            self.assertEqual(runtime.launch_in_workspace_container(join, self.workspace, ["bash"], []), 0)
        context = runtime.read_json(links.context_file(join.workspace_id))
        self.assertEqual(context["ssh"], "saved")
        self.assertEqual(context["policy"], self.config.box.links.to_dict())
        self.assertTrue(context["host_network"])

    def test_creation_without_links_skips_only_another_users_broker_directory(self):
        """The name can reach an old broker of ours, so an unfinished cleanup must stop the launch with a message."""
        state = self.spec.runtime_state
        self.enterContext(mock.patch.object(runtime, "seed_git_config", return_value=False))
        with mock.patch.object(runtime.links, "stop", side_effect=PermissionError("read only")) as stop:
            with mock.patch.object(runtime.links, "foreign_root", return_value=True):
                runtime.prepare_container_lifetime_state(self.config, runtime_state=state)
            stop.assert_not_called()
            with (mock.patch.object(runtime.links, "foreign_root", return_value=False),
                  self.assertRaisesRegex(AgentBoxError, "previous link broker.*read only")):
                runtime.prepare_container_lifetime_state(self.config, runtime_state=state)

    def test_asking_for_links_in_a_box_without_them_warns_and_joins(self):
        """The box may lack forwarding because its directory was unavailable. The same command must still work."""
        container, _ = self._live_box()
        options = LaunchOptions(overrides={"links": True})
        with (mock.patch.object(runtime, "inspect_workspace_container", return_value=container),
              mock.patch.object(runtime, "warn") as warn):
            joined = runtime.existing_workspace_spec(self.workspace, options)
            config = runtime.launch_config(options, box_policy=joined.creation_config._box_policy)
        self.assertIn("no host link forwarding", str(warn.call_args_list))
        self.assertFalse(config.box.links.enabled)
        self.assertNotIn("links", config._launch)

    def _prepare_link_attachment(self):
        links = runtime.links
        self.enterContext(mock.patch.object(links, "LINKS_RUNTIME_DIR", Path(self.tmp.name) / "links"))
        self.enterContext(mock.patch.object(runtime.host_podman, "require"))
        self.enterContext(mock.patch.object(runtime.sys.stdin, "isatty", return_value=True))
        self.enterContext(mock.patch.object(runtime.sys.stdout, "isatty", return_value=True))
        self.enterContext(mock.patch.object(runtime, "resolved_workspace", return_value=self.workspace))
        self.enterContext(mock.patch.object(runtime, "tmux_sessions", return_value=["claude-9"]))
        self.enterContext(mock.patch.object(runtime, "cleanup_workspace_container_if_idle"))
        self.enterContext(mock.patch.object(runtime, "release_nested_podman"))
        self.enterContext(mock.patch.object(links, "ping", return_value=True))
        self.enterContext(mock.patch.object(runtime.clipboard, "launcher", return_value=nullcontext(
            lambda argv: mock.Mock(wait=lambda: 0))))
        links.prepare(self.spec.workspace_id)
        return links.context_file(self.spec.workspace_id)

    def test_attach_restores_forwarding_but_never_desktop_access_after_context_loss(self):
        """Even on a local desktop the missing history could include a remote session."""
        path = self._prepare_link_attachment()
        self.config.box.links.enabled = self.config.box.links.open_browser = True
        self.config.box.network.mode = "host"
        container, _ = self._live_box()
        local = {"desktop": True, "ssh": "", "ssh_port": 22, "coder": ""}
        with (mock.patch.object(runtime, "inspect_workspace_container", return_value=container),
              mock.patch.object(runtime, "load_config", side_effect=AssertionError("unexpected host settings read")),
              mock.patch.object(runtime.links, "remote_context", return_value=local),
              mock.patch.object(runtime.shutil, "which", return_value="/bin/xdg-open"),
              mock.patch.object(runtime.subprocess, "Popen") as spawn):
            self.assertEqual(runtime.attach_main([]), 0)
            context = runtime.read_json(path)
            self.assertEqual(context["policy"], self.config.box.links.to_dict())
            self.assertTrue(context["host_network"])
            self.assertFalse(context["desktop"])
            runtime.links.Broker(self.spec.name, {}, True, path).handle({"url": "https://example.invalid"})
            spawn.assert_not_called()

    def test_a_read_only_socket_directory_bind_does_not_grant_links(self):
        """An extra mount at the broker path cannot opt a box into forwarding."""
        path = self._prepare_link_attachment()
        directory = runtime.links.directory(self.spec.workspace_id)
        container, _ = self._live_box(extra_mounts=[MountSpec(directory, True)])
        host = runtime.Config()
        host.box.links.enabled = True
        with (mock.patch.object(runtime, "inspect_workspace_container", return_value=container),
              mock.patch.object(runtime, "load_config", return_value=host),
              mock.patch.object(runtime.links, "reattach", return_value=False) as reattach):
            with self.subTest(command="join"):
                runtime.existing_workspace_spec(self.workspace, LaunchOptions(overrides={"links": False}))
            with self.subTest(command="attach"):
                self.assertEqual(runtime.attach_main([]), 0)
                reattach.assert_not_called()
                self.assertFalse(path.exists())

    def test_join_and_attach_reject_each_forged_link_setting_without_losing_the_session(self):
        """The box cannot grant forwarding, redirect callbacks or authorize browser opening."""
        path = self._prepare_link_attachment()
        for key, value in (("enabled", True), ("ssh_destination", "other"), ("coder_workspace", "other"),
                           ("open_browser", True)):
            path.unlink(missing_ok=True)
            self.config.box.links.enabled = key != "enabled"
            container, policy = self._live_box()
            policy["box"]["links"][key] = value
            runtime.atomic_write_json(runtime.box_policy_path(self.spec.runtime_state.root), policy, 0o600)
            with (self.subTest(key=key),
                  mock.patch.object(runtime, "inspect_workspace_container", return_value=container),
                  mock.patch.object(runtime, "warn") as warn):
                with self.subTest(command="join"), self.assertRaisesRegex(AgentBoxError, "access.*agent-box stop"):
                    runtime.existing_workspace_spec(self.workspace, LaunchOptions())
                with self.subTest(command="attach"):
                    self.assertEqual(runtime.attach_main([]), 0)
                    self.assertFalse(path.exists())
                    self.assertIn("link forwarding is unavailable: workspace access", warn.call_args.args[0])

    def test_remote_attach_with_bad_creation_record_withdraws_stale_desktop_access(self):
        """A running broker must lose its desktop permission even when recovery fails."""
        path = self._prepare_link_attachment()
        self.config.box.links.enabled = self.config.box.links.open_browser = True
        container, policy = self._live_box()
        changed = {**policy["box"], "network": {"mode": "host"}}
        for problem, record in (("network", dict(policy, box=changed)), ("incomplete", dict(policy, box={})),
                                ("id", dict(policy, policy_id=self.spec.policy_id))):
            runtime.atomic_write_json(runtime.box_policy_path(self.spec.runtime_state.root), record, 0o600)
            runtime.atomic_write_json(path, {"desktop": True, "policy": self.config.box.links.to_dict()}, 0o600)
            with (self.subTest(problem=problem), mock.patch.dict(os.environ, {"SSH_TTY": "remote"}),
                  mock.patch.object(runtime, "inspect_workspace_container", return_value=container),
                  mock.patch.object(runtime, "warn") as warn):
                self.assertEqual(runtime.attach_main([]), 0)
                self.assertFalse(path.exists())
                self.assertIn("link forwarding is unavailable", warn.call_args.args[0])
        # The box can also replace the record itself. Opening a FIFO would hold the workspace lock forever.
        record = runtime.box_policy_path(self.spec.runtime_state.root)
        for problem, replace in (("fifo", os.mkfifo), ("link", lambda path: path.symlink_to("/dev/zero"))):
            record.unlink()
            replace(record)
            with (self.subTest(problem=problem), mock.patch.object(runtime, "warn") as warn,
                  mock.patch.object(runtime, "inspect_workspace_container", return_value=container)):
                self.assertEqual(runtime.attach_main([]), 0)
                self.assertIn("link forwarding is unavailable", str(warn.call_args_list))

    def test_a_lost_launch_race_starts_over_and_reports_a_persistent_one(self):
        """The user would only run the same command again, but a race that never clears must surface."""
        for state in ("starting", "restarting", "stopping", "removing"):
            with self.subTest(state=state), self.assertRaisesRegex(runtime.LaunchRaced, state):
                runtime.require_workspace_launchable(self._container(state))
        lost = runtime.LaunchRaced("a workspace box appeared")
        for outcomes, calls in (([lost, None], 2), ([lost] * 3, 3)):
            with (self.subTest(calls=calls), mock.patch.object(runtime, "warn"), mock.patch("time.sleep"),
                  mock.patch.object(runtime, "_runtime_main", side_effect=outcomes) as launch):
                if calls == 3:
                    with self.assertRaisesRegex(AgentBoxError, "a workspace box appeared"):
                        runtime.runtime_main([], self.script_dir)
                else:
                    runtime.runtime_main([], self.script_dir)
                self.assertEqual(launch.call_count, calls)

    def test_exec_rc_125_is_not_retried_after_admission(self):
        process = mock.Mock()
        process.poll.return_value = None
        process.wait.return_value = 125
        with mock.patch.object(runtime, "workspace_transition_lock", side_effect=lambda _workspace: nullcontext()), \
             mock.patch.object(runtime, "ensure_workspace_container"), \
             mock.patch.object(runtime.subprocess, "Popen", return_value=process) as popen, \
             mock.patch.object(runtime, "container_has_workloads", return_value=True), \
             mock.patch.object(runtime, "cleanup_workspace_container_if_idle"):
            self.assertEqual(runtime.launch_in_workspace_container(self.spec, self.workspace, ["mutating-command"], []), 125)
        popen.assert_called_once()

    def test_refused_pane_releases_startup_before_cleanup_and_keeps_a_live_sibling(self):
        """Failed Desktop admission must release its resources after its client exits."""
        from contextlib import contextmanager
        for sibling, clipboard_input in ((False, False), (False, True), (True, True)):
            active = []
            events = []
            container = {**self._container(), "Id": "admitted"}

            @contextmanager
            def lock(_workspace):
                self.assertFalse(active)
                active.append("transition")
                try:
                    yield
                finally:
                    active.pop()

            def cancel():
                self.assertFalse(active)
                self.assertEqual(events, ["close"] if clipboard_input else [])
                events.append("cancel")

            def wait(*, timeout):
                self.assertFalse(active)
                self.assertEqual(events, ["cancel"])
                events.append("wait")
                return 1

            def scan(_name):
                self.assertEqual(active, ["transition"])
                self.assertEqual(events, ["close", "cancel"] if clipboard_input else ["cancel", "wait"])
                return sibling

            process = mock.Mock()
            process.wait.side_effect = wait

            @contextmanager
            def launcher(container):
                self.assertEqual(container, "admitted" if clipboard_input else "")
                try:
                    yield mock.Mock(return_value=process)
                finally:
                    if clipboard_input:
                        events.append("close")

            with (self.subTest(sibling=sibling, clipboard_input=clipboard_input),
                  mock.patch.object(runtime, "workspace_transition_lock", side_effect=lock),
                  mock.patch.object(runtime.host_k3s, "admission_lock", side_effect=nullcontext),
                  mock.patch.object(runtime, "ensure_workspace_container"),
                  mock.patch.object(runtime, "inspect_workspace_container", return_value=container),
                  mock.patch.object(runtime.clipboard, "launcher", side_effect=launcher),
                  mock.patch.object(runtime, "container_has_workloads", side_effect=scan),
                  mock.patch.object(runtime, "remove_workspace_container_then_confirm_absent") as remove,
                  mock.patch.object(runtime, "release_k3s") as release,
                  self.assertRaisesRegex(AgentBoxError, "provider routing changed")):
                runtime.launch_in_workspace_container(
                    self.spec, self.workspace, ["codex"], [], clipboard_input=clipboard_input,
                    on_started=mock.Mock(side_effect=AgentBoxError("provider routing changed")), cancel_start=cancel,
                )
            self.assertEqual(remove.call_count, int(not sibling))
            release.assert_called_once_with(self.workspace, self.spec.creation_config, self.spec.runtime_state)

    def test_delayed_box_exit_respects_a_newer_persistent_host_cluster(self):
        """A launcher reaped after its box vanished cannot withdraw a later host policy."""
        state = self.spec.runtime_state
        self.assertFalse(self.spec.creation_config.box.k3s.enabled)

        def wait():
            runtime.k3s_state_dir(state).mkdir(parents=True, exist_ok=True)
            runtime.host_k3s.save(state.root, {
                "box": {"k3s": {"enabled": True, "lifetime": "persistent"}},
                "runtime": "test", "owners": {}, "project": str(self.workspace.host_root),
            })
            return 0

        process = mock.Mock()
        process.wait.side_effect = wait
        with (mock.patch.object(runtime, "ensure_workspace_container"),
              mock.patch.object(runtime, "cleanup_workspace_container_if_idle", return_value=True),
              mock.patch.object(runtime, "inspect_workspace_container", return_value=None),
              mock.patch.object(runtime.clipboard, "launcher", return_value=nullcontext(mock.Mock(return_value=process))),
              mock.patch.object(runtime.host_k3s, "local_podman"),
              mock.patch.object(runtime.k3s, "stop", return_value=False) as stop):
            self.assertEqual(runtime.launch_in_workspace_container(self.spec, self.workspace, ["mcode"], []), 0)
            stop.assert_not_called()

    def test_rejected_image_releases_only_an_idle_box_and_cluster(self):
        """An image check runs after admission but before any client can own cleanup."""
        from dataclasses import replace
        for case in ("fresh", "busy", "replaced", "unknown"):
            endpoint = ("sidecar", "first", 12345)
            spec = replace(self.spec, admitted_id="" if case == "fresh" else "admitted",
                           joined_cluster=None if case == "fresh" else endpoint)
            spec.creation_config.box.k3s.enabled = True
            spec.creation_config.box.k3s.lifetime = "box"
            runtime.k3s_state_dir(spec.runtime_state).mkdir(parents=True, exist_ok=True)
            current = {**self._container(), "Id": "replacement" if case == "replaced" else "admitted"}
            probe = mock.Mock(side_effect=AgentBoxError("image rejected"))
            with (self.subTest(case=case), mock.patch.object(runtime, "confirm_k3s"),
                  mock.patch.object(runtime, "joined_cluster_endpoint", return_value=endpoint),
                  mock.patch.object(runtime.kubeconfigs, "sync", return_value=[]),
                  mock.patch.object(runtime, "ensure_workspace_container"),
                  mock.patch.object(runtime.host_k3s, "record_box"),
                  mock.patch.object(runtime, "inspect_workspace_container", side_effect=lambda name: current or None),
                  mock.patch.object(runtime, "container_has_workloads", return_value={
                      "fresh": False, "busy": True, "replaced": False, "unknown": None}[case]),
                  mock.patch.object(runtime, "remove_workspace_container_then_confirm_absent",
                                    side_effect=lambda *args, **kwargs: current.clear()) as remove,
                  mock.patch.object(runtime.k3s, "stop", return_value=False) as stop,
                  mock.patch.object(runtime.clipboard, "launcher") as launch):
                with self.assertRaisesRegex(AgentBoxError, "image rejected"):
                    runtime.launch_in_workspace_container(spec, self.workspace, ["mcode"], [], image_probe=probe)
                probe.assert_called_once_with(spec.admitted_id or spec.name, self.workspace.container_cwd)
                launch.assert_not_called()
                self.assertEqual(remove.call_count, int(case == "fresh"))
                self.assertEqual(stop.call_count, int(case == "fresh"))

    def test_clipboard_proxy_preserves_admission_barrier_and_closes_on_failure(self):
        """The PTY relay starts after workload admission and is owned on every exit path."""
        from contextlib import contextmanager
        container = {**self._container(), "Id": "admitted"}
        for fail in (False, True):
            events, held = [], []
            process = mock.Mock()
            process.poll.return_value = None
            def wait():
                self.assertFalse(held)
                events.append("wait")
                return 0
            process.wait.side_effect = wait
            @contextmanager
            def lock(_workspace):
                held.append(True)
                try:
                    yield
                finally:
                    held.pop()
            def start(argv, **kwargs):
                self.assertTrue(held)
                self.assertIn(container["Id"], argv)
                events.append("start")
                return process
            @contextmanager
            def launcher(name):
                self.assertEqual(name, container["Id"])
                try:
                    yield start
                finally:
                    events.append("close")
            def ready(_name):
                self.assertTrue(held)
                events.append("ready")
                if fail:
                    raise OSError("admission failed")
                return events.count("ready") == 2
            with self.subTest(fail=fail), \
                 mock.patch.object(runtime, "workspace_transition_lock", side_effect=lock), \
                 mock.patch.object(runtime, "ensure_workspace_container"), \
                 mock.patch.object(runtime, "inspect_workspace_container", return_value=container), \
                 mock.patch.object(runtime.clipboard, "launcher", side_effect=launcher), \
                 mock.patch.object(runtime, "container_has_workloads", side_effect=ready), \
                 mock.patch.object(runtime, "cleanup_workspace_container_if_idle"):
                if fail:
                    with self.assertRaisesRegex(OSError, "admission failed"):
                        runtime.launch_in_workspace_container(self.spec, self.workspace, ["codex"], [], clipboard_input=True)
                    self.assertEqual(events, ["start", "ready", "close"])
                else:
                    self.assertEqual(runtime.launch_in_workspace_container(
                        self.spec, self.workspace, ["codex"], [], clipboard_input=True), 0)
                    self.assertEqual(events, ["start", "ready", "ready", "wait", "close"])


if __name__ == "__main__":
    unittest.main()
