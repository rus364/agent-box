"""Antigravity launch classification, image admission and workspace state."""

import contextlib
import io
import json
import os
import shlex
import shutil
import signal
import socket
import subprocess
from dataclasses import replace
from pathlib import Path
from unittest import TestCase, mock

from agent_box import (
    agy, agy_settings, cli, config, external_launch, herdr, launch_options, mcode, migrations, paths,
    personal_config, project_config, runtime, upgrades,
)
from agent_box import remote_control
from agent_box.config import AGENT_PROVIDERS, EXTERNAL_AGENTS, Config
from agent_box.errors import AgentBoxError
from agent_box.launch_options import LaunchOptions
from agent_box.mounts import MountError, check_mount_boundaries
from agent_box.workspace import Workspace
from test_external_config import agy_config
from test_notify_service import fixture_route, planned_notification_launch
from test_runtime import IsolatedRuntimeTest


class InvocationTests(TestCase):
    def test_classification_preserves_positional_prompts_and_flag_values(self):
        """Options can follow a prompt, while the first positional token decides subcommand dispatch."""
        for args, expected in (
            ([], (None, False, False, False, False)),
            (["-r", "--help"], (None, False, False, False, False)),
            (["--model=update", "--settings", "login", "--continue"], (None, False, False, False, False)),
            (["--", "--help"], (None, True, False, False, False)),
            (["--", "--version"], (None, True, False, False, False)),
            (["-p", "login", "--help"], (None, True, True, False, False)),
            (["-p", "--help"], (None, True, True, False, False)),
            (["-p=--help"], (None, False, True, False, False)),
            (["-p", "hello", "--output-format", "json"], (None, False, True, True, False)),
            (["hello", "--version"], (None, True, False, False, False)),
            (["hello", "-h"], (None, True, False, False, False)),
            (["hello", "login"], (None, False, False, False, False)),
            (["hello", "--json"], (None, False, False, True, False)),
            (["--print", "hello", "--", "update"], ("update", False, True, False, False)),
            (["--output-format", "stream-json", "--prompt", "models"], (None, False, True, True, False)),
            (["--", "login"], ("login", False, False, False, False)),
            (["--", "update", "--help"], ("update", True, False, False, False)),
            (["conversations", "--json"], ("conversations", False, False, True, False, True)),
            (["update", "--settings", "--help"], ("update", False, False, False, False)),
            (["login", "--no-browser"], ("login", False, False, False, False, False, True)),
            (["login", "--status"], ("login", False, False, False, False, True)),
            (["mcp", "list", "--help"], ("mcp", True, False, False, False, True)),
            (["mcp", "list"], ("mcp", False, False, False, False, True)),
            (["mcp", "add", "list"], ("mcp", False, False, False, False)),
            (["acp", "extra", "--login"], ("acp", False, False, False, False)),
            (["acp", "--dir", "--login"], ("acp", False, False, False, False)),
            (["acp", "--login"], ("acp", False, False, False, True)),
            (["help", "update"], ("help", True, False, False, False)),
            (["--version"], (None, True, False, False, False)),
            (["-h"], (None, True, False, False, False)),
            (["-V"], (None, False, False, False, False)),
        ):
            with self.subTest(args=args):
                self.assertEqual(agy.invocation(args), agy.Invocation(*expected))
        for flag in ("-p", "--print", "--prompt"):
            with self.subTest(flag=flag):
                self.assertTrue(agy.invocation([flag, "hello"]).batch)
                self.assertTrue(agy.invocation([f"{flag}=hello"]).batch)

    def test_tty_and_cluster_ownership_follow_different_requirements(self):
        """Machine output needs separate streams even when a workload owns local resources."""
        for args, detachable, workload, tty in (
            (["--resume=fixture"], True, True, True),
            (["-p", "prompt"], False, True, False),
            (["-p", "hello", "--output-format", "json"], False, True, False),
            (["hello", "login"], True, True, True),
            (["--output-format", "stream-json", "--print", "prompt"], False, True, False),
            (["--input-format", "stream-json", "--output-format", "stream-json"], False, True, False),
            (["--input-format=stream-json", "--output-format=stream-json"], False, True, False),
            (["--output-format=stream-json"], False, False, False),
            (["--input-format=stream-json", "--output-format=stream-json", "models"], False, False, False),
            (["--input-format=stream-json", "--output-format=stream-json", "--help"], False, False, False),
            (["--json"], False, False, False),
            (["models", "--json"], False, False, False),
            (["acp"], False, True, False),
            (["acp", "--login"], False, False, True),
            (["login", "--no-browser"], False, False, True),
            (["help"], False, False, True),
            (["--version"], False, False, True),
        ):
            with self.subTest(args=args):
                self.assertEqual(agy.interactive(args), detachable)
                self.assertEqual(agy.interactive(args, batch=True), workload)
                self.assertEqual(agy.use_tty(args, stderr_terminal=True), tty)
        self.assertTrue(agy.use_tty(["--resume", "fixture"], stderr_terminal=False))
        self.assertFalse(agy.use_tty(["--help"], stderr_terminal=False))

    def test_linked_worktree_options_preserve_native_settings_and_project_selection(self):
        """Only the active checkout gets an automatic grant to its common Git directory."""
        for dash in ("-", "--"):
            for option in ("settings=other.json", "project", "remote-agent", "new-project"):
                args = [dash + option, "fixture"] if option == "project" else [dash + option]
                with self.subTest(args=args):
                    self.assertFalse(agy.workflow_git_candidate(args))
        self.assertTrue(agy.workflow_git_candidate(["-log-file", "-settings=other.json", "--", "-project"]))
        self.assertTrue(agy.workflow_git_candidate(["-p", "--settings=other.json"]))
        self.assertFalse(agy.workflow_git_candidate(["-p", "--", "--settings=other.json"]))

    def test_linked_worktree_grant_recognizes_explicit_add_dir(self):
        """Only a matching native add-dir option already grants the common Git directory."""
        directory = Path("/fixture/.git")
        for args in (["-add-dir", str(directory)], [f"-add-dir={directory}"],
                     ["--add-dir", str(directory)], [f"--add-dir={directory}"],
                     ["-p", "--", f"--add-dir={directory}"]):
            with self.subTest(args=args):
                self.assertIs(agy.workflow_git_args(args, directory), args)
        for args in (["-prompt-interactive", f"-add-dir={directory}"], ["--", f"-add-dir={directory}"],
                     ["--print", f"--add-dir={directory}"], [f"--print=--add-dir={directory}"]):
            with self.subTest(args=args):
                self.assertEqual(agy.workflow_git_args(args, directory), ["--add-dir", str(directory), *args])

    def test_image_install_commands_get_an_actionable_diagnostic(self):
        """Image maintenance uses the launcher while informational invocations still pass through."""
        for command in ("update", "install"):
            with self.subTest(command=command):
                for prefix in ([], ["--"], ["-p", "hello", "--"]):
                    with self.assertRaisesRegex(AgentBoxError, "agent-box update.*agent-box build"):
                        agy.check_bundled_command([*prefix, command])
                agy.check_bundled_command([command, "--help"])
                agy.check_bundled_command(["--", command, "--help"])
                agy.check_bundled_command(["--print", command])

    def test_standalone_agy_login_and_named_external_launch_dispatch(self):
        """Ordinary auth commands retain the native route, while ext passes an explicit connection."""
        self.assertEqual(Config.from_dict({"agents": {"default": "agy"}}).agents.default, "agy")
        self.assertIn("agy", EXTERNAL_AGENTS)
        self.assertIn("agy", AGENT_PROVIDERS)
        with (mock.patch.object(cli.sys, "argv", ["agent-box", "--host", "agy", "login", "--no-browser"]),
              mock.patch.object(project_config, "load", return_value={}),
              mock.patch.object(upgrades, "before_launch"),
              mock.patch.object(runtime, "host_main", return_value=19) as launch,
              self.assertRaises(SystemExit) as result):
            cli.main()
        self.assertEqual(result.exception.code, 19)
        self.assertEqual(launch.call_args.args[:2], ("agy", ["login", "--no-browser"]))
        for host in (False, True):
            argv = ["agent-box", *(["--host"] if host else []), "ext", "lab", "agy", "-p", "prompt"]
            with (self.subTest(host=host), mock.patch.object(cli.sys, "argv", argv),
                  mock.patch.object(project_config, "load", return_value={}),
                  mock.patch.object(upgrades, "before_launch"),
                  mock.patch.object(runtime, "host_main", return_value=0) as direct,
                  mock.patch.object(runtime, "runtime_main") as container):
                if host:
                    with self.assertRaises(SystemExit) as result:
                        cli.main()
                    self.assertEqual(result.exception.code, 0)
                    self.assertEqual(direct.call_args.args[:2], ("agy", ["-p", "prompt"]))
                    self.assertEqual(direct.call_args.kwargs, {"api_provider": "lab", "before_launch": mock.ANY})
                else:
                    cli.main()
                    self.assertEqual(container.call_args.args[0], ["agy", "-p", "prompt"])
                    self.assertEqual(container.call_args.kwargs["api_provider"], "lab")

    def test_read_only_launches_skip_the_package_refresh(self):
        """A pending package update leaves profiles alone when Antigravity only displays information."""
        with (mock.patch.object(cli, "effective_config", return_value=Config.from_dict({"agents": {"default": "agy"}})),
              mock.patch.object(project_config, "load", return_value={}),
              mock.patch.object(upgrades, "before_launch") as refresh,
              mock.patch.object(runtime, "runtime_main") as boxed,
              mock.patch.object(runtime, "host_main", return_value=0) as hosted):
            for args in (["agy", "login", "--help"], ["agy", "--version"], ["agy", "models"],
                         ["agy", "mcp", "list"]):
                for flags in ([], ["--host"]):
                    with self.subTest(args=flags + args), mock.patch.object(cli.sys, "argv", ["agent-box", *flags, *args]):
                        if flags:
                            with self.assertRaises(SystemExit):
                                cli.main()
                        else:
                            cli.main()
            self.assertEqual(boxed.call_count, 4)
            self.assertTrue(all(call.kwargs["before_launch"] is None for call in boxed.call_args_list))
            self.assertEqual(hosted.call_count, 4)
            refresh.assert_not_called()
            with mock.patch.object(cli.sys, "argv", ["agent-box", "agy", "login"]):
                cli.main()
            self.assertIs(boxed.call_args.kwargs["before_launch"], refresh)


class WorkspaceLaunchTests(IsolatedRuntimeTest):
    def setUp(self):
        super().setUp()
        self.root = Path(self._state_tmp.name)
        project = self.root / "workspace"
        cwd = project / "subdir"
        cwd.mkdir(parents=True)
        self.workspace = Workspace(project, cwd)
        self.config = Config()
        self.target = self.root / "home" / ".gemini"
        self.enterContext(mock.patch.object(paths, "CONTAINER_AGY_ROOT", self.target))
        self.enterContext(mock.patch.object(paths, "HOST_PRIVATE_STATE_ROOT", self.root / "private"))
        self.real_launch_config = runtime.launch_config
        self.real_launch = runtime.launch_in_workspace_container
        for name, value in (("resolve_workspace", self.workspace), ("launch_config", self.config),
                            ("ensure_workspace_image", "sha256:fixture"), ("linked_common_directory", None)):
            self.enterContext(mock.patch.object(runtime, name, return_value=value))
        self.enterContext(mock.patch.object(runtime.host_podman, "require"))
        self.launch = self.enterContext(mock.patch.object(runtime, "launch_in_workspace_container", return_value=3))
        self.state = paths.agy_state_root(runtime.STATE_ROOT, runtime.workspace_identity(self.workspace))
        mounted = Path(f"/proc/{os.getpid()}/root") / self.target.relative_to("/")
        samefile = os.path.samefile
        self.enterContext(mock.patch.object(os.path, "samefile", side_effect=lambda source, target:
                                          samefile(source, self.state if target == mounted else target)))

    @staticmethod
    def join_policy():
        policy = Config()
        policy._box_policy = None
        return policy

    def plan_launch(self, args, options=None, status=3, *, api_provider=""):
        with self.assertRaises(SystemExit) as result:
            runtime.runtime_main(args, runtime.PACKAGE_ROOT, options or LaunchOptions(tmux=False),
                                 api_provider=api_provider)
        self.assertEqual(result.exception.code, status)
        return self.launch.call_args

    def test_named_launch_retains_workspace_argv_and_never_routes_to_remote_control(self):
        """Host and workspace commands dispatch the explicit endpoint before reaching the provider."""
        self.config.agents.external_apis.update(agy_config().agents.external_apis)
        self.config.agents.agy.remote_control = True
        args = ["-p", "prompt"]
        with (mock.patch.object(agy, "executable", return_value="/fixture/agy"),
              mock.patch.object(runtime, "remote_control_command") as remote,
              mock.patch.object(runtime.subprocess, "call", return_value=0) as call):
            box = self.plan_launch(["agy", *args], api_provider="lab").args[2]
            self.assertEqual(runtime.host_main("agy", args, LaunchOptions(tmux=False), api_provider="lab"), 0)
            host = call.call_args.args[0]
        for command, executable in ((box, agy.BINARY), (host, "/fixture/agy")):
            self.assertEqual(command[command.index("_external"):],
                             ["_external", "lab", "agy", executable, *args])
            self.assertNotIn("private-agy-key", str(command))
        remote.assert_not_called()

    def test_explicit_google_credentials_are_forwarded_by_name(self):
        """Other Gemini credential names do not put their values in Podman's arguments."""
        self.config.box.env.set["GOOGLE_API_KEY"] = "fixture-google-key"
        invocation, env = runtime.invocation_env(self.config, "agy")
        self.assertIn("GOOGLE_API_KEY", invocation)
        self.assertIn("GOOGLE_API_KEY", env)
        self.assertNotIn("fixture-google-key", str(invocation))

    def test_standalone_selection_keeps_native_model_arguments(self):
        """Standalone launches leave model and Orchestrator selection to the native conversation."""
        with (mock.patch.object(agy, "executable", return_value="/fixture/agy"),
              mock.patch.object(runtime.subprocess, "call", return_value=0) as call):
            for args in ([], ["--model", "claude-sonnet-5-5-low"],
                         ["--model", "gemini-pro-orchestrator-neon"]):
                with self.subTest(args=args):
                    box = self.plan_launch(["agy", *args]).args[2]
                    self.assertEqual(box[box.index(agy.BINARY):], [agy.BINARY, *args])
                    self.assertEqual(runtime.host_main("agy", args, LaunchOptions(tmux=False)), 0)
                    host = call.call_args.args[0]
                    self.assertEqual(host[host.index("/fixture/agy"):], ["/fixture/agy", *args])

    def test_default_and_explicit_dispatch_keep_state_and_subdirectory(self):
        """The package binary receives exact arguments with worktree-relative paths preserved."""
        self.config.agents.default = "agy"
        self.launch.return_value = -signal.SIGTERM
        args = ["--print", "--settings", "./cfg.json", "--", "--literal"]
        with mock.patch.object(runtime.sys.stderr, "isatty", return_value=True):
            for argv in (args, ["agy", *args]):
                spec, workspace, command, *_ = self.plan_launch(argv, status=143).args
                self.assertEqual(command, [agy.BINARY, *args])
                self.assertEqual(workspace.container_cwd, self.workspace.cwd)
                self.assertEqual(spec.binds[self.target], (self.state, False))
                default_home = paths.mcode_profile_home("default")
                mcode_root = runtime.mcode_state_root(runtime.STATE_ROOT, runtime.workspace_identity(self.workspace))
                self.assertEqual(spec.binds[default_home], (mcode_root / "default", False))
                self.assertEqual(spec.binds[default_home / "auth"], (default_home / "auth", False))
                self.assertFalse(self.launch.call_args.kwargs["tty"])
                self.assertIs(self.launch.call_args.kwargs["image_probe"], agy.check_image)

    def test_bypass_skips_agent_management_and_does_not_duplicate_native_flags(self):
        """Only box conversation processes use the saved bypass choice."""
        flag = "--dangerously-skip-permissions"
        self.config.agents.agy.bypass_permissions = True
        for args in (["login"], ["logout"], ["acp", "--login"], ["mcp", "list"], ["models"], ["usage"],
                     ["--help"], ["--version"]):
            with self.subTest(args=args):
                spec, _, command, *_ = self.plan_launch(["agy", *args]).args
                self.assertEqual(command, [agy.BINARY, *args])
                self.assertFalse(spec.agy_conversation)
        for args in ([], ["-p", "prompt"], ["acp"], ["--conversation", "fixture"],
                     ["--settings", '{"theme":"dark"}'], ["-log-file", flag], ["--", flag]):
            with self.subTest(args=args):
                spec, _, command, *_ = self.plan_launch(["agy", *args]).args
                self.assertEqual(command, [agy.BINARY, flag, *args])
                self.assertTrue(spec.agy_conversation)
        for explicit in (flag, flag + "=false", flag[1:] + "=false"):
            with self.subTest(explicit=explicit):
                spec, _, command, *_ = self.plan_launch(["agy", explicit]).args
                self.assertEqual(command, [agy.BINARY, explicit])
                self.assertTrue(spec.agy_conversation)

    def test_login_link_bootstrap_is_scoped_to_login_and_a_live_broker(self):
        """The CLI sees the synthetic display only for brokered login without a real display."""
        from agent_box.links import SOCKET_ENV

        self.config.box.links.enabled = True
        command = self.plan_launch(["agy", "login"]).args[2]
        self.assertEqual(command[-5:], ["_session", "agy", "--login-links", agy.BINARY, "login"])
        self.assertEqual(self.plan_launch(["agy", "models"]).args[2], [agy.BINARY, "models"])
        endpoint = str(self.root / "links.sock")
        with socket.socket(socket.AF_UNIX) as listener:
            self.assertNotIn("DISPLAY", agy.login_environment(["login"], {SOCKET_ENV: endpoint}))
            listener.bind(endpoint)
            self.assertEqual(agy.login_environment(["login"], {SOCKET_ENV: endpoint})["DISPLAY"], ":0")
            self.assertNotIn("DISPLAY", agy.login_environment(["models"], {SOCKET_ENV: endpoint}))
            self.assertNotIn("DISPLAY", agy.login_environment(["login", "--status"], {SOCKET_ENV: endpoint}))
            self.assertNotIn("DISPLAY", agy.login_environment(["login", "--no-browser"], {SOCKET_ENV: endpoint}))
            for display in ("DISPLAY", "WAYLAND_DISPLAY"):
                env = {SOCKET_ENV: endpoint, display: "existing-display"}
                self.assertIs(agy.login_environment(["login"], env), env)

    def test_unavailable_link_directory_does_not_stop_a_launch(self):
        """Forwarding is optional. The box and its nested sessions must agree that it is off."""
        self.config._project_base = Config()
        self.config.box.links.enabled = self.config._project_base.box.links.enabled = True
        self.config._launch = {"links": True}
        with (mock.patch.object(runtime.links, "LINKS_RUNTIME_DIR", self.root / "missing/links"),
              mock.patch.object(runtime, "warn") as warn):
            launch = self.plan_launch(["agy", "login"])
        self.assertEqual(sum("without host link forwarding" in str(call) for call in warn.call_args_list), 1)
        self.assertEqual(launch.args[2], [agy.BINARY, "login"])
        self.assertNotIn("missing/links", str(launch.args[0].create_argv))
        self.assertNotIn(runtime.links.SOCKET_ENV, str(launch.args[0].create_argv))
        self.assertFalse(runtime.workspace_box_policy(launch.args[0])["box"]["links"]["enabled"])
        self.assertFalse(self.config._project_base.box.links.enabled or self.config._launch["links"])
        # A replacement for a lost box keeps that access even if the directory works by then.
        spec = launch.args[0]
        shared = runtime.herdr.shared_policy(spec)
        previous = {"missing_snapshots": runtime.workspace_box_policy(spec)["missing_snapshots"],
                    "admitted_access": runtime.herdr.admitted_access(self.config)}
        self.config._project_base.box.links.enabled = self.config.box.links.enabled = True
        del self.config._missing_snapshots
        token = runtime.herdr._replacing.set(previous)
        self.addCleanup(runtime.herdr._replacing.reset, token)
        with (mock.patch.object(runtime.herdr, "require_recovery_terminal"),
              mock.patch.object(runtime.herdr, "replacement_available", return_value=True)):
            replacement = self.plan_launch(["agy", "login"]).args[0]
        self.assertEqual((replacement.recovery_config_hash, runtime.herdr.shared_policy(replacement)),
                         (spec.recovery_config_hash, shared))
        # The owner can also have replaced the box by hand with the same access.
        del replacement.creation_config._missing_snapshots
        self.assertEqual(runtime.herdr.shared_policy(replacement), shared)

    def test_state_always_mounted_and_old_box_rejected(self):
        """Every new box mounts workspace state and an old box gives stop and relaunch commands."""
        created, *_ = self.plan_launch(["shell"]).args
        self.assertEqual(created.binds[self.target], (self.state, False))
        old_binds = {dst: src for dst, src in created.binds.items() if dst != self.target}
        old_box = replace(created, binds=old_binds, admitted_id="fixture", creation_config=self.join_policy())
        with mock.patch.object(runtime, "existing_workspace_spec", return_value=old_box):
            with self.assertRaisesRegex(AgentBoxError, "agent-box stop.*agent-box agy"):
                runtime.runtime_main(["agy", "login"], runtime.PACKAGE_ROOT)
            self.assertNotIn(self.target, self.plan_launch(["agy", "--version"]).args[0].binds)
            with mock.patch.object(runtime, "warn") as warn:
                self.plan_launch(["shell"])
                warn.assert_called_once()
                self.assertRegex(warn.call_args.args[0], "agent-box stop.*agent-box shell")
        parsed, rest = launch_options.parse(["--agy-state", "shell"])
        self.assertEqual(parsed, LaunchOptions())
        self.assertEqual(rest, ["--agy-state", "shell"])
        with mock.patch.object(runtime, "existing_workspace_spec", return_value=replace(created, admitted_id="fixture", creation_config=self.join_policy())):
            joined = self.plan_launch(["agy", "login", "--no-browser"]).args[0]
            self.assertEqual(joined.binds[self.target], (self.state, False))
            self.assertEqual(joined.admitted_id, "fixture")
            self.assertEqual(self.plan_launch(["shell"]).args[0].binds, joined.binds)

    def test_redirected_state_blocks_launch(self):
        """A redirected Antigravity state directory blocks new launches and rejects old boxes without it."""
        without = self.plan_launch(["shell"]).args[0]
        self.launch.reset_mock()
        old_binds = {dst: src for dst, src in without.binds.items() if dst != self.target}
        self.state.mkdir(parents=True)
        redirected = self.root / "redirected-agy"
        self.state.rename(redirected)
        self.state.symlink_to(redirected, target_is_directory=True)

        existing = replace(without, binds=old_binds, admitted_id="fixture", creation_config=self.join_policy())
        with mock.patch.object(runtime, "existing_workspace_spec", return_value=None):
            with self.assertRaisesRegex(AgentBoxError, f"cannot verify workspace agy directory: {self.state}"):
                runtime.runtime_main(["shell"], runtime.PACKAGE_ROOT)
            with self.assertRaisesRegex(AgentBoxError, f"cannot verify workspace agy directory: {self.state}"):
                runtime.runtime_main(["agy", "login"], runtime.PACKAGE_ROOT)
            self.launch.assert_not_called()
        with mock.patch.object(runtime, "existing_workspace_spec", return_value=existing):
            with self.assertRaisesRegex(AgentBoxError, "agent-box stop.*agent-box agy"):
                runtime.runtime_main(["agy", "login"], runtime.PACKAGE_ROOT)
            self.launch.assert_not_called()

    def test_information_joins_leave_the_mounted_antigravity_profile_alone(self):
        """A query for any agent must not finish a previous session's profile setup."""
        created = self.plan_launch(["shell"]).args[0]
        existing = replace(created, admitted_id="fixture", creation_config=self.join_policy(),
                           setup_agy=False, requires_agy_profile=False)
        with mock.patch.object(runtime, "existing_workspace_spec", return_value=existing):
            for args in (["claude", "--help"], ["codex", "--version"], ["doctor"], ["agy", "--version"]):
                with self.subTest(args=args):
                    spec = self.plan_launch(args).args[0]
                    self.assertFalse(spec.setup_agy or spec.requires_agy_profile)
            self.assertTrue(self.plan_launch(["shell"]).args[0].setup_agy)

    def test_join_snapshots_and_doctor_flags_require_the_managed_bind(self):
        """A shell join keeps the box's state grant, while a native account bind grants nothing."""
        self.target.mkdir(parents=True)
        runtime_state = runtime.workspace_runtime_state(self.workspace)
        created = self.plan_launch(["shell"]).args[0]
        old_binds = {dst: src for dst, src in created.binds.items() if dst != self.target}
        native_binds = {**old_binds, self.target: (self.target, False)}
        for binds, bind_source, admitted in (
            (created.binds, self.state, True),
            (native_binds, self.target, False),
        ):
            with self.subTest(admitted=admitted):
                existing = replace(created, binds=binds, admitted_id="fixture", creation_config=self.join_policy())
                with mock.patch.object(runtime, "existing_workspace_spec", return_value=existing):
                    if admitted:
                        _, _, _, flags, _ = self.plan_launch(["shell"]).args
                        path = Path(next(flag.partition("=")[2] for flag in flags
                                         if flag.startswith("AGENT_BOX_RUNTIME_CONFIG=")))
                        source, target, read_only = runtime.tracker_mounts(self.config, runtime_state)[0]
                        self.assertTrue(read_only)
                        snapshot = source / path.relative_to(target)
                        self.assertIs(json.loads(snapshot.read_text())["agy_state"], admitted)
                    _, _, _, flags, _ = self.plan_launch(["doctor"]).args
                    self.assertIn(f"AGENT_BOX_AGY_STATE={int(admitted)}", flags)

    def test_state_survives_lifetime_preparation_and_keeps_a_private_mode(self):
        """Preparing a replacement box must reuse the existing login and conversation directory."""
        runtime_state = runtime.workspace_runtime_state(self.workspace)
        with (mock.patch.object(runtime, "ensure_state_dirs"),
              mock.patch.object(runtime, "seed_git_config"),
              mock.patch.object(runtime, "seed_state_dir")):
            runtime.prepare_container_lifetime_state(self.config, runtime_state=runtime_state)
            self.assertEqual(self.state.stat().st_mode & 0o777, 0o700)
            account = self.state / "antigravity-cli"
            account.mkdir()
            token = account / "antigravity-oauth-token"
            token.write_text("fixture")
            runtime.prepare_container_lifetime_state(self.config, runtime_state=runtime_state)
        self.assertEqual(token.read_text(), "fixture")

    def test_box_finalizes_once_using_mounted_skills_and_saved_settings(self):
        """A box created by an information command initializes its profile on the first ordinary launch."""
        initial = self.plan_launch(["agy", "--help"], LaunchOptions(tmux=False)).args[0]
        self.assertFalse(initial.setup_agy)
        self.assertFalse(initial.agy_conversation)
        self.assertTrue(self.plan_launch(["agy"]).args[0].setup_agy)
        container, skills = self.agy_container_fixture(target=self.root / "external-skills")
        running = replace(initial, admitted_id=container["Id"], creation_config=self.join_policy())
        self.config.agents.agy.workflow_permissions = True
        saved = Config()
        with (mock.patch.object(runtime, "existing_workspace_spec", return_value=running),
              mock.patch.object(runtime, "inspect_workspace_container", return_value=container),
              mock.patch.object(upgrades, "in_session", return_value=False),
              mock.patch.object(upgrades, "PACKAGE_APPLY_LOCK", self.root / "apply.lock"),
              mock.patch.object(runtime, "load_config", return_value=saved),
              mock.patch.object(runtime, "apply_config", wraps=runtime.apply_config) as apply):
            self.assertFalse(paths.agy_skills_config_path(self.state).exists())
            self.config.box.links.enabled = True
            for args in (["--help"], ["--version"], ["login", "--help"], ["login", "--status"],
                         ["models"], ["conversations", "--json"], ["mcp", "list"]):
                with self.subTest(args=args):
                    spec, _, command, *_ = self.plan_launch(["agy", *args]).args
                    self.assertFalse(spec.setup_agy)
                    self.assertEqual(command, [agy.BINARY, *args])
            apply.assert_not_called()
            self.assertFalse((self.state / agy_settings.WORKSPACE_SETUP).exists())
            spec = self.plan_launch(["shell"]).args[0]
            self.assertTrue(spec.setup_agy)
            with mock.patch.object(upgrades, "in_session", return_value=True):
                self.assertEqual(runtime.prepare_agy_box_profile(spec), [])
            self.assertFalse(paths.agy_skills_config_path(self.state).exists())
            runtime.prepare_agy_box_profile(spec)
            self.assertEqual(json.loads(paths.agy_skills_config_path(self.state).read_text()),
                             {"entries": [{"path": str(skills)}]})
            self.assertFalse(paths.agy_settings_path(self.state).exists())
            self.assertEqual(runtime.prepare_agy_box_profile(spec), [])
            apply.assert_called_once_with(saved, agy_workspace=self.state, agy_skills_dir=skills,
                                          agy_workflow_box=container, agy_workspace_ready=False)
            container["Mounts"].pop()
            self.assertIn("Cannot verify Antigravity's mounted skills", runtime.prepare_agy_box_profile(spec)[0])
            with mock.patch.object(runtime, "inspect_workspace_container", return_value=None):
                self.assertIn("Cannot verify the workspace box", runtime.prepare_agy_box_profile(spec)[0])
        self.assertEqual(agy_settings.cleanup_workspace_states(runtime.STATE_ROOT), [])
        self.assertFalse((self.state / agy_settings.WORKSPACE_SETUP).exists())

    def test_herdr_box_recovery_leaves_removed_native_permission_for_policy_check(self):
        """Recovery leaves policy intact, and ordinary admission retires ownership of missing grants."""
        container, _ = self.agy_container_fixture()
        self.config.agents.agy.workflow_permissions = True
        profile = paths.agy_settings_path(self.state)
        marker = paths.agy_permissions_marker_path(self.state)
        args = ["agy", "--conversation", "12345678-abcd-1234-abcd-123456789012"]
        with (mock.patch.object(runtime, "inspect_workspace_container", return_value=container),
              mock.patch.object(runtime, "load_config", return_value=self.config),
              mock.patch.object(config, "load_config", return_value=self.config),
              mock.patch.object(upgrades, "in_session", return_value=False),
              mock.patch.object(upgrades, "apply_lock", side_effect=contextlib.nullcontext)):
            ordinary = self.plan_launch(args).args[0]
            self.assertTrue(ordinary.setup_agy)
            runtime.prepare_agy_box_profile(ordinary, reconcile=ordinary.setup_agy)
            original = profile.read_bytes()
            owned = marker.read_bytes()
            policy = json.loads(original)
            policy["permissions"]["allow"].remove("command(git fetch)")
            profile.write_text(json.dumps(policy))
            edited = profile.read_bytes()

            with (mock.patch.object(herdr, "recovering", return_value=True),
                  mock.patch.object(herdr, "require_recovery_terminal"),
                  mock.patch.object(runtime, "apply_config", wraps=runtime.apply_config) as apply):
                replacement = self.plan_launch(args).args[0]
                self.assertTrue(replacement.requires_agy_profile)
                self.assertTrue(replacement.agy_conversation)
                runtime.prepare_agy_box_profile(replacement, reconcile=replacement.setup_agy)
                apply.assert_not_called()
            self.assertEqual(profile.read_bytes(), edited)
            self.assertEqual(marker.read_bytes(), owned)

            runtime.prepare_agy_box_profile(ordinary, reconcile=ordinary.setup_agy)
            self.assertEqual(profile.read_bytes(), edited)
            retained = json.loads(owned)
            retained["added"].remove("command(git fetch)")
            self.assertEqual(json.loads(marker.read_bytes()), retained)

    def agy_container_fixture(self, *, target=None):
        self.state.mkdir(parents=True)
        agents = self.root / "mounted-agents"
        agents.mkdir()
        skills = agents / "skills"
        if target is None:
            skills.mkdir()
        else:
            target.mkdir(parents=True)
            skills.symlink_to(target, target_is_directory=True)
        return self.agy_container(agents), skills

    def agy_container(self, agents, *, canonical_sources=False):
        skills = agents / "skills"
        with mock.patch.multiple(runtime, AGENTS_DIR=agents, AGENT_SKILLS_DIR=skills):
            shared = runtime.agent_tree_mounts()
        return {"Name": "fixture", "Id": "a" * 64, "State": {"Status": "running", "Pid": os.getpid()}, "Config": {
            "Labels": {runtime.WORKSPACE_CONTAINER_LABEL: "true",
                       runtime.WORKSPACE_CONTAINER_WORKSPACE_LABEL: self.state.name,
                       runtime.WORKSPACE_CONTAINER_SCHEMA_LABEL: runtime.WORKSPACE_CONTAINER_SCHEMA,
                       runtime.WORKSPACE_RUNTIME_LABEL: runtime.runtime_bundle.identity(runtime.PACKAGE_ROOT)},
            "Env": [f"AGENT_BOX_AGENTS_DIR={agents}"],
        }, "Mounts": [
            {"Type": "bind", "Destination": str(self.target), "Source": str(self.state), "RW": True},
            *({"Type": "bind", "Destination": str(dst),
               "Source": str(src.resolve() if canonical_sources else src), "RW": not ro}
              for src, dst, ro in shared),
        ]}

    def test_global_apply_uses_existing_boxes_mounts_and_revokes_saved_permissions(self):
        """Applying on the host retires owned grants and initializes the mounted custom skill source."""
        container, skills = self.agy_container_fixture(target=self.root / "mounted-agents/library")
        agy_settings.reconcile_settings(self.state, statusline=True, container=True)
        with (mock.patch.object(runtime.host_podman, "mount_inspector", return_value="/test/podman"),
              mock.patch.object(runtime, "managed_container_names", return_value=["fixture"]),
              mock.patch.object(runtime.subprocess, "run", return_value=subprocess.CompletedProcess(
                  [], 0, json.dumps([container]), "")),
              mock.patch.object(runtime, "apply_desktop_settings", return_value=[]),
              mock.patch.object(runtime.mcode_bridge, "cleanup_profiles", return_value=[])):
            runtime.apply_config(Config())
        self.assertEqual(json.loads(paths.agy_settings_path(self.state).read_text()), {})
        self.assertEqual(json.loads(paths.agy_skills_config_path(self.state).read_text()),
                         {"entries": [{"path": str(skills)}]})
        self.assertEqual((self.state / agy_settings.WORKSPACE_SETUP).read_text().strip(), container["Id"])

    def test_mounted_agy_skills_checks_the_actual_link_and_target_binds(self):
        """A valid host target alone cannot justify registering a redirected or dangling box path."""
        container, skills = self.agy_container_fixture()
        self.assertEqual(runtime.mounted_agy_skills(container), skills)
        container["Mounts"] = [mount for mount in container["Mounts"] if mount["Destination"] != str(skills)]
        skills.rmdir()
        target = self.root / "outside" / "dir"
        target.mkdir(parents=True)
        target_mount = {"Type": "bind", "Destination": str(target), "Source": str(target), "RW": True}
        for label, symlink, mounts, allowed in (
            ("relative target", "../outside/dir", [target_mount], True),
            ("unmounted target", target, [], False),
            ("redirected target", target, [dict(target_mount, Source=str(self.root))], False),
            ("named volume", target, [dict(target_mount, Type="volume")], False),
            ("broken target", target.parent / "missing", [], False),
            ("loop", skills, [], False),
        ):
            with self.subTest(label=label):
                skills.symlink_to(symlink, target_is_directory=True)
                box = dict(container, Mounts=[*container["Mounts"], *mounts])
                if allowed:
                    self.assertEqual(runtime.mounted_agy_skills(box), skills)
                else:
                    with self.assertRaisesRegex(AgentBoxError, "Cannot verify Antigravity's mounted skills"):
                        runtime.mounted_agy_skills(box)
                skills.unlink()
        intermediate = target.parent / "alias"
        intermediate.symlink_to(target, target_is_directory=True)
        skills.symlink_to(intermediate, target_is_directory=True)
        with self.assertRaisesRegex(AgentBoxError, "unverified symlink"):
            runtime.mounted_agy_skills(dict(container, Mounts=[*container["Mounts"], target_mount]))
        container["Config"].pop("Env")
        skills.unlink()
        skills.symlink_to(target, target_is_directory=True)
        with mock.patch.object(paths, "DEFAULT_AGENTS_DIR", skills.parent):
            box = dict(container, Mounts=[*container["Mounts"], target_mount])
            self.assertEqual(runtime.mounted_agy_skills(box), skills)
            with self.assertRaisesRegex(AgentBoxError, "has no matching bind mount"):
                runtime.mounted_agy_skills(container)
        with mock.patch.object(paths, "DEFAULT_AGENTS_DIR", self.root / "missing-default-agents"):
            self.assertEqual(runtime.mounted_agy_skills(container), paths.DEFAULT_AGENTS_DIR / "skills")

    def test_mounted_agy_skills_accepts_a_bound_agents_alias(self):
        """Podman can mount the selected tree at its logical path using its canonical source."""
        self.state.mkdir(parents=True)
        actual = self.root / "actual" / "agents"
        (actual / "skills").mkdir(parents=True)
        alias = self.root / "agents-alias"
        alias.symlink_to(actual, target_is_directory=True)
        parent_alias = self.root / "parent-alias"
        parent_alias.symlink_to(actual.parent, target_is_directory=True)
        for agents in (alias, parent_alias / "agents"):
            for canonical in (False, True):
                with self.subTest(agents=agents, canonical=canonical):
                    container = self.agy_container(agents, canonical_sources=canonical)
                    self.assertEqual(runtime.mounted_agy_skills(container), agents / "skills")
                    container["Mounts"][-1]["Source"] = str(actual.parent)
                    with self.assertRaisesRegex(AgentBoxError, "has no matching bind mount"):
                        runtime.mounted_agy_skills(container)
        container = self.agy_container(alias)
        for target in (self.root / "missing", alias):
            with self.subTest(target=target):
                alias.unlink()
                alias.symlink_to(target, target_is_directory=True)
                with self.assertRaisesRegex(AgentBoxError, "Cannot verify Antigravity's mounted skills"):
                    runtime.mounted_agy_skills(container)

    def test_mounted_agy_skills_rejects_a_replaced_bind_source(self):
        """A symlink validated against the replacement tree may lead elsewhere in the running box."""
        container, skills = self.agy_container_fixture(target=self.root / "symlink-target")
        agents = skills.parent
        original = agents.rename(agents.with_name("original"))
        agents.mkdir()
        skills.symlink_to(self.root / "symlink-target")
        mounted = Path(f"/proc/{os.getpid()}/root") / agents.relative_to("/")
        samefile = os.path.samefile
        with mock.patch.object(os.path, "samefile", side_effect=lambda source, target:
                               samefile(source, original if target == mounted else target)):
            with self.assertRaisesRegex(AgentBoxError, "mounted skills.*different directory"):
                runtime.mounted_agy_skills(container)

    def stage_workflow_startup(self):
        # The checkout name can contain characters Bash must never expand in BASH_ENV.
        package = self.root / "agent_box"
        package.mkdir()
        shutil.copy(paths.PACKAGE_ROOT / agy.WORKFLOW_STARTUP, package)
        self.enterContext(mock.patch.object(paths, "PACKAGE_ROOT", package))

    def linked_checkout(self):
        primary = self.root / "primary [1]"
        env = dict(os.environ, GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull)
        subprocess.run(["git", "init", "-q", str(primary)], env=env, check=True, umask=0o022)
        subprocess.run(["git", "-C", str(primary), "-c", "user.name=Test", "-c", "user.email=test@example.invalid",
                        "commit", "--allow-empty", "-qm", "fixture"], env=env, check=True, umask=0o022)
        linked = self.root / "linked"
        subprocess.run(["git", "-C", str(primary), "worktree", "add", "-qb", "linked", str(linked)],
                       env=env, check=True, umask=0o022)
        self.config.workflow.enabled = True
        self.config.agents.agy.workflow_permissions = True
        self.config.tracker.provider = "vikunja"
        self.config._launch = {"project": "fixture", "tracker": "https://example.invalid"}
        self.enterContext(mock.patch.object(runtime, "prepare_repository_guidance"))
        return primary / ".git", linked, env

    def assert_host_session(self, call, expected):
        command = call.args[0]
        self.assertEqual(command[:2], [expected[0], "--settings"])
        self.assertEqual(command[3:], expected[1:])
        snapshot = call.kwargs["env"]["AGENT_BOX_RUNTIME_CONFIG"]
        self.assertEqual(json.loads(Path(command[2]).read_text()),
                         {"permissions": {"allow": [f"read_file({snapshot})"]}})

    def assert_box_session(self, spec, command, flags, args, native):
        self.assertEqual(command[:2], [agy.BINARY, "--settings"])
        self.assertEqual(command[3:], args)
        target = Path(next(flag.split("=", 1)[1] for flag in flags if flag.startswith("AGENT_BOX_RUNTIME_CONFIG=")))
        mount = runtime.CONTAINER_TRACKER_RUNTIME_DIR
        source, readonly = spec.binds[mount]
        self.assertTrue(readonly)
        overlay = source / Path(command[2]).relative_to(mount)
        self.assertEqual(json.loads(overlay.read_text()), {"permissions": {
            **native, "allow": [*native.get("allow", []), f"read_file({target})"]}})
        self.assertEqual(overlay.stat().st_mode & 0o777, 0o600)

    def test_zero_umask_terminal_keeps_the_linked_index_safe_across_host_launches(self):
        """Git init and branch changes must preserve sharing policy and the next linked grant."""
        self.stage_workflow_startup()
        common, linked, env = self.linked_checkout()
        index = common / "worktrees/linked/index"
        (common / "sharing.inc").write_text("[core]\nsharedRepository = 0644\n")
        with (common / "config").open("a") as stream:
            stream.write('[includeIf "onbranch:custom"]\npath = sharing.inc\n')
        saved = (common / "config").read_bytes()
        self.config.box.env.set["SHELL"] = "/bin/bash"
        with (mock.patch.object(runtime, "resolved_workspace", return_value=Workspace(linked, linked)),
              mock.patch.object(runtime.host_k3s, "reserve", return_value=None),
              mock.patch.object(agy, "executable", return_value="/fixture/agy"),
              mock.patch.object(runtime.subprocess, "call", return_value=0) as call):
            for change, command in (("first", "git init -q && git switch -qc custom && git config core.sharedRepository"),
                                    ("second", "git switch -q linked")):
                self.assertEqual(runtime.host_main("agy", ["--print", "fixture"], LaunchOptions(tmux=False)), 0)
                self.assert_host_session(call.call_args, ["/fixture/agy", "--add-dir", str(common), "--print", "fixture"])
                terminal = call.call_args.kwargs["env"]
                self.assertEqual(terminal["SHELL"], "/bin/bash")
                self.assertEqual({k: v for k, v in terminal.items() if k.startswith("GIT_")},
                                 {k: v for k, v in env.items() if k.startswith("GIT_")})
                (linked / "sample").write_text(change)
                # A Bash launcher can run before agy resets the terminal's mask.
                result = subprocess.run(
                    ["bash", "-c", 'umask 0000; exec bash -c "$1"', "agy", command + " && git add sample"],
                    cwd=linked, env=terminal, text=True, capture_output=True, check=True, umask=0,
                )
                self.assertEqual(result.stdout.strip(), "0644" if change == "first" else "")
                self.assertEqual(index.stat().st_mode & 0o022, 0)
                self.assertEqual((common / "config").read_bytes(), saved)
            self.assertEqual(runtime.agy_workflow_git(self.config, linked, env), common)

    def test_workflow_bash_only_repairs_zero_and_keeps_stricter_launch_masks(self):
        """A private launch and an already configured command shell both keep their masks."""
        self.stage_workflow_startup()
        for launch, current, expected in ((0, 0, 0o022), (0o077, 0, 0o077), (0o022, 0o027, 0o027)):
            with self.subTest(launch=launch, current=current):
                previous = os.umask(launch)
                try:
                    shell = runtime.agy_workflow_shell({})
                finally:
                    os.umask(previous)
                output = subprocess.check_output(["bash", "-c", "umask"], env=shell, umask=current)
                self.assertEqual(int(output, 8), expected)

    def test_named_agy_keeps_workflow_startup_only_for_the_original_conversation(self):
        """The ordinary ext wrapper passes the hook through, while a nested role starts clean."""
        self.stage_workflow_startup()
        settings = agy_config()
        shell = runtime.agy_workflow_shell({})
        _, terminal = external_launch.prepare(["agy"], "lab", "agy", settings, self.root, shell)
        self.assertLessEqual(shell.items(), terminal.items())
        mask = subprocess.check_output(["bash", "-c", "umask"], env=terminal, umask=0)
        self.assertEqual(int(mask, 8) & 0o022, 0o022)
        self.assertFalse(shell.keys() & external_launch.builtin_environment(terminal).keys())
        terminal["BASH_ENV"] = "/fixture/startup"
        self.assertEqual(external_launch.builtin_environment(terminal)["BASH_ENV"], "/fixture/startup")

    def test_workflow_shell_preserves_startup_and_rejects_bash_expansion_without_losing_git(self):
        """An optional startup file must never override the user's policy or run path substitutions."""
        common, linked, _ = self.linked_checkout()
        unsafe = self.root / "$(echo expansion)"
        unsafe.mkdir()
        (unsafe / agy.WORKFLOW_STARTUP).touch()
        with (mock.patch.object(runtime, "resolved_workspace", return_value=Workspace(linked, linked)),
              mock.patch.object(runtime.host_k3s, "reserve", return_value=None),
              mock.patch.object(agy, "executable", return_value="/fixture/agy"),
              mock.patch.object(runtime.subprocess, "call", return_value=0) as call):
            for startup in ({"SHELL": "/bin/sh"}, {"BASH_ENV": ""}, {"BASH_ENV": "/custom"}, {"ENV": "/profile"}, {}):
                with (self.subTest(startup=startup), mock.patch.dict(self.config.box.env.set, startup),
                      mock.patch.object(paths, "PACKAGE_ROOT", paths.PACKAGE_ROOT if startup else unsafe),
                      mock.patch.object(runtime, "warn") as warn):
                    self.assertEqual(runtime.host_main("agy", [], LaunchOptions(tmux=False)), 0)
                    self.assert_host_session(call.call_args, ["/fixture/agy", "--add-dir", str(common)])
                    terminal = call.call_args.kwargs["env"]
                    self.assertLessEqual(startup.items(), terminal.items())
                    self.assertEqual(terminal.get("BASH_ENV"), startup.get("BASH_ENV"))
                    self.assertNotIn(agy.WORKFLOW_UMASK, terminal)
                    self.assertIn("umask 0022", warn.call_args.args[0])

    def linked_container(self, common, linked):
        container = self.agy_container(self.root / "agents")
        container["Config"]["Labels"][runtime.WORKSPACE_CONTAINER_WORKSPACE_LABEL] = runtime.workspace_identity(
            Workspace(linked, linked))
        container["Mounts"] = [{"Type": "bind", "Destination": str(p), "Source": str(p), "RW": True}
                               for p in (linked, common)]
        return container

    @staticmethod
    def exec_environment(flags, process):
        values = {}
        for item in flags:
            name, sep, value = item.partition("=")
            values[name] = value if sep else process[name]
        return values

    def test_linked_box_preserves_shell_settings_for_direct_exec_and_tmux(self):
        """The packaged startup must not replace a stricter image policy in either launch path."""
        common, linked, _ = self.linked_checkout()
        container = self.linked_container(common, linked)
        startup = self.root / "private.sh"
        startup.write_text("umask 0077\n")
        packaged = str(runtime.CONTAINER_LAUNCHER_ROOT / "agent_box" / agy.WORKFLOW_STARTUP)
        with (mock.patch.object(runtime, "resolved_workspace", return_value=Workspace(linked, linked)),
              mock.patch.object(runtime, "running_box_checkout", return_value=(linked, common / "worktrees/linked", common)),
              mock.patch.object(runtime.sys.stdin, "isatty", return_value=True),
              mock.patch.object(runtime.sys.stdout, "isatty", return_value=True),
              mock.patch.object(runtime, "announce_existing_sessions"),
              mock.patch.object(runtime.TmuxSession, "finish", return_value=3),
              mock.patch.object(runtime, "warn")):
            for tmux in (False, True):
                for base, explicit, use_package in (
                    ({}, {}, True),
                    ({"BASH_ENV": str(startup)}, {}, False),
                    ({"BASH_ENV": ""}, {}, False),
                    ({"ENV": "/profile"}, {}, False),
                    ({"SHELL": "/bin/sh"}, {}, False),
                    ({"SHELL": "/bin/sh"}, {"SHELL": "/bin/bash"}, True),
                    ({"BASH_ENV": "/image"}, {"BASH_ENV": str(startup)}, False),
                ):
                    with (self.subTest(tmux=tmux, base=base, explicit=explicit),
                          mock.patch.dict(self.config.box.env.set, explicit)):
                        launch = self.plan_launch(["agy"], LaunchOptions(tmux=tmux))
                        container["Config"]["Env"] = ["UNRELATED=private", *(f"{k}={v}" for k, v in base.items())]
                        with mock.patch.object(runtime, "inspect_workspace_container", return_value=container) as inspect:
                            command, flags, process, pane = launch.kwargs["prepare_invocation"]()
                        inspect.assert_called_once_with(launch.args[0].name)
                        self.assertEqual(command[-2:], ["--add-dir", str(common)])
                        overlay = pane[2] if tmux else self.exec_environment(flags, process)
                        self.assertNotIn("UNRELATED", overlay)
                        self.assertEqual(agy.WORKFLOW_UMASK in overlay, use_package)
                        shell = {key: overlay[key] for key in ("SHELL", "BASH_ENV", "ENV") if key in overlay}
                        self.assertEqual(shell, explicit | ({"BASH_ENV": packaged} if use_package else {}))
                        terminal = base | overlay
                        if terminal.get("BASH_ENV") == str(startup):
                            mask = subprocess.check_output(["bash", "-c", "umask"], env=terminal, umask=0)
                            self.assertEqual(int(mask, 8), 0o077)

    def test_linked_box_uses_its_own_startup_and_can_relaunch_after_add(self):
        """The box uses its mounted script and selected environment, independent of host startup."""
        common, linked, env = self.linked_checkout()
        container = self.linked_container(common, linked)
        self.config.box.env.set["GIT_CONFIG_GLOBAL"] = str(self.root / "gitconfig")
        package = runtime.CONTAINER_LAUNCHER_ROOT / "agent_box"
        run = subprocess.run

        def in_box(command, **kwargs):
            self.assertEqual(command[:3], ["podman", "exec", f"--workdir={linked}"])
            self.assertIn("--env=GIT_CONFIG_GLOBAL", command)
            kwargs["cwd"] = linked
            return run(command[command.index(container["Id"]) + 1:], **kwargs)

        def prepare(*, old_launcher=False):
            # Each launch owns a fresh snapshot and creates its settings file exactly once.
            launch = self.plan_launch(["agy", "--print", "fixture"])
            spec = launch.args[0]
            if old_launcher:
                spec.binds[package] = (self.root / "old-launcher", True)
            with mock.patch.object(runtime.subprocess, "run", side_effect=in_box):
                command, invocation, process, _ = launch.kwargs["prepare_invocation"]()
            self.assert_box_session(spec, command, invocation, ["--add-dir", str(common), "--print", "fixture"], {})
            return invocation, process, spec.binds[package][0]

        with (mock.patch.object(runtime, "resolved_workspace", return_value=Workspace(linked, linked)),
              mock.patch.object(runtime, "inspect_workspace_container", return_value=container),
              mock.patch.dict(os.environ, BASH_ENV="/host/startup", SHELL="/bin/sh")):
            invocation, process, source = prepare()
            terminal = env | self.exec_environment(invocation, process)
            self.assertEqual(terminal["BASH_ENV"], str(package / agy.WORKFLOW_STARTUP))
            terminal["BASH_ENV"] = str(source / agy.WORKFLOW_STARTUP)
            (linked / "sample").write_text("change")
            run(["bash", "-c", "git add sample"], cwd=linked, env=terminal, check=True, umask=0)
            self.assertEqual((common / "worktrees/linked/index").stat().st_mode & 0o022, 0)
            invocation, *_ = prepare()
            self.assertIn(f"BASH_ENV={package / agy.WORKFLOW_STARTUP}", invocation)
            with mock.patch.object(runtime, "warn") as warn:
                invocation, *_ = prepare(old_launcher=True)
                self.assertFalse(any(item.startswith("BASH_ENV") for item in invocation))
                self.assertIn("agent-box stop", warn.call_args.args[0])
            self.config.box.env.forward.append("BASH_ENV")
            with mock.patch.object(runtime, "warn"):
                invocation, *_ = prepare()
            self.assertEqual([item for item in invocation if item.startswith("BASH_ENV")], ["BASH_ENV"])

    def test_explicit_sharing_and_unsafe_index_are_left_to_the_owner(self):
        """A repository choice takes precedence, and an unsafe existing file needs manual recovery."""
        common, linked, env = self.linked_checkout()
        with mock.patch.object(runtime, "warn"):
            self.assertIsNone(runtime.agy_workflow_git(self.config, linked, env | {"GIT_CONFIG_COUNT": "0"}))
        subprocess.run(["git", "config", "core.sharedRepository", "false"], cwd=linked, env=env,
                       check=True, umask=0o022)
        self.assertEqual(runtime.agy_workflow_git(self.config, linked, env), common)
        index = common / "worktrees/linked/index"
        index.chmod(0o666)
        with mock.patch.object(runtime, "warn") as warn:
            self.assertIsNone(runtime.agy_workflow_git(self.config, linked, env))
            message = warn.call_args.args[0]
            self.assertIn(str(index), message)
            self.assertIn("0666", message)
            self.assertIn("chmod go-w", message)
        self.assertEqual(index.stat().st_mode & 0o777, 0o666)

    def test_workflow_snapshot_uses_the_final_workspace_profile_and_visible_mount(self):
        """A fresh profile can gain Git rules during admission, or lose them before the next launch."""
        self.config.workflow.enabled = True
        self.config.agents.agy.workflow_permissions = True
        common = self.root / "main/.git"
        profile = paths.agy_settings_path(self.state)
        native = {"allow": ["command(git status)", "command(private argument)"],
                  "ask": ["command(git add)"], "deny": ["read_file(/private)"]}
        args = ["-p", "status"]
        with (mock.patch.object(runtime, "prepare_repository_guidance"),
              mock.patch.object(runtime, "agy_workflow_git", return_value=common) as check):
            launch = self.plan_launch(["agy", *args])
            profile.parent.mkdir(parents=True, exist_ok=True)
            profile.write_text(json.dumps({"permissions": native, "theme": "personal"}))
            original = profile.read_bytes()
            command, flags, _, _ = launch.kwargs["prepare_invocation"]()
        check.assert_called_once()
        self.assert_box_session(launch.args[0], command, flags, ["--add-dir", str(common), *args], native)
        self.assertNotIn("private argument", str(command))
        self.assertEqual(profile.read_bytes(), original)

    def test_session_reads_leave_explicit_settings_and_non_conversations_alone(self):
        """A native policy override owns the entire session, even with both read integrations enabled."""
        self.config.agents.agy.workflow_permissions = self.config.agents.funes = True
        with (mock.patch.object(agy, "executable", return_value="/fixture/agy"),
              mock.patch.object(runtime.host_k3s, "reserve", return_value=None),
              mock.patch.object(runtime.funes, "launch", return_value=[]),
              mock.patch.object(runtime.subprocess, "call", return_value=0) as call,
              mock.patch.object(runtime, "warn") as warn):
            for args in (["--settings", "user.json"], ["-settings={\"permissions\":{}}"], ["--gemini_dir", "other"],
                         ["--help"], ["models"], ["login"], ["acp", "--login"], ["conversations", "list"]):
                with self.subTest(args=args):
                    warn.reset_mock()
                    runtime.host_main("agy", args, LaunchOptions(tmux=False))
                    self.assertEqual(call.call_args.args[0], ["/fixture/agy", *args])
                    self.assertEqual("Omit it" in str(warn.call_args_list), agy.invocation(args).conversation)
            with mock.patch.dict(os.environ, {"AGENT_BOX_MANAGED_ROLE": "worker"}):
                runtime.host_main("agy", ["--print", "task"], LaunchOptions(tmux=False))
                self.assertEqual(call.call_args.args[0], ["/fixture/agy", "--print", "task"])
                self.assertEqual(self.plan_launch(["agy"]).args[2], [agy.BINARY])

    def test_generated_settings_reach_remote_control_after_native_eligibility_checks(self):
        """A generated policy must not turn off Remote Control or install a browser registration."""
        self.config.agents.agy.workflow_permissions = self.config.agents.agy.remote_control = True
        with (mock.patch.object(agy, "executable", return_value="/fixture/agy"),
              mock.patch.object(runtime.host_k3s, "reserve", return_value=None),
              mock.patch.object(runtime, "remote_control_invocation", return_value=True),
              mock.patch.object(runtime.subprocess, "call", return_value=0) as call,
              mock.patch.object(agy, "api_key_billing", return_value=False),
              mock.patch.object(runtime.host_k3s, "register_provider"),
              mock.patch.object(os, "execvp", side_effect=SystemExit(0)) as execute):
            runtime.host_main("agy", [], LaunchOptions(tmux=False))
            session = runtime.helper_arguments(call.call_args.args[0], container=False)
            self.assertEqual(session[:2], ["_session", "agy"])
            prefix, provider = runtime.agy_bridge.split_command(remote_control.agy_command(session[2:]))
            with self.assertRaises(SystemExit):
                runtime.agy_bridge.start(prefix[-1], provider)
            command = execute.call_args.args[1]
            self.assertEqual(command[:2], ["/fixture/agy", "--settings"])
            self.assertEqual(command[3:], ["--remote-control"])
            snapshot = call.call_args.kwargs["env"]["AGENT_BOX_RUNTIME_CONFIG"]
            self.assertEqual(json.loads(Path(command[2]).read_text()),
                             {"permissions": {"allow": [f"read_file({snapshot})"]}})
            self.assertFalse(paths.agy_config_dir().exists())

    def test_linked_worktree_workflow_launch_adds_only_verified_common_git(self):
        """The per-session snapshot must not change which checkouts get a common Git directory."""
        self.stage_workflow_startup()
        common, linked, env = self.linked_checkout()
        primary = common.parent
        args = ["--add-dir", "/somewhere", "--", "--settings"]
        with (mock.patch.object(runtime.shutil, "which", return_value="/usr/sbin/agy"),
              mock.patch.object(runtime.host_k3s, "reserve", return_value=None)):
            for opt_in, root, native, expected in (
                (False, linked, args, args),
                (True, primary, args, args),
                (True, linked, args, ["--add-dir", str(common), *args]),
                (True, linked, ["--settings", "{}"], ["--settings", "{}"]),
            ):
                with (self.subTest(opt_in=opt_in, root=root, native=native),
                      mock.patch.object(runtime, "resolved_workspace", return_value=Workspace(root, root)),
                      mock.patch.object(runtime.subprocess, "call", return_value=0) as call):
                    self.config.agents.agy.workflow_permissions = opt_in
                    self.assertEqual(runtime.host_main("agy", native, LaunchOptions(tmux=False)), 0)
                    if opt_in and native == args:
                        self.assert_host_session(call.call_args, ["/usr/sbin/agy", *expected])
                    else:
                        self.assertEqual(call.call_args.args[0], ["/usr/sbin/agy", *expected])
                    self.assertEqual("BASH_ENV" in call.call_args.kwargs["env"], expected != native)
            self.config.agents.agy.remote_control = True
            with (mock.patch.object(runtime, "resolved_workspace", return_value=Workspace(linked, linked)),
                  mock.patch.object(runtime, "remote_control_invocation", return_value=True),
                  mock.patch.object(runtime.subprocess, "call", return_value=0) as call):
                self.assertEqual(runtime.host_main("agy", [], LaunchOptions(tmux=False)), 0)
                session = runtime.helper_arguments(call.call_args.args[0], container=False)
                self.assertEqual(session[:2], ["_session", "agy"])
                _, native = runtime.agy_bridge.split_command(session[2:])
                self.assertEqual(native, ["/usr/sbin/agy", "--add-dir", str(common)])
                self.assertEqual(call.call_args.kwargs["env"]["AGENT_BOX_WORKFLOW_STATE"],
                                 str(runtime.WORKFLOW_STATE))
            metadata = common / "worktrees/linked"
            container = self.agy_container(self.root / "agents")
            container["Mounts"] = [
                {"Type": "bind", "Destination": str(path), "Source": str(path), "RW": True}
                for path in (linked, common, metadata)
            ]
            spec = replace(self.plan_launch(["shell"]).args[0], admitted_id=container["Id"])
            with (mock.patch.object(runtime, "inspect_workspace_container", return_value=container) as inspect,
                  mock.patch.object(runtime, "running_box_checkout", return_value=(linked, metadata, common)) as probe,
                  mock.patch.object(runtime, "warn") as warn):
                self.assertEqual(runtime.agy_workflow_git(self.config, linked, env, spec=spec), common)
                inspect.assert_called_once_with(container["Id"])
                probe.assert_called_once_with(container["Id"], linked, env)
                warn.assert_not_called()
                container["Mounts"][1]["RW"] = False
                self.assertIsNone(runtime.agy_workflow_git(self.config, linked, env, spec=spec))
                container["Mounts"][1]["RW"] = True

                # Podman continues to see its original inode after replacement,
                # even though inspection and Git still report the same paths.
                samefile = os.path.samefile
                for replaced in (common, metadata):
                    with self.subTest(replaced=replaced):
                        old = replaced.rename(replaced.with_name("pinned"))
                        shutil.copytree(old, replaced)
                        mounted = Path(f"/proc/{os.getpid()}/root") / replaced.relative_to("/")

                        def pinned(source, target):
                            return samefile(source, old / target.relative_to(mounted)
                                            if target.is_relative_to(mounted) else target)

                        warn.reset_mock()
                        with mock.patch.object(os.path, "samefile", side_effect=pinned):
                            self.assertIsNone(runtime.agy_workflow_git(self.config, linked, env, spec=spec))
                        self.assertIn("linked-worktree Git metadata", warn.call_args.args[0])
                        shutil.rmtree(replaced)
                        old.rename(replaced)
                for invalid in (None, {**container, "State": {"Status": "running"}}):
                    with self.subTest(inspection=invalid is not None):
                        inspect.return_value = invalid
                        self.assertIsNone(runtime.agy_workflow_git(self.config, linked, env, spec=spec))
            backlink = common / "worktrees/linked/gitdir"
            backlink.write_text(str(primary / ".git") + "\n")
            self.assertIsNone(runtime.agy_workflow_git(self.config, linked, env))

    def test_current_package_refuses_stale_native_workflow_grants_after_interrupted_apply(self):
        """A host conversation cannot inherit grants that a failed apply left behind."""
        settings = self.config
        settings.agents.agy.workflow_permissions = True
        workflow = self.root / "workflow"
        profile = paths.agy_settings_path()
        marker = paths.agy_permissions_marker_path()
        saved = self.root / "config.json"
        applied = self.root / "applied.json"
        profile.parent.mkdir(parents=True)
        user = {"allow": ["command(git status)", "command(custom)"], "ask": ["command(git fetch)"]}
        profile.write_text(json.dumps({"permissions": user}))
        native_write = agy_settings.write_shared_text

        def interrupted(*args, **kwargs):
            native_write(*args, **kwargs)
            raise KeyboardInterrupt

        with (mock.patch.dict(os.environ, {}, clear=True),
              mock.patch.object(paths, "WORKFLOW_STATE", workflow),
              mock.patch.object(config, "CONFIG_FILE", saved),
              mock.patch.multiple(upgrades, APPLIED_PACKAGE=applied, PACKAGE_APPLY_LOCK=self.root / "apply.lock"),
              mock.patch.object(upgrades, "in_session", return_value=False),
              mock.patch.object(runtime.host_k3s, "admission_lock", side_effect=contextlib.nullcontext),
              mock.patch.object(runtime.host_k3s, "reserve", return_value=None),
              mock.patch.multiple(runtime, agy_box_apply_targets=mock.Mock(return_value={}),
                                  apply_desktop_settings=mock.Mock(return_value=[]),
                                  resolved_workspace=mock.Mock(return_value=self.workspace),
                                  launch_config=self.real_launch_config, load_config=config.load_config,
                                  prepare_repository_guidance=mock.Mock()),
              mock.patch.object(runtime.mcode_bridge, "cleanup_profiles", return_value=[]),
              mock.patch.object(project_config, "load", return_value={}),
              mock.patch.object(agy, "executable", return_value="/usr/sbin/agy"),
              mock.patch.object(runtime.subprocess, "call", return_value=0) as provider):
            config.save_config(settings)
            migrations.write(applied, {"package": runtime.runtime_bundle.identity(upgrades.PACKAGE_ROOT)},
                             migrations.APPLIED_PACKAGE)
            package = applied.read_bytes()
            with (mock.patch.object(agy_settings, "write_shared_text", side_effect=interrupted),
                  self.assertRaises(KeyboardInterrupt)):
                agy_settings.reconcile_settings(self.target, workflow_permissions=True)
            published = profile.read_bytes()
            edited = json.loads(published)
            edited["theme"] = "dark"
            profile.write_text(json.dumps(edited))
            ownership = marker.read_bytes()
            snapshot = runtime.session_runtime(settings, container=False)
            settings.agents.agy.workflow_permissions = False
            config.save_config(settings)
            with self.assertRaisesRegex(AgentBoxError, "Interrupted Antigravity update"):
                upgrades.reconcile(force=True)
            before = profile.read_bytes()
            self.assertEqual(upgrades.reconcile(), [])
            for args in ([], ["-p", "prompt"], ["acp"], ["--settings", '{"theme":"dark"}']):
                with (self.subTest(args=args), mock.patch.dict(
                        os.environ, {"AGENT_BOX_RUNTIME_CONFIG": str(snapshot)} if args[:1] == ["acp"] else {}),
                      mock.patch.object(cli.sys, "argv", ["agent-box", "--host", "--no-tmux", "agy", *args]),
                      contextlib.redirect_stderr(io.StringIO()) as error):
                    if args[:1] == ["acp"]:
                        self.assertTrue(runtime.launch_config().agents.agy.workflow_permissions)
                    with self.assertRaises(SystemExit) as result:
                        cli.main()
                self.assertEqual(result.exception.code, 1)
                self.assertIn("Cannot verify Antigravity workflow permissions", error.getvalue())
            provider.assert_not_called()
            self.assertEqual(runtime.host_main("agy", ["conversations", "list"], LaunchOptions(tmux=False)), 0)
            self.assertEqual(profile.read_bytes(), before)
            self.assertEqual(marker.read_bytes(), ownership)
            self.assertEqual(applied.read_bytes(), package)

            # An ownership conflict can coexist with no active managed rules.
            profile.write_text(json.dumps({"permissions": user, "theme": "dark"}))
            self.assertEqual(runtime.host_main("agy", ["-p", "prompt"], LaunchOptions(tmux=False)), 0)
            self.assertEqual(marker.read_bytes(), ownership)

            profile.write_bytes(published)
            upgrades.reconcile(force=True)
            self.assertFalse(marker.exists())
            self.assertEqual(json.loads(profile.read_text()), {"permissions": user})
            self.assertEqual(runtime.host_main("agy", [], LaunchOptions(tmux=False)), 0)

    def test_inherited_provider_credentials_and_integrations_are_not_granted(self):
        """An opted-in Antigravity launch receives only its session event route."""
        self.config.agents.host_env.api_keys = True
        self.config.host.notifications.telegram_token = "123:fixture"
        self.config.host.notifications.telegram_chat_id = "123"
        self.config.box.env.set[mcode.BROKER] = "configured-broker"
        values = {"HTTPS_PROXY": "http://proxy:8080", "ANTHROPIC_API_KEY": "fixture",
                  "GEMINI_API_KEY": "fixture-gemini", "ANTHROPIC_BASE_URL": "https://internal.example",
                  mcode.BROKER: "parent-broker",
                  **dict.fromkeys(runtime.notify_module.BOT_KEYS, "inherited")}
        route = fixture_route(container=True)
        with (mock.patch.dict(os.environ, values, clear=True),
              mock.patch.object(runtime, "browser_session") as browser,
              mock.patch.object(runtime.personal_browser, "prepare") as personal):
            for agent in ("claude", "codex", "shell", "doctor"):
                self.assertNotIn("--env=GEMINI_API_KEY", runtime.provider_env(self.config, agent))
            for enabled, suppressed, args in (
                (False, False, ["-p", "hello"]),
                (True, True, ["-p", "hello"]),
                (True, False, ["-p", "hello"]),
                (True, False, ["--input-format=stream-json", "--output-format=stream-json"]),
            ):
                with self.subTest(enabled=enabled, suppressed=suppressed, args=args):
                    self.config.host.notifications.enabled = enabled
                    options, argv = launch_options.parse(
                        [*(["--no-notify"] if suppressed else []), "agy", *args])
                    options.tmux = False
                    # The fixture replaces launch_config; apply the parsed override here.
                    launch_options.apply(self.config, options.overrides)
                    call = planned_notification_launch(self.plan_launch(argv, options))
                    _, _, command, flags, env = call.args
                    self.assertIn("HTTPS_PROXY", flags)
                    self.assertEqual(env["HTTPS_PROXY"], values["HTTPS_PROXY"])
                    self.assertFalse(any(flag.startswith("ANTHROPIC_") for flag in flags))
                    self.assertNotIn("GEMINI_API_KEY", flags)
                    self.assertNotIn(mcode.BROKER, env)
                    self.assertNotIn(mcode.BROKER, flags)
                    actual = {key: env[key] for key in route if key in env}
                    self.assertEqual(actual, route if enabled and not suppressed else {})
                    self.assertTrue(set(runtime.notify_module.BOT_KEYS).isdisjoint(env))
                    self.assertNotIn("123:fixture", str((command, flags, env)))
        browser.assert_not_called()
        personal.assert_not_called()


    def test_browser_grants_use_normal_host_and_box_launch_paths(self):
        """Turning one browser off leaves the other launch grant scoped to its own MCP name."""
        self.config.box.browser.enabled = True
        self.config.host.personal_browser.enabled = True
        personal = runtime.personal_browser.SERVER
        isolated = runtime.BROWSER_MCP_SERVER_NAME
        with (mock.patch.object(runtime, "browser_session", return_value=self.root / "isolated"),
              mock.patch.object(runtime.personal_browser, "prepare", return_value=(("desktop",), "fixture")),
              mock.patch.object(runtime.browser, "prepare", return_value=["/fixture/browser"]),
              mock.patch.object(runtime, "record_workspace_path"),
              mock.patch.object(runtime.host_k3s, "reserve", return_value=None),
              mock.patch.object(runtime.shutil, "which", return_value="/fixture/agy"),
              mock.patch.object(runtime.sys.stdin, "isatty", return_value=True),
              mock.patch.object(runtime.sys.stdout, "isatty", return_value=True),
              mock.patch.object(runtime.sys.stderr, "isatty", return_value=True),
              mock.patch.object(runtime.subprocess, "call", return_value=0) as call):
            print_args = ["-p", "hello"]
            stream_args = ["--input-format", "stream-json", "--output-format", "stream-json"]
            for flags, args, expected in (
                ([], print_args, {isolated, personal}),
                (["--no-browser"], print_args, {personal}),
                (["--no-personal-browser"], print_args, {isolated}),
                ([], stream_args, {isolated, personal}),
            ):
                with self.subTest(flags=flags, args=args):
                    self.config.box.browser.off = False
                    self.config.host.personal_browser.enabled = True
                    options, argv = launch_options.parse([*flags, "agy", *args])
                    # This fixture replaces launch_config with the supplied configuration.
                    launch_options.apply(self.config, options.overrides)
                    launch = self.plan_launch(argv, options)
                    self.assertFalse(launch.kwargs["tty"])
                    self.assertNotIn("pane_env", launch.kwargs)
                    boxed = launch.args[2]
                    self.assertEqual(runtime.host_main("agy", argv[1:], options), 0)
                    hosted = call.call_args.args[0]
                    for command, executable in ((boxed, agy.BINARY), (hosted, "/fixture/agy")):
                        prefix, provider = runtime.agy_bridge.split_command(command)
                        self.assertEqual(provider, [executable, *args])
                        self.assertEqual(prefix[-2], "_agy-start")
                        self.assertEqual(set(json.loads(prefix[-1])["browsers"]), expected)

    def test_detached_session_keeps_credential_changes_in_its_own_handoff(self):
        """A fresh Antigravity pane cannot inherit the previous client's proxy or credentials."""
        key = "GEMINI_API_KEY"
        self.config.agents.proxy.enabled = True
        self.config.agents.proxy.url = "http://first.example:8080"
        self.config.box.env.set[key] = "fixture-first-key"
        args = ["agy", "-r", "fixture"]
        with (mock.patch.dict(os.environ, {}, clear=True),
              mock.patch.object(runtime.sys.stdin, "isatty", return_value=True),
              mock.patch.object(runtime.sys.stdout, "isatty", return_value=True),
              mock.patch.object(runtime, "announce_existing_sessions"),
              mock.patch.object(runtime.TmuxSession, "finish", return_value=3)):
            first = self.plan_launch(args, LaunchOptions())
            self.config.agents.proxy.url = "http://second.example:8080"
            self.config.box.env.set[key] = "fixture-second-key"
            second = self.plan_launch(args, LaunchOptions())
            self.config.agents.proxy.enabled = False
            del self.config.box.env.set[key]
            third = self.plan_launch(args, LaunchOptions())
        for call, url, credential in (
            (first, "http://first.example:8080", "fixture-first-key"),
            (second, "http://second.example:8080", "fixture-second-key"),
            (third, None, None),
        ):
            handoff, session, values = call.kwargs["pane_env"]
            self.assertTrue(session.name.startswith("agy-"))
            self.assertIn(session.name, handoff.name)
            self.assertEqual(values.get("HTTPS_PROXY"), url)
            self.assertEqual(values.get(key), credential)
            self.assertNotIn("HTTPS_PROXY", call.args[3])
            self.assertFalse(any(item.partition("=")[0] == key for item in call.args[3]))
            self.assertNotIn("--overlay", call.args[2])
            self.assertEqual(call.args[2][-3:], [agy.BINARY, "-r", "fixture"])

    def test_nested_host_uses_bundled_binary_and_opted_in_account(self):
        """Nested host mode cannot bypass image and state admission by finding another CLI on PATH."""
        self.config._agy_state_mounted = True
        args = ["conversations", "--json"]
        variables = {"ANTHROPIC_API_KEY": "fixture", mcode.BROKER: "parent-broker",
                     **dict.fromkeys(runtime.notify_module.BOT_KEYS, "fixture")}
        with (mock.patch.dict(os.environ, variables, clear=True),
              mock.patch.object(runtime, "inside_box", return_value=True),
              mock.patch.object(runtime, "KEEPER_PATH", runtime.PACKAGE_ROOT / "keeper.sh"),
              mock.patch.object(agy, "check_image") as probe,
              mock.patch.object(agy, "state_mounted", return_value=False) as mounted,
              mock.patch.object(runtime.subprocess, "call", return_value=-signal.SIGINT) as call):
            with self.assertRaisesRegex(AgentBoxError, "state.*agent-box stop"):
                runtime.host_main("agy", args)
            call.assert_not_called()
            self.assertEqual(runtime.host_main("agy", ["--version"]), 130)
            mounted.return_value = True
            self.assertEqual(runtime.host_main("agy", args), 130)
            self.assertEqual(call.call_args.args[0], [agy.BINARY, *args])
            self.assertEqual(call.call_args.kwargs["cwd"], str(self.workspace.cwd))
            for key in variables:
                self.assertNotIn(key, call.call_args.kwargs["env"])
            self.assertEqual(probe.call_count, 3)

    def test_nested_host_forwards_only_requested_provider_credentials(self):
        """A saved name or launch flag grants access to an inherited credential."""
        variables = {"ANTHROPIC_API_KEY": "fixture-key", "ANTHROPIC_AUTH_TOKEN": "fixture-token",
                     "GEMINI_API_KEY": "fixture-gemini"}
        project = {"box": {"persistent_cache": True}}
        with (mock.patch.dict(os.environ, variables, clear=True),
              mock.patch.object(project_config, "load", return_value=project),
              mock.patch.object(runtime, "launch_config", self.real_launch_config),
              mock.patch.object(runtime, "inside_box", return_value=True),
              mock.patch.object(runtime, "KEEPER_PATH", runtime.PACKAGE_ROOT / "keeper.sh"),
              mock.patch.object(agy, "check_image"),
              mock.patch.object(agy, "state_mounted", return_value=True),
              mock.patch.object(runtime.subprocess, "call", return_value=0) as call):
            self.config._agy_state_mounted = True
            runtime_state = runtime.workspace_runtime_state(self.workspace)
            snapshot = runtime.session_runtime(self.config, runtime_state=runtime_state)
            os.environ["AGENT_BOX_RUNTIME_CONFIG"] = str(snapshot)
            args = ["conversations", "--json"]

            self.assertEqual(runtime.host_main("agy", args), 0)
            self.assertTrue(variables.keys().isdisjoint(call.call_args.kwargs["env"]))

            options, _ = launch_options.parse(["--env", "ANTHROPIC_API_KEY", "--env", "GEMINI_API_KEY"])
            self.assertEqual(runtime.host_main("agy", args, options), 0)
            self.assertEqual(call.call_args.args[0], [agy.BINARY, *args])
            env = call.call_args.kwargs["env"]
            self.assertEqual(env["ANTHROPIC_API_KEY"], variables["ANTHROPIC_API_KEY"])
            self.assertEqual(env["GEMINI_API_KEY"], variables["GEMINI_API_KEY"])
            self.assertNotIn("ANTHROPIC_AUTH_TOKEN", env)

            self.config.box.env.forward = ["ANTHROPIC_API_KEY", "GEMINI_API_KEY"]
            self.config.box.env.set = {"SECRET_VAR": "secret-val"}
            snapshot = runtime.session_runtime(self.config, runtime_state=runtime_state)
            rendered = snapshot.read_text()
            payload = json.loads(rendered)
            self.assertNotIn("env", payload["box"])
            self.assertEqual(payload["env_forward"], ["ANTHROPIC_API_KEY", "GEMINI_API_KEY", "SECRET_VAR"])
            self.assertNotIn("secret-val", rendered)
            self.assertNotIn(variables["ANTHROPIC_API_KEY"], rendered)

            os.environ["AGENT_BOX_RUNTIME_CONFIG"] = str(snapshot)
            effective = config.effective_config()
            self.assertTrue(effective.box.persistent_cache)
            self.assertEqual(effective.box.env.forward, [])
            self.assertEqual(effective.box.env.set, {})
            self.assertEqual(runtime.host_main("agy", args), 0)
            env = call.call_args.kwargs["env"]
            self.assertEqual(env["ANTHROPIC_API_KEY"], variables["ANTHROPIC_API_KEY"])
            self.assertEqual(env["GEMINI_API_KEY"], variables["GEMINI_API_KEY"])
            self.assertNotIn("ANTHROPIC_AUTH_TOKEN", env)
            nested = json.loads(Path(env["AGENT_BOX_RUNTIME_CONFIG"]).read_text())
            self.assertEqual(nested["env_forward"], payload["env_forward"])
            with mock.patch.dict(os.environ, {"AGENT_BOX_ENV_GEMINI_API_KEY": "override"}):
                self.assertEqual(runtime.host_main("agy", args), 0)
                self.assertEqual(call.call_args.kwargs["env"]["GEMINI_API_KEY"], "override")

    def test_nested_host_login_receives_display_only_with_the_link_broker_enabled(self):
        """Pass the broker display to the bundled CLI while preserving headless and read-only calls."""
        from agent_box.links import SOCKET_ENV

        self.config._agy_state_mounted = True
        endpoint = str(self.root / "links.sock")
        with (socket.socket(socket.AF_UNIX) as listener,
              mock.patch.dict(os.environ, {SOCKET_ENV: endpoint, "ANTHROPIC_API_KEY": "inherited"}, clear=True),
              mock.patch.object(runtime, "inside_box", return_value=True),
              mock.patch.object(runtime, "KEEPER_PATH", runtime.PACKAGE_ROOT / "keeper.sh"),
              mock.patch.object(agy, "check_image"),
              mock.patch.object(agy, "state_mounted", return_value=True),
              mock.patch.object(runtime.subprocess, "call", return_value=0) as call):
            listener.bind(endpoint)
            for enabled, args, display in (
                (False, ["login"], None), (True, ["login"], ":0"),
                (True, ["login", "--no-browser"], None), (True, ["login", "--status"], None),
                (True, ["login", "--help"], None), (True, ["models"], None),
            ):
                with self.subTest(enabled=enabled, args=args):
                    self.config.box.links.enabled = enabled
                    self.assertEqual(runtime.host_main("agy", args), 0)
                    self.assertEqual(call.call_args.args[0], [agy.BINARY, *args])
                    environment = call.call_args.kwargs["env"]
                    self.assertEqual(environment.get("DISPLAY"), display)
                    self.assertNotIn("ANTHROPIC_API_KEY", environment)

    def test_nested_host_requires_state_admission_from_the_session_snapshot(self):
        """A native account bind cannot authorize logout, even with a writable mount."""
        runtime_state = runtime.workspace_runtime_state(self.workspace)
        with (mock.patch.dict(os.environ, {}, clear=True),
              mock.patch.object(config, "load_config", return_value=Config()),
              mock.patch.object(project_config, "load", return_value={}),
              mock.patch.object(runtime, "launch_config", self.real_launch_config),
              mock.patch.object(runtime, "inside_box", return_value=True),
              mock.patch.object(runtime, "KEEPER_PATH", runtime.PACKAGE_ROOT / "keeper.sh"),
              mock.patch.object(agy, "check_image"),
              mock.patch.object(agy, "state_mounted", return_value=True),
              mock.patch.object(runtime.subprocess, "call", return_value=0) as call):
            for admitted in (None, False, True):
                with self.subTest(admitted=admitted):
                    if admitted is not None:
                        session_config = Config()
                        session_config._agy_state_mounted = admitted
                        snapshot = runtime.session_runtime(session_config, runtime_state=runtime_state)
                        self.assertIs(json.loads(snapshot.read_text())["agy_state"], admitted)
                        os.environ["AGENT_BOX_RUNTIME_CONFIG"] = str(snapshot)
                    self.assertIs(getattr(config.effective_config(), "_agy_state_mounted", None), admitted)
                    self.assertEqual(runtime.host_main("agy", ["--version"]), 0)
                    self.assertEqual(call.call_args.args[0], [agy.BINARY, "--version"])
                    nested_snapshot = Path(call.call_args.kwargs["env"]["AGENT_BOX_RUNTIME_CONFIG"])
                    self.assertIs(json.loads(nested_snapshot.read_text()).get("agy_state"), admitted)
                    call.reset_mock()
                    if admitted is True:
                        self.assertEqual(runtime.host_main("agy", ["logout"]), 0)
                        self.assertEqual(call.call_args.args[0], [agy.BINARY, "logout"])
                    else:
                        with self.assertRaises(AgentBoxError) as error:
                            runtime.host_main("agy", ["logout"])
                        self.assertEqual(str(error.exception), agy.STATE_UNAVAILABLE)
                        call.assert_not_called()

    def test_host_uses_passwd_home_even_with_a_user_overlay(self):
        """Profile rendering and the native provider must always see the same account."""
        self.config.agents.default = "agy"
        inherited = {"HOME": str(self.root / "inherited"), "GEMINI_API_KEY": "fixture-gemini"}
        with (mock.patch.object(runtime, "launch_config", side_effect=self.real_launch_config),
              mock.patch.object(runtime, "load_config", return_value=self.config),
              mock.patch.object(project_config, "load", return_value={}),
              mock.patch.dict(os.environ, inherited, clear=True),
              mock.patch.object(runtime.shutil, "which", return_value="/usr/sbin/agy"),
              mock.patch.object(runtime.subprocess, "call", return_value=17) as call):
            options = LaunchOptions(env=[("HOME", str(self.root / "explicit"))])
            self.assertEqual(runtime.host_main(None, ["update"], options), 17)
        self.assertEqual(call.call_args.args[0], ["/usr/sbin/agy", "update"])
        self.assertEqual(call.call_args.kwargs["env"]["HOME"], str(paths.HOST_HOME))
        self.assertEqual(call.call_args.kwargs["env"]["GEMINI_API_KEY"], inherited["GEMINI_API_KEY"])

    def test_host_workflow_permissions_pin_the_same_state_used_by_native_rules(self):
        """A session environment override cannot send workflow tools outside the allowed directory."""
        workflow_var = "AGENT_BOX_WORKFLOW_STATE"
        saved = {workflow_var: str(self.root / "saved"), "XDG_DATA_HOME": str(self.root / "xdg")}
        explicit = {workflow_var: str(self.root / "explicit"), "AGENT_BOX_STATE_DIR": str(self.root / "other")}
        self.config.box.env.set = saved
        with (mock.patch.object(runtime, "launch_config", side_effect=self.real_launch_config),
              mock.patch.object(runtime, "load_config", return_value=self.config),
              mock.patch.object(config, "load_config", return_value=self.config),
              mock.patch.object(project_config, "load", return_value={}),
              mock.patch.dict(os.environ, {workflow_var: str(runtime.WORKFLOW_STATE)}, clear=True),
              mock.patch.object(paths, "WORKFLOW_STATE", runtime.WORKFLOW_STATE),
              mock.patch.object(runtime.shutil, "which", return_value="/usr/sbin/agy"),
              mock.patch.object(runtime.host_k3s, "reserve", return_value=None) as reserve,
              mock.patch.object(runtime.subprocess, "call", return_value=0) as call):
            agy_settings.reconcile_settings(self.target, workflow_permissions=True)
            permissions = paths.agy_settings_path(self.target).read_bytes()
            allowed = json.loads(permissions)["permissions"]["allow"]
            for workload, enabled, args, overrides in (
                (True, True, [], {}),
                (True, True, ["--print", "prompt"], explicit),
                (True, True, ["--input-format=stream-json", "--output-format=stream-json"], explicit),
                (True, True, ["acp"], {"AGENT_BOX_STATE_DIR": explicit["AGENT_BOX_STATE_DIR"]}),
                (False, True, ["login", "--status"], explicit),
                (False, True, ["conversations", "list"], explicit),
                (True, False, [], explicit),
            ):
                with self.subTest(enabled=enabled, args=args, overrides=overrides):
                    self.config.agents.agy.workflow_permissions = enabled
                    if not enabled:
                        agy_settings.reconcile_settings(self.target, workflow_permissions=False)
                        permissions = paths.agy_settings_path(self.target).read_bytes()
                    reserve.reset_mock()
                    runtime.host_main("agy", args, LaunchOptions(tmux=False, env=list(overrides.items())))
                    self.assertEqual(reserve.call_count, int(workload))
                    env = call.call_args.kwargs["env"]
                    state = paths.state_roots(env)[2]
                    if enabled and workload:
                        self.assertIn(f"read_file({state})", allowed)
                        self.assertIn(f"write_file({state})", allowed)
                    else:
                        self.assertEqual(str(state), explicit[workflow_var])
                    self.assertEqual(env["XDG_DATA_HOME"], saved["XDG_DATA_HOME"])
                    self.assertEqual(paths.agy_settings_path(self.target).read_bytes(), permissions)

            self.config.agents.agy.workflow_permissions = True
            agy_settings.reconcile_settings(self.target, workflow_permissions=True)
            permissions = paths.agy_settings_path(self.target).read_bytes()
            call.reset_mock()
            with (mock.patch.object(paths, "WORKFLOW_STATE", self.root / "new-workflow"),
                  self.assertRaisesRegex(AgentBoxError, "exceed the saved host policy")):
                runtime.host_main("agy", ["--print", "prompt"], LaunchOptions(tmux=False))
            call.assert_not_called()
            self.assertEqual(paths.agy_settings_path(self.target).read_bytes(), permissions)

    def test_box_route_uses_passwd_home_before_provider_preflight(self):
        """The observer must receive the same home as the image's Antigravity shim."""
        config = Config()
        config.box.env.set["HOME"] = str(self.root / "explicit")
        with mock.patch.dict(os.environ, {"HOME": str(self.root / "inherited")}, clear=True):
            invocation, _ = runtime.invocation_env(config, "agy")
        self.assertEqual([arg for arg in invocation if arg.startswith("HOME")], [f"HOME={paths.HOST_HOME}"])

    def test_direct_workspace_launch_passes_explicit_api_keys_by_name(self):
        """Podman must receive the winning credential without exposing it in argv."""
        key = "GEMINI_API_KEY"
        prefix = "AGENT_BOX_ENV_GEMINI_API_KEY"
        self.config.box.env.forward = ["PROJECT_TOKEN"]
        self.config.box.env.set = {"TZ": "UTC", "ANTHROPIC_API_KEY": "fixture-anthropic-key",
                                   "ANTHROPIC_AUTH_TOKEN": "fixture-anthropic-token"}
        runtime.load_config.return_value = self.config
        self.launch.side_effect = self.real_launch
        existing = runtime.WorkspaceContainerSpec(
            name="fixture-box", workspace_id=runtime.workspace_identity(self.workspace),
            base_config_hash="", extra_mounts_hash="", mounts_explicit=False, create_argv=[],
            creation_config=self.join_policy(), runtime_state=runtime.workspace_runtime_state(self.workspace),
            image="sha256:fixture", admitted_id="fixture-id", binds={self.target: (self.state, False)},
        )
        process = mock.Mock()
        process.poll.return_value = process.wait.return_value = 0
        with (mock.patch.object(runtime, "launch_config", self.real_launch_config),
              mock.patch.object(project_config, "load", return_value={}),
              mock.patch.object(personal_config, "current", return_value=({}, [])),
              mock.patch.object(runtime, "existing_workspace_spec", return_value=existing),
              mock.patch.object(runtime, "protect_mounts"),
              mock.patch.object(runtime, "ensure_workspace_container"),
              mock.patch.object(runtime, "inspect_workspace_container", return_value={"Id": existing.admitted_id}),
              mock.patch.object(runtime, "prepare_agy_box_profile", return_value=[]),
              mock.patch.object(runtime, "cleanup_workspace_container_if_idle"),
              mock.patch.object(runtime, "release_k3s"),
              mock.patch.object(runtime, "release_nested_podman"),
              mock.patch.object(agy, "check_image", return_value={}),
              mock.patch.object(runtime.subprocess, "run", side_effect=AssertionError("unexpected subprocess")),
              mock.patch.object(runtime.subprocess, "Popen", return_value=process) as spawn):
            for args in (["agy", "--print", "hello"], ["shell", "-c", "true"]):
                for saved, overrides, flags, expected in (
                    ("fixture-saved", {}, [], "fixture-saved"),
                    ("fixture-saved", {prefix: "fixture-prefix"}, [], "fixture-prefix"),
                    ("fixture-saved", {prefix: "fixture-prefix"}, [f"{key}=fixture=flag"], "fixture=flag"),
                    ("fixture-saved", {prefix: "fixture-prefix"}, [f"{key}="], ""),
                    ("fixture-saved", {prefix: ""}, [], ""),
                    ("", {}, [], ""),
                    ("fixture-saved", {}, [key], "fixture-inherited"),
                    (None, {}, [], None),
                ):
                    with (self.subTest(agent=args[0], saved=saved, overrides=overrides, flags=flags),
                          mock.patch.dict(os.environ, {key: "fixture-inherited", "PROJECT_TOKEN": "fixture-project",
                                                       **overrides})):
                        self.config.box.env.set.pop(key, None)
                        if saved is not None:
                            self.config.box.env.set[key] = saved
                        options = LaunchOptions(tmux=False, env=[config.parse_env_spec(flag) for flag in flags])
                        spawn.reset_mock()
                        self.plan_launch(args, options, status=0)
                        spawn.assert_called_once()
                        argv = spawn.call_args.args[0]
                        client_env = spawn.call_args.kwargs["env"]
                        self.assertEqual(argv[:2], ["podman", "exec"])
                        key_flag = f"--env={key}"
                        self.assertEqual([arg for arg in argv if arg == key_flag or arg.startswith(f"{key_flag}=")],
                                         [] if expected is None else [key_flag])
                        self.assertEqual(client_env[key], "fixture-inherited" if expected is None else expected)
                        self.assertEqual(os.environ[key], "fixture-inherited")
                        self.assertIn("--env=TZ=UTC", argv)
                        self.assertIn("--env=PROJECT_TOKEN", argv)
                        self.assertEqual(client_env["PROJECT_TOKEN"], "fixture-project")
                        for name in ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN"):
                            self.assertIn(f"--env={name}", argv)
                            self.assertEqual(client_env[name], self.config.box.env.set[name])
                        private_values = {client_env[name] for name in
                                          (key, "ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "PROJECT_TOKEN")}
                        for value in private_values - {""}:
                            self.assertNotIn(value, " ".join(argv))

    def test_state_and_binary_mount_boundaries(self):
        """Protect private state and the image binary while allowing ordinary binds without managed state."""
        safe = {self.target: (self.state, False)}
        kwargs = {"protected_sources": [paths.HOST_PRIVATE_STATE_ROOT], "reserved_destinations": []}
        check_mount_boundaries(safe, **kwargs)
        check_mount_boundaries({self.target: (self.target, False)}, **kwargs)
        for source, read_only in ((self.state, True), (None, False), (self.root / "other", False)):
            with self.subTest(source=source, read_only=read_only):
                with self.assertRaisesRegex(MountError, "invalid managed Antigravity CLI state mount"):
                    check_mount_boundaries({self.target: (source, read_only)}, **kwargs)
        for target in (self.target / "child", self.target.parent):
            with self.subTest(target=target):
                with self.assertRaisesRegex(MountError, "overlaps managed Antigravity CLI state"):
                    check_mount_boundaries({**safe, target: (self.root, False)}, **kwargs)
        with self.assertRaisesRegex(MountError, "overlaps private host state"):
            check_mount_boundaries({self.root / "alias": (self.state, False)}, **kwargs)
        tmp = Path("/tmp")
        with mock.patch.object(paths, "CONTAINER_AGY_ROOT", tmp / "home" / ".gemini"):
            check_mount_boundaries({tmp: (tmp, False)}, protected_sources=[Path("/state/private-host-state")],
                                   reserved_destinations=[])
        for target in (agy.BINARY, "/usr/local/bin", agy.INSTALL_ROOT, agy.INSTALL_ROOT / "agy"):
            with self.subTest(target=target), self.assertRaisesRegex(AgentBoxError, "bundled Antigravity"):
                agy.check_image_mounts([target])

    def test_mountinfo_and_doctor_use_the_workspace_mount_namespace(self):
        """An escaped destination is recognized and overlays block diagnostic execution."""
        target = self.root / "test home" / ".gemini"
        mountinfo = self.root / "mountinfo"
        escaped = str(target).replace(" ", r"\040")
        mountinfo.write_text(f"2 1 1:2 / / rw - ext4 /dev/fixture rw\n3 2 1:2 / {escaped} rw - ext4 /dev/fixture rw\n")
        with mock.patch.object(paths, "CONTAINER_AGY_ROOT", target):
            self.assertTrue(agy.state_mounted(mountinfo))
        mountinfo.write_text("2 1 1:2 / /usr/local/bin rw - ext4 /dev/fixture rw\n")
        report = subprocess.check_output(["bash", "-c", self.doctor_agy_script(mountinfo)], text=True)
        self.assertIn("agy:", report)
        self.assertIn("overlaps the bundled Antigravity CLI runtime", report)

    @staticmethod
    def doctor_agy_script(mountinfo):
        lines = runtime.DOCTOR_SCRIPT.splitlines()
        start = next(i for i, line in enumerate(lines) if '"mcode:"' in line) + 1
        end = next(i for i, line in enumerate(lines) if '"agy:"' in line) + 1
        fixture = f"agy.Path({str(mountinfo)!r})"
        return ("\n".join(lines[start:end])
                .replace(shlex.quote(str(runtime.CONTAINER_LAUNCHER_ROOT)),
                         shlex.quote(str(runtime.PACKAGE_ROOT.parent)))
                .replace("agy.check_local_image_mounts()", f"agy.check_local_image_mounts({fixture})")
                .replace("agy.state_mounted()", f"agy.state_mounted({fixture})"))

    def test_doctor_requires_admission_and_a_writable_state_mount(self):
        """A writable bind of the host account must not appear as persistent workspace state."""
        mountinfo = self.root / "mountinfo"
        script = self.doctor_agy_script(mountinfo).replace(
            "version, _ = agy.probe_image()",
            f"agy.paths.CONTAINER_AGY_ROOT = agy.Path({str(self.target)!r})\n    version = '1.5.30'",
        )
        for admitted, mode, label in (
            ("0", "rw", "no workspace state"),
            ("1", "ro", "no workspace state"),
            ("1", "rw", "persistent workspace state"),
        ):
            with self.subTest(admitted=admitted, mode=mode):
                mountinfo.write_text(f"2 1 1:2 / {self.target} {mode} - ext4 /dev/fixture rw\n")
                report = subprocess.check_output(
                    ["bash", "-c", script], text=True, env=dict(os.environ, AGENT_BOX_AGY_STATE=admitted),
                )
                self.assertEqual(report.split(), f"agy: 1.5.30 ({label})".split())

    def test_version_probe_rejects_missing_and_old_wrappers(self):
        """A stale image cannot silently fall back to the host installer."""
        executable = self.root / "agy"
        with mock.patch.object(agy, "BINARY", str(executable)):
            with self.assertRaisesRegex(AgentBoxError, "missing.*agent-box update"):
                agy.check_image()
            executable.write_text('#!/bin/sh\nprintf "1.5.29\\n"\n')
            executable.chmod(0o755)
            with self.assertRaisesRegex(AgentBoxError, r"1\.5\.29 is older than 1\.5\.30.*agent-box stop"):
                agy.check_image()
            executable.write_text('#!/bin/sh\nprintf "1.5.30\\n"\n')
            self.assertEqual(agy.check_image()["PATH"], os.defpath)

    def test_keeper_only_retires_agent_box_handoffs(self):
        """Aborted Antigravity launch records should be retired without deleting unrelated files."""
        directory = self.root / "launch-env"
        directory.mkdir()
        stale = directory / "agy-0123456789ab.123.1.env.json"
        owned_elsewhere = directory / "agy-user.env.json"
        for path in (stale, owned_elsewhere):
            path.touch()
        lines = (runtime.PACKAGE_ROOT / "keeper.sh").read_text().splitlines()
        start = next(i for i, line in enumerate(lines) if "/var/lib/agent-box/launch-env/*.env.json" in line)
        script = ("\n".join(lines[start:start + 4])
                  .replace("/var/lib/agent-box/launch-env", shlex.quote(str(directory))))
        subprocess.run(["bash", "-c", script + "\n:"], check=True)
        self.assertFalse(stale.exists())
        self.assertTrue(owned_elsewhere.exists())
