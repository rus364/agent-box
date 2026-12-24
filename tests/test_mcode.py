"""MiniMax launches must preserve the selected account and the CLI's stream contract."""
import json
import os
import shlex
import subprocess
import sys
import tempfile
from contextlib import nullcontext
from dataclasses import replace
from pathlib import Path
from unittest import mock

from agent_box import agy, launch_options, mcode, mcode_launch, paths, runtime
from agent_box.config import Config
from agent_box.errors import AgentBoxError
from agent_box.provider_runner import ProviderFailure
from agent_box.workspace import Workspace
from test_notify_service import fixture_route, planned_notification_launch
from test_runtime import IsolatedRuntimeTest


def _image_versions(directory):
    """Exercise admission and doctor against the same executable, including a failed probe with valid stdout."""
    cli = directory / "mcode"
    for version, code, problem in (
        (None, 0, "missing"),
        ("0.8.5", 0, "0.8.5 is too old"),
        ("0.7.99", 0, "0.7.99 is too old"),
        ("0.8.10-rc.1", 0, "malformed"),
        ("0.8.9", 7, "probe failed (exit 7, reported 0.8.9)"),
        ("0.8.8", 0, None),
        ("0.8.9", 0, None),
        ("0.8.10", 0, None),
        ("0.9.0", 0, None),
        ("1.0.0", 0, None),
    ):
        if version:
            cli.write_text('#!/bin/sh\n[ -z "$NODE_OPTIONS" ] || exit 1\n'
                           f'echo {version}\nexit {code}\n')
            cli.chmod(0o755)
        yield version, problem


def _mountinfo(*destinations):
    return "".join(f"{index} 1 1:2 / {path} rw - ext4 /dev/fixture rw\n"
                   for index, path in enumerate(("/", *destinations), 2)).encode()


class MiniMaxLaunchTests(IsolatedRuntimeTest):
    def setUp(self):
        super().setUp()
        self.workspace = Workspace(Path.cwd(), Path.cwd())
        self.config = Config.from_dict({"agents": {"default": "mcode"}})
        self.assertEqual(self.config.agents.default, "mcode")
        self.real_launch_config = runtime.launch_config
        for name, value in (("resolve_workspace", self.workspace), ("launch_config", self.config),
                            ("ensure_workspace_image", "sha256:test-image"), ("linked_common_directory", None)):
            self.enterContext(mock.patch.object(runtime, name, return_value=value))
        self.enterContext(mock.patch.object(runtime.host_podman, "require"))
        self.enterContext(mock.patch.object(runtime.k3s, "check_start"))
        self.enterContext(mock.patch.object(runtime.host_k3s, "kept_api_port", return_value=None))
        self.enterContext(mock.patch.object(runtime.k3s, "check_host"))
        self.enterContext(mock.patch.object(runtime, "KEEPER_PATH", runtime.PACKAGE_ROOT / "keeper.sh"))
        self.real_launch = runtime.launch_in_workspace_container
        self.launch = self.enterContext(mock.patch.object(runtime, "launch_in_workspace_container", return_value=3))

    def guarded_argv(self, command):
        """Check the provider arguments after admission without depending on launcher installation paths."""
        start = command.index("_mcode-start")
        self.assertIsInstance(json.loads(command[start + 1]), dict)
        return command[start + 2:]

    def test_box_batch_keeps_argv_status_and_private_profile(self):
        """A TTY must not redirect a machine-readable result through tmux or use ambient host data."""
        args = ["--profile", "work", "exec", "--permission", "full", "--output-format", "json", "--", "--profile=prompt"]
        self.config.box.env.forward = ["MCODE_PROVIDER_API_KEY"]
        self.config.box.env.set["ANTIGRAVITY_CONVERSATION_ID"] = "parent"
        with (mock.patch.dict(os.environ, MINIMAX_DATA_DIR="/private", MCODE_PROVIDER_API_KEY="private-key"),
              mock.patch("sys.stdin.isatty", return_value=True), mock.patch("sys.stdout.isatty", return_value=True),
              self.assertRaises(SystemExit) as status):
            runtime.runtime_main(args, runtime.PACKAGE_ROOT)
        self.assertEqual(status.exception.code, 3)
        _, _, command, flags, env = self.launch.call_args.args
        self.assertIs(self.launch.call_args.kwargs["image_probe"], mcode.check_image)
        self.assertEqual(self.guarded_argv(command), [mcode.BINARY, *args])
        self.assertIn("MCODE_PROVIDER_API_KEY", flags)
        self.assertNotIn("private-key", str(flags))
        self.assertIsNone(self.launch.call_args.kwargs.get("pane_env"))
        self.assertEqual(env["MINIMAX_DATA_DIR"], str(runtime.CONTAINER_MCODE_ROOT / "work"))

    def test_unrequested_minimax_directory_cannot_block_unrelated_boxes(self):
        """Only a launch requesting the private account mount needs a usable directory."""
        directory = paths.mcode_state_root(runtime.STATE_ROOT, runtime.workspace_identity(self.workspace))
        directory.parent.mkdir(parents=True, exist_ok=True)
        directory.symlink_to(self.workspace.cwd, target_is_directory=True)
        for args in (["claude", "--help"], ["codex", "--version"], ["shell"], ["doctor"],
                     ["mcode", "--version"], ["mcode", "provider", "list"]):
            settings = {mcode.DATA_ENV: "/custom"} if "provider" in args else {}
            with self.subTest(args=args), mock.patch.dict(self.config.box.env.set, settings):
                with self.assertRaises(SystemExit) as status:
                    runtime.runtime_main(args, runtime.PACKAGE_ROOT)
                self.assertEqual(status.exception.code, 3)
        with self.assertRaisesRegex(AgentBoxError, "cannot verify workspace mcode"):
            runtime.runtime_main(["mcode", "login"], runtime.PACKAGE_ROOT)

    def test_detached_server_cannot_outlive_the_guard_in_either_mode(self):
        """A flag value or positional separator must not hide a daemon action."""
        for args in (["app-server", "daemon", "start"], ["app-server", "daemon", "--", "bootstrap"],
                     ["--", "app-server", "daemon", "restart"],
                     ["app-server", "--workspace", "daemon", "daemon", "--data-dir=work", "update-loop"]):
            with self.subTest(args=args):
                with self.assertRaisesRegex(AgentBoxError, "--foreground"):
                    runtime.runtime_main(["mcode", *args], runtime.PACKAGE_ROOT)
                with self.assertRaisesRegex(AgentBoxError, "--foreground"):
                    runtime.host_main("mcode", args)
        self.launch.assert_not_called()
        for action in ("status", "stop", "version", "--help"):
            mcode.check_lifetime(["app-server", "daemon", "--workspace", "start", action])
        mcode.check_lifetime(["app-server", "--foreground", "--stdio"])
        mcode.check_lifetime(["exec", "--", "app-server", "daemon", "start"])

    def test_literal_help_prompt_keeps_an_enabled_personal_browser_in_the_box(self):
        """Help after the separator is user content and must not change the tool set."""
        self.config.host.personal_browser.enabled = True
        with mock.patch.object(runtime.personal_browser, "prepare", side_effect=AgentBoxError("fixture")) as prepare:
            for args in (["--help"], ["--", "--help"]):
                with self.assertRaises(SystemExit):
                    runtime.runtime_main(["mcode", *args], runtime.PACKAGE_ROOT, runtime.LaunchOptions(tmux=False))
                self.assertEqual(prepare.call_count, int(args[0] == "--"))

    def test_host_in_a_plain_podman_container_uses_the_installed_minimax(self):
        """A generic container marker alone says nothing about the workspace image."""
        with (mock.patch.object(runtime, "inside_box", return_value=True),
              mock.patch.object(runtime, "KEEPER_PATH", Path("/missing/agent-box/keeper.sh")),
              mock.patch.object(runtime.shutil, "which", side_effect=lambda agent: "/native/" + agent),
              mock.patch.object(runtime.host_k3s, "reserve") as reserve,
              mock.patch.object(mcode, "check_image") as probe,
              mock.patch.object(runtime.subprocess, "call", return_value=0) as call):
            for agent in ("mcode", "claude", "codex"):
                for overrides in ({}, {"k3s": False}):
                    with self.subTest(agent=agent, overrides=overrides):
                        options = runtime.LaunchOptions(overrides=overrides)
                        self.assertEqual(runtime.host_main(agent, ["--version"], options), 0)
                        self.assertEqual(call.call_args.args[0], ["/native/" + agent, "--version"])
                with self.assertRaisesRegex(AgentBoxError, "k3s"):
                    runtime.host_main(agent, ["--version"], runtime.LaunchOptions(overrides={"k3s": True}))
        reserve.assert_not_called()
        probe.assert_not_called()

    def test_herdr_accepts_a_new_publication_only_with_the_same_profile_mount(self):
        """A fresh keeper changes its publication ID even when all access choices match."""
        from agent_box import herdr

        def create(shared):
            config = Config()
            config._mcode_state = shared
            return runtime.workspace_container_spec(self.workspace, [], runtime.PACKAGE_ROOT, config)

        original = create(True)
        replacement = create(True)
        self.assertNotEqual(original.policy_id, replacement.policy_id)
        original.creation_config._box_policy = runtime.workspace_box_policy(original)
        original = replace(original, admitted_id="first")
        token = herdr._replacing.set({
            "agent": "codex", "host": False, "root": str(self.workspace.host_root),
            "container": original.admitted_id, "shared_policy": herdr.shared_policy(original),
            "box_shape": [original.base_config_hash, original.extra_mounts_hash],
            "recovery_config_hash": original.recovery_config_hash,
        })
        try:
            herdr.validate_shape(replacement)
            with self.assertRaisesRegex(AgentBoxError, "box settings differ"):
                herdr.validate_shape(create(False))
        finally:
            herdr._replacing.reset(token)

    def test_profiles_are_admitted_per_box_and_never_under_the_shared_runtime(self):
        """A later shell cannot inherit a login merely by reusing the same project."""
        root = runtime.workspace_runtime_state(self.workspace).root
        profiles = runtime.mcode_state_root(runtime.STATE_ROOT, root.name)
        self.assertIn(profiles, runtime.workspace_state_dirs(root.name))
        self.assertFalse(profiles.is_relative_to(root))

        def create(*argv, api_provider=""):
            options, args = launch_options.parse(list(argv))
            with self.assertRaises(SystemExit):
                runtime.runtime_main(args, runtime.PACKAGE_ROOT, options, api_provider=api_provider)
            return self.launch.call_args.args[0]

        for args in (("mcode", "login"), (), ("--mcode-state", "shell")):
            admitted = create(*args)
            self.assertEqual(admitted.binds[runtime.CONTAINER_MCODE_ROOT], (profiles, False))
        for args in (("--version",), ("--help",), ("exec", "--help"), ("login", "--help")):
            self.assertNotIn(runtime.CONTAINER_MCODE_ROOT, create("mcode", *args).binds)
        for agent in ("shell", "claude", "codex"):
            other = create(agent)
            self.assertFalse(any(profiles.is_relative_to(src) for src, _ in other.binds.values() if src))
            self.assertNotEqual(admitted.base_config_hash, other.base_config_hash)
        self.config.box.env.set = {mcode.DATA_ENV: "/chosen"}
        self.assertNotIn(runtime.CONTAINER_MCODE_ROOT, create("mcode").binds)
        self.config.box.env.set.clear()
        server = ("app-server", "--data-dir", "/project/account", "--stdio")
        self.assertNotIn(runtime.CONTAINER_MCODE_ROOT, create("mcode", *server).binds)
        self.assertEqual(self.launch.call_args.args[4][mcode.DATA_ENV], "/project/account")
        for spec in (other, admitted):
            spec.creation_config._box_policy = runtime.workspace_box_policy(spec)
            with mock.patch.object(runtime, "existing_workspace_spec", return_value=spec):
                checked = replace(spec, check_mcode=True)
                if spec is other:
                    self.assertEqual(create("mcode", *server), checked)
                    with mock.patch("agent_box.external_launch.selected_model"):
                        self.assertEqual(create("mcode", api_provider="fixture"), checked)
                        with self.assertRaisesRegex(AgentBoxError, "--mcode-state"):
                            create("--mcode-state", "mcode", api_provider="fixture")
                    for args in (("--version",), ("--help",), ("exec", "--help"), ("login", "--help")):
                        self.assertEqual(create("mcode", *args), checked)
                    with self.assertRaisesRegex(AgentBoxError, "--mcode-state"):
                        create("mcode")
                else:
                    self.assertEqual(create("mcode"), checked)

    def test_workspace_binds_cannot_expose_a_future_profiles_accounts(self):
        """A second state root can appear below a directory a first box already mounts."""
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            with mock.patch.object(paths, "HOST_PRIVATE_STATE_ROOT", root / "private"):
                project = root / "first"
                project.mkdir()
                runtime.protect_mounts({project: (project, False)})
                workspace = runtime.workspace_identity(self.workspace)
                first = paths.mcode_state_root(project, workspace)
                future = paths.mcode_state_root(project / "second-state", workspace)
                self.assertNotEqual(first, future)
                self.assertFalse(future.is_relative_to(project))
                for path in (first, future, future.parent, future.parent.parent, root):
                    with self.assertRaisesRegex(AgentBoxError, "private host state"):
                        runtime.protect_mounts({path: (path, True)})
                destination = runtime.CONTAINER_MCODE_ROOT
                runtime.protect_mounts({destination: (future, False)})
                runtime.protect_container_mounts({"Mounts": [{"Destination": str(destination), "Type": "bind",
                                                              "Source": str(future), "RW": True}]})
                for invalid in (future.parent, future / "default", paths.herdr_state_root()):
                    with self.assertRaisesRegex(AgentBoxError, "MiniMax profile mount"):
                        runtime.protect_mounts({destination: (invalid, False)})
                future.parent.mkdir(parents=True)
                future.symlink_to(first)
                with self.assertRaisesRegex(AgentBoxError, "MiniMax profile mount"):
                    runtime.protect_mounts({destination: (future, False)})

    def test_launch_secrets_are_outside_a_siblings_project_bind(self):
        """A project can contain another launcher's state before the second box exists."""
        project = runtime.STATE_ROOT / "first-project"
        self.config.box.env.set = {"MCODE_PROVIDER_API_KEY": "fixture"}
        with (mock.patch.object(runtime, "STATE_ROOT", project / "second-state"),
              mock.patch.object(runtime, "announce_existing_sessions"),
              mock.patch.object(runtime.TmuxSession, "finish", return_value=0)):
            runtime.protect_mounts({project: (project, False)})
            for interactive in (False, True):
                with (self.subTest(interactive=interactive), mock.patch.object(runtime, "tmux_enabled", return_value=interactive),
                      self.assertRaises(SystemExit)):
                    runtime.runtime_main(["mcode"], runtime.PACKAGE_ROOT)
                spec, _, command, *_ = self.launch.call_args.args
                path, _, values = self.launch.call_args.kwargs["pane_env"]
                self.assertEqual(values["MCODE_PROVIDER_API_KEY"], "fixture")
                self.assertFalse(path.is_relative_to(project))
                with self.assertRaisesRegex(AgentBoxError, "private host state"):
                    runtime.protect_mounts({path.parent: (path.parent, True)})
                self.assertIn(str(paths.CONTAINER_LAUNCH_ENV / path.name), command)
                self.assertEqual(spec.binds[paths.CONTAINER_LAUNCH_ENV], (path.parent, False))

    def test_nested_launches_start_with_fresh_session_markers(self):
        """The child CLI supplies its own identity, even when multiple parent markers were forwarded."""
        from agent_box import workflow

        markers = {"claude": "CLAUDECODE", "codex": "CODEX_THREAD_ID",
                   "mcode": mcode.BROKER, "agy": "ANTIGRAVITY_CONVERSATION_ID"}
        inherited = dict.fromkeys([*markers.values(), mcode.SCOUT_PID], "outer")
        self.config.box.env.forward = list(inherited)
        self.config.box.env.set = {markers["agy"]: "configured"}
        with (mock.patch.dict(os.environ, inherited, clear=True),
              mock.patch.object(runtime.shutil, "which", return_value="/usr/bin/fixture"),
              mock.patch.object(agy, "executable", return_value="/usr/bin/fixture"),
              mock.patch.object(runtime.subprocess, "call", return_value=0) as call):
            for agent in markers:
                with self.subTest(agent=agent):
                    self.assertEqual(runtime.host_main(agent, ["--version"]), 0)
                    env = call.call_args.kwargs["env"]
                    self.assertTrue(inherited.keys().isdisjoint(env))
                    with mock.patch.dict(os.environ, env | {markers[agent]: "child"}, clear=True):
                        self.assertEqual(workflow.session_provider(), agent)
                    self.assertEqual(dict(os.environ), inherited)
                    flags, child = runtime.invocation_env(self.config, agent)
                    self.assertTrue(inherited.keys().isdisjoint(flag.partition("=")[0] for flag in flags))
                    self.assertTrue(inherited.keys().isdisjoint(child))

    def test_nested_box_without_profiles_refuses_implicit_login(self):
        """A shell-first box may use a custom directory but cannot silently lose a login."""
        with (mock.patch.object(runtime, "inside_box", return_value=True), mock.patch.object(mcode, "check_image"),
              mock.patch.dict(os.environ, {"AGENT_BOX_MCODE_ROOT": "/project"}, clear=True),
              mock.patch.object(mcode, "profiles_mounted", return_value=False),
              mock.patch.object(runtime.subprocess, "call", return_value=0) as call):
            with self.assertRaisesRegex(AgentBoxError, "--mcode-state"):
                runtime.host_main("mcode", ["login"])
            call.assert_not_called()
            with mock.patch("agent_box.external_launch.selected_model"):
                runtime.host_main("mcode", [], api_provider="fixture")
                self.assertNotIn(mcode.DATA_ENV, call.call_args.kwargs["env"])
            for args in (["--version"], ["-h"], ["login", "--help"]):
                runtime.host_main("mcode", args)
                self.assertNotIn(mcode.DATA_ENV, call.call_args.kwargs["env"])
            os.environ[mcode.DATA_ENV] = "/chosen"
            runtime.host_main("mcode", ["login"])
            self.assertEqual(call.call_args.kwargs["env"][mcode.DATA_ENV], "/chosen")

    def test_nested_profile_needs_the_exact_writable_mount(self):
        """A parent bind, a directory in the image or a stale environment cannot opt in."""
        target = runtime.CONTAINER_MCODE_ROOT
        for path, mode, present in ((target, "rw", True), (target, "ro", False),
                                    (target.parent, "rw", False), (target / "other", "rw", False)):
            data = f"123 10 1:2 / {path} {mode},relatime - ext4 /dev/example rw\n".encode()
            with self.subTest(path=path, mode=mode), mock.patch("builtins.open", mock.mock_open(read_data=data)):
                self.assertEqual(mcode.profiles_mounted(), present)
        for inherited in ("/project", str(target / "../outside"), str(target / "x/y")):
            env = {mcode.PROFILE_DIR_ENV: inherited, mcode.DATA_ENV: inherited}
            with self.subTest(inherited=inherited), self.assertRaises(AgentBoxError):
                mcode.workspace_environment(target, ["login"], env)

    def test_workspace_mounts_cannot_replace_the_pinned_runtime(self):
        """A host wrapper reporting the expected version must never replace the image binary."""
        state = runtime.workspace_runtime_state(self.workspace)
        for destination in ("/usr/local", "/usr/local/bin/mcode", "/usr/local/bin/mcode-tools",
                            "/usr/bin", "/usr/bin/node", "/bin/node", "/opt", "/opt/agent-box-mcode/bin"):
            mount = runtime.MountSpec(Path(destination), True)
            with self.subTest(destination=destination), self.assertRaisesRegex(AgentBoxError, "bundled MiniMax"):
                runtime.workspace_container_spec(self.workspace, [mount], runtime.PACKAGE_ROOT, self.config)
            with self.assertRaisesRegex(AgentBoxError, "bundled MiniMax"):
                runtime.protect_container_mounts({"Mounts": [{"Type": "bind", "Destination": destination,
                                                              "Source": str(state.root), "RW": False}]},
                                                 check_mcode=True)
        mcode.check_image_mounts(["/opt/other", "/usr/local/share", "/usr/bin/node-tools"])

    def test_claude_and_codex_accept_opt_without_minimax_admission(self):
        """An explicit Claude or Codex launch can use /opt even when MiniMax is the default agent."""
        for agent in ("claude", "codex"):
            with self.subTest(agent=agent):
                options, args = launch_options.parse(["--mount", "/opt:ro", "--no-tmux", agent, "--version"])
                with self.assertRaises(SystemExit) as status:
                    runtime.runtime_main(args, runtime.PACKAGE_ROOT, options)
                self.assertEqual(status.exception.code, 3)
                spec = self.launch.call_args.args[0]
                self.assertEqual(spec.binds[Path("/opt")], (Path("/opt"), True))
                self.assertFalse(spec.check_mcode)
                spec.creation_config._box_policy = runtime.workspace_box_policy(spec)
                with (mock.patch.object(runtime, "existing_workspace_spec", return_value=spec),
                      self.assertRaises(SystemExit) as status):
                    runtime.runtime_main(args, runtime.PACKAGE_ROOT, options)
                self.assertEqual(status.exception.code, 3)

    def test_minimax_admission_rejects_opt_for_new_and_existing_boxes(self):
        """Built-in, named and workflow MiniMax launches cannot use a shadowed image runtime."""
        existing = runtime.workspace_container_spec(self.workspace, [], runtime.PACKAGE_ROOT, self.config)
        existing.creation_config._box_policy = runtime.workspace_box_policy(existing)
        existing.binds[Path("/opt")] = (Path("/opt"), True)
        cases = [
            (["mcode"], "", {}),
            (["mcode", "--version"], "named", {}),
            (["--mcode-state", "claude", "--version"], "", {}),
        ]
        model = {"provider": "mcode", "model": "minimax/MiniMax-M4"}
        for role in ("worker", "scout", "review", "sync"):
            cases.append((["codex", "--version"], "", {role: {"models": [model]}}))
        cases.extend((
            (["claude", "--version"], "", {"worker": {"tiers": {"2": [model]}}}),
            (["codex", "--version"], "", {"review": {"final_reviewer": model}}),
        ))
        for box in (None, existing):
            for args, api_provider, workflow in cases:
                with (self.subTest(join=box is not None, args=args, api_provider=api_provider, workflow=workflow),
                      mock.patch.object(runtime, "existing_workspace_spec", return_value=box),
                      mock.patch("agent_box.external_launch.selected_model"),
                      self.assertRaisesRegex(AgentBoxError, "bundled MiniMax")):
                    self.config.workflow = Config.from_dict({"workflow": {"enabled": bool(workflow),
                                                                          **workflow}}).workflow
                    mount = [] if box else ["--mount", "/opt:ro"]
                    options, rest = launch_options.parse([*mount, *args])
                    runtime.runtime_main(rest, runtime.PACKAGE_ROOT, options, api_provider=api_provider)
        self.launch.assert_not_called()

    def test_exec_admission_rechecks_minimax_mounts_on_a_running_box(self):
        """The final container inspection must enforce the launch's own MiniMax policy."""
        spec = runtime.workspace_container_spec(self.workspace, [], runtime.PACKAGE_ROOT, self.config)
        spec = replace(spec, admitted_id="box")
        box = {"Id": spec.admitted_id, "State": {"Status": "running"},
               "Config": {"Labels": {runtime.WORKSPACE_CONTAINER_LABEL: "true",
                                     runtime.WORKSPACE_CONTAINER_WORKSPACE_LABEL: spec.workspace_id,
                                     runtime.WORKSPACE_CONTAINER_SCHEMA_LABEL: runtime.WORKSPACE_CONTAINER_SCHEMA}},
               "Mounts": [{"Type": "bind", "Destination": "/opt", "Source": "/opt", "RW": False}]}
        with (mock.patch.object(runtime, "inspect_workspace_container", return_value=box),
              mock.patch.object(runtime, "container_has_keeper", return_value=True)):
            with self.assertRaisesRegex(AgentBoxError, "bundled MiniMax"):
                runtime.ensure_workspace_container(spec)
            runtime.ensure_workspace_container(replace(spec, check_mcode=False))

    def test_attach_checks_opt_only_for_the_selected_minimax_session(self):
        """A legacy /opt mount must not prevent listing or reattaching Claude or Codex panes."""
        box = {"Id": "box", "State": {"Status": "running"},
               "Mounts": [{"Type": "bind", "Destination": "/opt", "Source": "/opt", "RW": False}]}
        sessions = ["claude-1", "codex-2", "mcode-3"]
        start = mock.Mock()
        start.return_value.wait.return_value = 0
        with (mock.patch("sys.stdin.isatty", return_value=True), mock.patch("sys.stdout.isatty", return_value=True),
              mock.patch.object(runtime, "inspect_workspace_container", return_value=box),
              mock.patch.object(runtime, "tmux_sessions", return_value=sessions),
              mock.patch.object(runtime.clipboard, "launcher", return_value=nullcontext(start)),
              mock.patch.object(runtime.links, "reattach"),
              mock.patch.object(runtime, "cleanup_workspace_container_if_idle"),
              mock.patch.object(runtime, "release_k3s"),
              mock.patch.object(runtime, "release_nested_podman")):
            with self.assertRaisesRegex(AgentBoxError, "holds several sessions"):
                runtime.attach_main([], observe_desktop=False)
            for session in sessions[:2]:
                with self.subTest(session=session):
                    self.assertEqual(runtime.attach_main([session], observe_desktop=False), 0)
                    self.assertIn(session, start.call_args.args[0])
            start.reset_mock()
            with self.assertRaisesRegex(AgentBoxError, "bundled MiniMax"):
                runtime.attach_main(["mcode-3"], observe_desktop=False)
            start.assert_not_called()

    def test_literal_help_is_an_interactive_prompt(self):
        """MiniMax Code 0.8 accepts a help flag, but has no help subcommand."""
        self.assertTrue(mcode.interactive(["help"]))
        self.assertIn(mcode.PROFILE_DIR_ENV, mcode.workspace_environment(runtime.CONTAINER_MCODE_ROOT, ["help"], {}))

    def test_remote_control_request_reports_local_only_without_changing_minimax(self):
        """A working terminal alone cannot confirm that the phone can drive the session."""
        with (mock.patch("sys.stdin.isatty", return_value=True), mock.patch("sys.stdout.isatty", return_value=True),
              mock.patch.object(runtime, "inside_box", return_value=False),
              mock.patch.object(runtime.shutil, "which", side_effect=lambda name: "/native/" + name),
              mock.patch.object(runtime.host_k3s, "reserve", return_value=None),
              mock.patch.object(runtime.subprocess, "call", return_value=7) as call):
            for host in (False, True):
                for flags, args, notice in ((["--remote-control"], ["prompt"], True),
                                            (["--no-remote-control"], [], False),
                                            ([], [], False), (["--remote-control"], ["exec", "hi"], False)):
                    options, _ = launch_options.parse(["--no-tmux", *flags])
                    with self.subTest(host=host, flags=flags, args=args), mock.patch.object(runtime, "warn") as warn:
                        if host:
                            self.assertEqual(runtime.host_main(None, args, options), 7)
                            self.assertEqual(self.guarded_argv(call.call_args.args[0]), ["/native/mcode", *args])
                        else:
                            with self.assertRaises(SystemExit):
                                runtime.runtime_main(args, runtime.PACKAGE_ROOT, options)
                            self.assertEqual(self.guarded_argv(self.launch.call_args.args[2]), [mcode.BINARY, *args])
                        self.assertEqual("Remote Control" in str(warn.call_args_list), notice)

    def test_protocol_commands_keep_stderr_separate_even_on_a_terminal(self):
        """A Podman PTY would merge diagnostics into JSON or RPC despite redirection."""
        self.launch.side_effect = self.real_launch
        process = mock.Mock()
        process.poll.return_value = process.wait.return_value = 0

        def admitted(spec):
            labels = dict(item.removeprefix("--label=").split("=", 1) for item in spec.create_argv
                          if item.startswith("--label="))
            inspect_box.return_value = {"Id": "admitted", "State": {"Status": "running"}, "Config": {"Labels": labels}}

        with (mock.patch("sys.stdin.isatty", return_value=True), mock.patch("sys.stdout.isatty", return_value=True),
              mock.patch.object(runtime, "existing_workspace_spec", return_value=None),
              mock.patch.object(runtime, "inspect_workspace_container") as inspect_box,
              mock.patch.object(runtime, "ensure_workspace_container", side_effect=admitted),
              mock.patch.object(runtime.clipboard, "launcher", side_effect=lambda _: nullcontext(runtime.subprocess.Popen)),
              mock.patch.object(runtime, "cleanup_workspace_container_if_idle"),
              mock.patch.object(runtime, "release_nested_podman"),
              mock.patch.object(mcode, "check_image", return_value={}),
              mock.patch.object(runtime.subprocess, "Popen", return_value=process) as popen):
            for command, terminal in (("exec", True), ("acp", True), ("app-server", True),
                                      ("provider list --json", True), ("provider test p --json", True),
                                      ("plugin list --json", True), ("login", True), ("provider", False),
                                      ("login", False), (None, False)):
                with (self.subTest(command=command, terminal=terminal), mock.patch("sys.stderr.isatty", return_value=terminal),
                      self.assertRaises(SystemExit)):
                    args = ["mcode", "--profile=work"]
                    if command:
                        args.extend(command.split())
                    runtime.runtime_main(args, runtime.PACKAGE_ROOT, runtime.LaunchOptions(tmux=False))
                argv = popen.call_args.args[0]
                self.assertEqual(argv[:2], ["podman", "exec"])
                self.assertIn("--interactive", argv)
                self.assertEqual("--tty" in argv, command is None or (terminal and command == "login"))

    def test_guided_setup_avoids_observer_grants_even_in_a_desktop_pane(self):
        """A guided launch may attach to Desktop without installing hooks, servers or skills."""
        bot = self.config.host.notifications
        bot.enabled, bot.telegram_token, bot.telegram_chat_id = True, "fixture", "chat"
        self.config.box.browser.enabled = True
        with (mock.patch.object(runtime, "desktop_launch", return_value=123),
              mock.patch.object(runtime, "tmux_enabled", return_value=True),
              mock.patch.object(runtime, "browser_session") as browser,
              mock.patch.object(runtime.mcode_bridge, "command", side_effect=SystemExit) as plan,
              self.assertRaises(SystemExit)):
            runtime.runtime_main(["mcode", "guided prompt"], runtime.PACKAGE_ROOT, apply_integrations=False)
        browser.assert_not_called()
        self.assertEqual(plan.call_args.args[1], {})
        self.assertTrue(plan.call_args.kwargs["setup"])
        self.assertFalse(plan.call_args.kwargs["notifications"])
        self.assertFalse(plan.call_args.kwargs["desktop"])

    def test_direct_herdr_notices_reopen_the_original_profile_in_both_modes(self):
        """The default picker cannot find a named profile's conversation after process loss."""
        options = runtime.LaunchOptions(tmux=False)
        with (mock.patch.object(runtime, "desktop_launch", return_value=123),
              mock.patch.object(runtime, "warn") as warn,
              mock.patch.object(runtime.herdr, "clear_status"),
              mock.patch.object(runtime.shutil, "which", return_value="/bin/mcode"),
              mock.patch.object(runtime.subprocess, "call", return_value=0)):
            for args in (["--profile", "work"], ["--model", "model", "--profile=work"]):
                runtime.host_main("mcode", args, options)
                self.assertIn("mcode --profile work --session", warn.call_args.args[0])
                warn.reset_mock()
                with self.assertRaises(SystemExit):
                    runtime.runtime_main(["mcode", *args], runtime.PACKAGE_ROOT, options)
                self.assertIn("mcode --profile work --session", warn.call_args.args[0])

    def test_desktop_collector_delivers_only_the_current_minimax_pane_environment(self):
        """The Desktop admission replaces the ordinary tmux handoff, including profile and proxy."""
        self.config.box.env.set = {"SELECTED": "fixture", "HTTPS_PROXY": "http://old",
                                   "HC_TERMINAL_SOCKET": "forbidden"}
        self.config.box.env.forward = ["MCODE_PROVIDER_API_KEY"]
        proxy = {"HTTPS_PROXY": "http://selected"}
        bot = self.config.host.notifications
        bot.enabled, bot.telegram_token, bot.telegram_chat_id = True, "bot-secret", "chat-secret"

        def launch(spec, workspace, *, prepare_invocation, prepare_notifications, **kwargs):
            with prepare_notifications("1" * 64):
                command, flags, _, handoff = prepare_invocation()
            self.assertIn("_herdr-pane", command)
            self.assertIn("_herdr-start", command)
            self.assertNotIn("private-key", str((command, flags)))
            self.assertEqual(flags, ["TERM=screen-256color"])
            self.assertIsNone(handoff)
            return 0

        self.launch.side_effect = launch
        with (mock.patch.dict(os.environ, MCODE_PROVIDER_API_KEY="private-key", TERM="screen-256color"),
              mock.patch.object(runtime, "desktop_launch", return_value=123),
              mock.patch.object(runtime, "agent_proxy_environment", return_value=proxy),
              mock.patch.object(runtime, "tmux_enabled", return_value=True),
              mock.patch.object(runtime, "announce_existing_sessions"),
              mock.patch.object(runtime.herdr, "start_record") as record,
              mock.patch.object(runtime.herdr, "recorded_exit", return_value=0),
              mock.patch.object(runtime.herdr, "clear_status"),
              mock.patch.object(runtime.TmuxSession, "finish", return_value=0),
              self.assertRaises(SystemExit)):
            runtime.runtime_main(["mcode", "--profile", "work"], runtime.PACKAGE_ROOT)
        env = record.call_args.kwargs["route_env"]
        self.assertEqual(env[mcode.DATA_ENV], str(runtime.CONTAINER_MCODE_ROOT / "work"))
        self.assertEqual(env["SELECTED"], "fixture")
        self.assertEqual(env["HTTPS_PROXY"], proxy["HTTPS_PROXY"])
        self.assertEqual(env["MCODE_PROVIDER_API_KEY"], "private-key")
        self.assertNotIn("HC_TERMINAL_SOCKET", env)
        self.assertIn("AGENT_BOX_RUNTIME_CONFIG", env)
        route = fixture_route(container=True)
        self.assertEqual({key: env[key] for key in route}, route)
        self.assertTrue(set(runtime.notify_module.BOT_KEYS).isdisjoint(env))
        self.assertNotIn("bot-secret", str(env))
        self.assertNotIn("chat-secret", str(env))
        origin, _ = runtime.notify_service.launch.call_args.args
        self.assertTrue(origin.desktop)
        self.assertEqual(origin.container, "1" * 64)
        self.assertEqual(env[runtime.herdr.RUN_ENV], "mcode/" + origin.target.removeprefix("mcode-"))

    def test_named_connection_owns_account_after_box_environment_restore(self):
        """A direct overlay, tmux or Desktop must never overwrite the prepared endpoint."""
        from agent_box import external_launch
        from agent_box.external_config import parse_connections
        self.config.agents.external_apis = parse_connections({"lab": {
            "enabled": True, "api_key": "named-key", "models": {"model": {}},
            "mcode": {"url": "https://example.invalid/v1", "default_model": "model"}}})
        self.config.box.env.set = {mcode.DATA_ENV: "/native", "PATH": "/custom"}
        for mode in ("direct", "tmux", "desktop"):
            captured = []
            def launch(spec, workspace, *args, **kwargs):
                if args:
                    captured.append((args[0], kwargs.get("pane_env")))
                else:
                    command, _, _, pane = kwargs["prepare_invocation"]()
                    captured.append((command, pane))
                return 0

            self.launch.side_effect = launch
            with (self.subTest(mode=mode), mock.patch.object(runtime, "tmux_enabled", return_value=mode != "direct"),
                  mock.patch.object(runtime, "desktop_launch", return_value=123 if mode == "desktop" else None),
                  mock.patch.object(runtime, "announce_existing_sessions"),
                  mock.patch.object(runtime.herdr, "start_record") as record,
                  mock.patch.object(runtime.herdr, "recorded_exit", return_value=0),
                  mock.patch.object(runtime.herdr, "clear_status"),
                  mock.patch.object(runtime.TmuxSession, "finish", return_value=0), self.assertRaises(SystemExit)):
                runtime.runtime_main(["mcode"], runtime.PACKAGE_ROOT, api_provider="lab")
            command, pane = captured[0]
            if mode == "desktop":
                before = command.index("_herdr-start")
                env = record.call_args.kwargs["route_env"]
            else:
                before = command.index(str(runtime.CONTAINER_LAUNCHER_ROOT / "agent_box/host_session.py"))
                env = pane[2]
            wrapper = command.index("_external")
            self.assertLess(before, wrapper)
            self.assertEqual(command[wrapper - 4:wrapper], runtime.BOX_HELPER)
            self.assertEqual(env[mcode.DATA_ENV], "/native")
            self.assertNotIn("named-key", str(command))
            with tempfile.TemporaryDirectory() as tmp:
                argv, child = external_launch.prepare(command[wrapper + 3:], "lab", "mcode", self.config, tmp, env)
                self.assertEqual(child[mcode.DATA_ENV], str(Path(tmp) / "profile"))
                self.assertEqual(child[external_launch.API_ENV], "named-key")
                self.assertIn("_mcode-start", argv)

    def test_interactive_credentials_belong_to_one_pane(self):
        """A later client must not inherit the first MiniMax account from the shared tmux server."""
        self.config.agents.default = "codex"
        self.config.box.env.set = {"MCODE_PROVIDER_API_KEY": "secret-value", "MINIMAX_DATA_DIR": "/chosen"}
        with (mock.patch("sys.stdin.isatty", return_value=True), mock.patch("sys.stdout.isatty", return_value=True),
              mock.patch.object(runtime, "announce_existing_sessions"),
              mock.patch.object(runtime.TmuxSession, "finish", return_value=0), self.assertRaises(SystemExit)):
            runtime.runtime_main(["mcode", "--model", "exec", "--profile=dev"], runtime.PACKAGE_ROOT)
        _, _, command, flags, _ = self.launch.call_args.args
        self.assertNotIn("secret-value", str((command, flags)))
        self.assertNotIn("MCODE_PROVIDER_API_KEY", flags)
        _, session, values = self.launch.call_args.kwargs["pane_env"]
        self.assertTrue(session.name.startswith("mcode-"))
        self.assertEqual(values["MINIMAX_DATA_DIR"], "/chosen")
        self.assertEqual(values["MCODE_PROVIDER_API_KEY"], "secret-value")

    def test_literal_path_only_reaches_the_box_process(self):
        """A project PATH must not select a host Podman binary or the shared tmux server."""
        self.config.box.env.set = {"PATH": "/only-in-box", "KEY": "one\ntwo", "TERM": "dumb"}
        for interactive in (False, True):
            with (self.subTest(interactive=interactive), mock.patch("sys.stdin.isatty", return_value=True),
                  mock.patch("sys.stdout.isatty", return_value=True),
                  mock.patch.object(runtime, "announce_existing_sessions"),
                  mock.patch.object(runtime.TmuxSession, "finish", return_value=0), self.assertRaises(SystemExit)):
                runtime.runtime_main(["mcode"] if interactive else ["mcode", "--help"], runtime.PACKAGE_ROOT)
            _, _, command, flags, client = self.launch.call_args.args
            self.assertEqual(client["PATH"], os.environ["PATH"])
            self.assertNotIn("/only-in-box", str((command, flags)))
            path, session, values = self.launch.call_args.kwargs["pane_env"]
            self.assertEqual(bool(session), interactive)
            runtime.write_session_environment(path, values)
            runner = command.index(str(runtime.CONTAINER_LAUNCHER_ROOT / "agent_box/host_session.py"))
            command[command.index(str(paths.CONTAINER_LAUNCH_ENV / path.name))] = str(path)
            target = runtime.BOX_HELPER[0] if interactive else mcode.BINARY
            output = subprocess.check_output([
                sys.executable, str(runtime.HOST_SESSION_RUNNER), *command[runner + 1:command.index(target, runner + 1)],
                sys.executable, "-c", "import os; print(os.environ['PATH'], os.environ['KEY'], os.environ['TERM'])",
            ], env={"TERM": "pane"})
            self.assertEqual(output, b"/only-in-box one\ntwo " + (b"pane\n" if interactive else b"dumb\n"))
            self.assertFalse(path.exists())

    def test_pane_defaults_lose_to_users_but_policy_wins(self):
        """MiniMax can start Claude children, so a reaper override must survive tmux."""
        name = runtime.PRESSURE_REAP_OPT_OUT
        proxy = {"HTTPS_PROXY": "http://configured"}
        for source, expected in (("default", "1"), ("forward", "0"), ("literal", "0")):
            self.config.box.env.forward = [name] if source == "forward" else []
            self.config.box.env.set = {"AGENT_BOX_RUNTIME_CONFIG": "/stale", "HTTPS_PROXY": "http://stale"}
            if source == "literal":
                self.config.box.env.set[name] = "0"
            with (self.subTest(source=source), mock.patch.dict(os.environ, {name: "0"}),
                  mock.patch("sys.stdin.isatty", return_value=True), mock.patch("sys.stdout.isatty", return_value=True),
                  mock.patch.object(runtime, "announce_existing_sessions"),
                  mock.patch.object(runtime, "agent_proxy_environment", return_value=proxy),
                  mock.patch.object(runtime.TmuxSession, "finish", return_value=0), self.assertRaises(SystemExit)):
                runtime.runtime_main(["mcode"], runtime.PACKAGE_ROOT)
            _, _, values = self.launch.call_args.kwargs["pane_env"]
            self.assertEqual(values[name], expected)
            self.assertNotEqual(values["AGENT_BOX_RUNTIME_CONFIG"], "/stale")
            self.assertEqual(values["HTTPS_PROXY"], proxy["HTTPS_PROXY"])

    def test_interrupted_direct_client_leaves_its_handoff_for_the_admitted_exec(self):
        """A Podman client interruption does not cancel a runner that has yet to read its file."""
        self.config.box.env.set = {"EXAMPLE": "private"}
        self.launch.side_effect = self.real_launch
        process = mock.Mock()
        process.poll.return_value = None
        process.wait.side_effect = KeyboardInterrupt
        with (mock.patch.object(runtime, "ensure_workspace_container"),
              mock.patch.object(runtime, "container_has_workloads", return_value=True),
              mock.patch.object(mcode, "check_image", return_value={}),
              mock.patch.object(runtime.subprocess, "Popen", return_value=process),
              self.assertRaises(KeyboardInterrupt)):
            runtime.runtime_main(["mcode", "--help"], runtime.PACKAGE_ROOT)
        path, session, _ = self.launch.call_args.kwargs["pane_env"]
        self.assertIsNone(session)
        output = subprocess.check_output([sys.executable, "-I", "-S", str(runtime.HOST_SESSION_RUNNER),
                                          "--overlay-direct", str(path), "/bin/sh", "-c", 'echo "$EXAMPLE"'])
        self.assertEqual(output, b"private\n")
        self.assertFalse(path.exists())

    def test_idle_keeper_removes_abandoned_direct_and_pane_environments(self):
        """The last launcher may die before the box process consumes the private file."""
        self.config.box.env.set = {"KEY": "private"}
        with self.assertRaises(SystemExit):
            runtime.runtime_main(["mcode", "--help"], runtime.PACKAGE_ROOT)
        path, _, values = self.launch.call_args.kwargs["pane_env"]
        runtime.write_session_environment(path, values)
        session = runtime.TmuxSession("mcode-abcdef012345", path.parent / "unused.status")
        pane = runtime.session_environment_path(session, path.parent)
        runtime.write_session_environment(pane, values)
        unrelated = pane.with_name(pane.name.replace("abcdef", "unowned"))
        unrelated.touch()
        keeper = Path(runtime.__file__).with_name("keeper.sh").read_text()
        # Give the real idle loop only PID 1 and skip its sleeps.
        (path.parent / "proc/1").mkdir(parents=True)
        keeper = keeper.replace(str(paths.CONTAINER_LAUNCH_ENV), ".")
        subprocess.run(["bash", "-c", "sleep() { :; }\n" + keeper.replace("/proc/", "./proc/"),
                        "keeper", str(path.parent.parent / "test.lock")],
                       cwd=path.parent, check=True, timeout=5)
        self.assertFalse(path.exists())
        self.assertFalse(pane.exists())
        self.assertTrue(unrelated.exists())

    def test_nested_profile_switch_preserves_only_explicit_roots(self):
        """The parent's generated path must not silently redirect a different account's login."""
        self.enterContext(mock.patch.object(mcode, "profiles_mounted", return_value=True))
        parent = mcode.workspace_environment(runtime.CONTAINER_MCODE_ROOT, ["--profile=personal"], {})
        parent.update({"MAVIS_DATA_DIR": str(runtime.CONTAINER_MCODE_ROOT / "personal"),
                       "__MAVIS_RUNTIME_MANAGED": "1"})
        for extra, args, expected in [
                ({}, [], str(runtime.CONTAINER_MCODE_ROOT / "personal")), ({}, ["--profile", "work"], str(runtime.CONTAINER_MCODE_ROOT / "work")),
                ({"MAVIS_DATA_DIR": "/custom"}, ["--profile=work"], "/custom"),
                ({mcode.DATA_ENV: "/my-account"}, ["--profile=work"], "/my-account")]:
            with (self.subTest(expected=expected), mock.patch.object(runtime, "inside_box", return_value=True), mock.patch.object(mcode, "check_image"),
                  mock.patch.object(runtime.shutil, "which", side_effect=lambda name: name),
                  mock.patch.dict(os.environ, parent | extra, clear=True),
                  mock.patch.object(runtime.subprocess, "call", return_value=0) as call):
                runtime.host_main("mcode", [*args, "provider", "list"])
                env = call.call_args.kwargs["env"]
                self.assertEqual(env[mcode.DATA_ENV], expected)
                self.assertNotIn("__MAVIS_RUNTIME_MANAGED", env)
                self.assertNotIn("MAVIS_DATA_DIR", env)
                self.assertEqual(env.get(mcode.PROFILE_DIR_ENV), expected if not extra else None)

    def test_bundled_child_profile_replaces_only_a_restored_custom_account(self):
        """A nested provider command and its observer must agree after Bash strips a custom root."""
        self.enterContext(mock.patch.object(runtime, "inside_box", return_value=True))
        self.enterContext(mock.patch.object(mcode, "check_image"))
        mounts = self.enterContext(mock.patch.object(mcode, "profiles_mounted", return_value=True))
        child = runtime.CONTAINER_MCODE_ROOT / "child"
        args = ["--profile", "child", "provider", "list"]
        source = {mcode.SAVED_DATA: "/mounted/custom", mcode.BROKER: "local", mcode.SAVED_REGION: "cn"}
        with mock.patch.dict(os.environ, source, clear=True), mock.patch.object(runtime.subprocess, "call", return_value=0) as call:
            mcode.restore_account(os.environ)
            for command, extra, expected in (
                    (args, {}, child), (args[2:], {}, Path("/mounted/custom")),
                    (args, {mcode.DATA_ENV: "/mounted/custom"}, Path("/mounted/custom")),
                    (args, {"MAVIS_DATA_DIR": "/explicit"}, Path("/explicit"))):
                with self.subTest(command=command, extra=extra):
                    self.config.box.env.set = extra
                    runtime.host_main("mcode", command, runtime.LaunchOptions(env=list(extra.items())))
                    env = call.call_args.kwargs["env"]
                    self.assertEqual(env.get(mcode.PROFILE_DIR_ENV), str(child) if expected == child else None)
                    self.assertEqual(env["MAVIS_REGION"], "cn")
                    self.assertNotIn("__MAVIS_RUNTIME_MANAGED", env)
                    for lookup in (command, []):
                        self.assertEqual(runtime.mcode_bridge.mcode_account.profile_directory(env, lookup), expected)
            self.config.box.env.set = {}
            mounts.return_value = False
            with self.assertRaisesRegex(AgentBoxError, "no MiniMax profiles"):
                runtime.host_main("mcode", args)
            with self.assertRaisesRegex(AgentBoxError, "Invalid MiniMax"):
                runtime.host_main("mcode", ["--profile=../outside", "provider", "list"])

    def test_explicit_nested_profile_variable_overrides_only_a_generated_root(self):
        """MINIMAX_PROFILE must be able to select an account from the parent pane."""
        self.enterContext(mock.patch.object(mcode, "profiles_mounted", return_value=True))
        parent = mcode.workspace_environment(runtime.CONTAINER_MCODE_ROOT, ["--profile=personal"], {})
        parent.update({"MAVIS_DATA_DIR": str(runtime.CONTAINER_MCODE_ROOT / "personal")})
        self.config.box.env.set = {"MINIMAX_PROFILE": "work"}
        for source, expected in ((parent, str(runtime.CONTAINER_MCODE_ROOT / "work")), (parent | {mcode.DATA_ENV: "/custom"}, "/custom")):
            with (self.subTest(expected=expected), mock.patch.object(runtime, "inside_box", return_value=True),
                  mock.patch.object(mcode, "check_image"), mock.patch.dict(os.environ, source, clear=True),
                  mock.patch.object(runtime.subprocess, "call", return_value=0) as call):
                runtime.host_main("mcode", ["provider", "list"], runtime.LaunchOptions(env=[("MINIMAX_PROFILE", "work")]))
                self.assertEqual(call.call_args.kwargs["env"][mcode.DATA_ENV], expected)

    def test_pane_ignores_another_clients_shell_setup(self):
        """A shared server's startup script must not run before pane isolation takes effect."""
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            script = root / "startup"
            script.write_text("cd /\n")
            pane = runtime.TmuxSession("mcode-123", root / "exit")
            for succeeds in (False, True):
                envfile = root / "private"
                runtime.write_session_environment(envfile, {"HOME": directory})
                program = [sys.executable, "-c", "import os; print(os.getcwd())"] if succeeds else [str(root / "absent")]
                argv = pane.wrap([sys.executable, "-I", "-S", str(runtime.HOST_SESSION_RUNNER),
                                  str(envfile), *program])
                result = subprocess.run(argv[argv.index("--") + 1:], cwd=root, capture_output=True, text=True,
                                        env={"BASH_ENV": str(script), "PATH": "/invalid"})
                self.assertEqual(pane.status_path.read_text() == "0", succeeds)
                self.assertFalse(envfile.exists())
                if succeeds:
                    self.assertEqual(result.stdout.strip(), directory)
                    self.assertEqual(pane.status_path.read_text(), "0")

    def test_explicit_parent_directory_stays_selected_despite_a_new_profile(self):
        """Passing the same path deliberately must override the inherited profile marker."""
        parent = mcode.workspace_environment(runtime.CONTAINER_MCODE_ROOT, ["--profile=personal"], {})
        parent.update({"MAVIS_DATA_DIR": str(runtime.CONTAINER_MCODE_ROOT / "personal")})
        for key in (mcode.DATA_ENV, "MAVIS_DATA_DIR"):
            for value in (None, parent[key]):
                options = runtime.LaunchOptions(env=[(key, value)])
                with (self.subTest(key=key, value=value), mock.patch.object(runtime, "inside_box", return_value=True),
                      mock.patch.object(mcode, "check_image"), mock.patch.dict(os.environ, parent, clear=True),
                      mock.patch.object(runtime.subprocess, "call", return_value=0) as call):
                    runtime.host_main("mcode", ["--profile=work", "provider", "list"], options)
                    env = call.call_args.kwargs["env"]
                    self.assertEqual(env[mcode.DATA_ENV], str(runtime.CONTAINER_MCODE_ROOT / "personal"))
                    self.assertNotIn(mcode.PROFILE_DIR_ENV, env)

    def test_directory_aliases_respect_launch_precedence_in_every_mode(self):
        """A forwarded or saved primary directory must not win over a more specific alias."""
        with (mock.patch.dict(os.environ, MINIMAX_DATA_DIR="/old", MAVIS_DATA_DIR="/new"),
              mock.patch.object(runtime.shutil, "which", return_value="/bin/mcode"),
              mock.patch.object(mcode, "check_image"),
              mock.patch.object(runtime.subprocess, "call", return_value=0) as call):
            for saved, value in ((False, "/new"), (True, "/new"), (True, None)):
                self.config.box.env.set = {mcode.DATA_ENV: "/old"} if saved else {}
                self.config.box.env.forward = [] if saved else [mcode.DATA_ENV]
                options = runtime.LaunchOptions(env=[("MAVIS_DATA_DIR", value)])
                self.config.box.env = self.config.box.env.overlay(options.env)
                with self.subTest(mode="workspace", saved=saved, value=value):
                    with self.assertRaises(SystemExit):
                        runtime.runtime_main(["mcode", "provider", "list"], runtime.PACKAGE_ROOT, options)
                    self.assertEqual(self.launch.call_args.args[4][mcode.DATA_ENV], "/new")
                for nested in (False, True):
                    with (self.subTest(nested=nested, saved=saved, value=value),
                          mock.patch.object(runtime, "inside_box", return_value=nested)):
                        runtime.host_main("mcode", ["provider", "list"], options)
                        self.assertEqual(call.call_args.kwargs["env"][mcode.DATA_ENV], "/new")

    def test_nested_explicit_alias_overrides_inherited_custom_account(self):
        """A management command must not update the parent's account when the alias changes."""
        parent = {mcode.DATA_ENV: "/a", "MAVIS_DATA_DIR": "/a"}
        for name in ("MAVIS_DATA_DIR", mcode.DATA_ENV):
            self.config.box.env.set = {name: "/b"}
            with (self.subTest(name=name), mock.patch.object(runtime, "inside_box", return_value=True),
                  mock.patch.object(mcode, "check_image"), mock.patch.dict(os.environ, parent, clear=True),
                  mock.patch.object(runtime.subprocess, "call", return_value=0) as call):
                runtime.host_main("mcode", ["logout"], runtime.LaunchOptions(env=[(name, "/b")]))
                env = call.call_args.kwargs["env"]
                self.assertEqual(env[mcode.DATA_ENV], "/b")
                self.assertNotIn("MAVIS_DATA_DIR", env)

    def test_missing_profile_argument_reaches_the_cli_without_accepting_an_empty_name(self):
        """MiniMax diagnoses missing arguments, but supplied names must be safe path components."""
        args = ["exec", "--profile"]
        with self.assertRaises(SystemExit) as status:
            runtime.runtime_main(["mcode", *args], runtime.PACKAGE_ROOT)
        self.assertEqual(status.exception.code, 3)
        self.assertEqual(self.guarded_argv(self.launch.call_args.args[2]), [mcode.BINARY, *args])
        for empty in (["--profile", ""], ["--profile="]):
            with self.subTest(empty=empty), self.assertRaisesRegex(AgentBoxError, "Invalid MiniMax Code profile"):
                mcode.workspace_environment(Path("/state"), empty, {})

    def test_invalid_profile_starts_no_workspace_resources(self):
        """A rejected launch has no consumer to release a box-scoped cluster."""
        self.config.box.k3s.enabled = True
        self.config.box.k3s.lifetime = "box"
        for args in (["mcode", "--profile", "../outside"], []):
            self.config.box.env.forward = [] if args else ["MINIMAX_PROFILE"]
            with (self.subTest(args=args), mock.patch.dict(os.environ, MINIMAX_PROFILE="../outside"),
                  mock.patch.object(runtime, "workspace_container_spec"),
                  mock.patch.object(runtime, "prepare_network") as network,
                  mock.patch.object(runtime, "prepare_k3s") as cluster):
                with self.assertRaisesRegex(AgentBoxError, "Invalid MiniMax Code profile"):
                    runtime.runtime_main(args, runtime.PACKAGE_ROOT)
                cluster.assert_not_called()
                network.assert_not_called()
                runtime.ensure_workspace_image.assert_not_called()
                self.launch.assert_not_called()

    def test_planning_failure_releases_only_the_new_box_cluster_start(self):
        """A previous persistent policy cannot strand a new sidecar or surrender its volume."""
        self.config.box.k3s.enabled = True
        self.config.box.k3s.lifetime = "box"
        self.config.box.k3s.persistent_data = False
        prior = Config()
        prior.box.k3s.enabled = True
        prior.box.k3s.lifetime = "persistent"
        state = runtime.workspace_runtime_state(self.workspace)
        runtime.k3s_state_dir(state).mkdir(parents=True, exist_ok=True)
        for case in ("started", "unreadable", "restarted", "replaced", "reused", "host", "box"):
            instance = ("cluster", "now")
            current = {"restarted": ("cluster", "later"), "replaced": ("new", "now")}.get(case, instance)
            owners = {"owners": {"host": {}}, "box": {"k3s": prior.box.k3s.to_dict()}} if case == "host" else None
            box = {"State": {"Status": "running"}} if case == "box" else None
            with (self.subTest(case=case), mock.patch.object(runtime, "prepare_network"),
                  mock.patch.object(runtime, "prepare_k3s",
                  return_value=None if case == "reused" else runtime.k3s.PreparedCluster(instance, False, True)),
                  mock.patch.object(runtime, "workspace_container_spec", side_effect=AgentBoxError("mount refused")),
                  mock.patch.object(runtime, "last_box_config", return_value=None if case == "unreadable" else prior),
                  mock.patch.object(runtime.host_k3s, "inherit"), mock.patch.object(runtime.host_k3s, "verify"),
                  mock.patch.object(runtime.host_k3s, "load", return_value=owners),
                  mock.patch.object(runtime, "existing_workspace_spec", return_value=None),
                  mock.patch.object(runtime, "inspect_workspace_container", return_value=box),
                  mock.patch.object(runtime.k3s, "running_instance", return_value=current),
                  mock.patch.object(runtime.k3s, "stop", return_value=False) as stop):
                with self.assertRaisesRegex(AgentBoxError, "mount refused"):
                    runtime.runtime_main(["mcode", "--help"], runtime.PACKAGE_ROOT)
                self.assertEqual(stop.call_count, int(case in ("started", "unreadable")))
                if stop.called:
                    self.assertTrue(stop.call_args.args[1].persistent_data)
                self.launch.assert_not_called()

    def test_corrupt_creation_policy_blocks_cluster_start_before_recreation(self):
        """A known box refusal must not leave the cluster running without a client."""
        self.config.box.k3s.enabled = True
        state = runtime.workspace_runtime_state(self.workspace)
        state.root.mkdir(parents=True, exist_ok=True)
        (state.root / "box-damaged.json").write_text("{")
        with (mock.patch.object(runtime, "inspect_workspace_container", return_value=None),
              mock.patch.object(runtime, "prepare_network"),
              mock.patch.object(runtime.k3s, "ensure") as start,
              mock.patch.object(runtime, "ensure_workspace_image") as image):
            for enabled in (True, False):
                self.config.box.k3s.enabled = enabled
                refresh = mock.Mock()
                with self.subTest(k3s=enabled), self.assertRaisesRegex(AgentBoxError, "unreadable"):
                    runtime.runtime_main(["mcode", "exec"], runtime.PACKAGE_ROOT, before_launch=refresh)
                refresh.assert_not_called()
        image.assert_not_called()
        start.assert_not_called()
        self.launch.assert_not_called()

    def test_custom_account_directory_survives_the_cli_whitespace_trim(self):
        """A trailing space can distinguish a mounted account from an unrelated sibling."""
        for name in (mcode.DATA_ENV, "MAVIS_DATA_DIR"):
            for value in ("/srv/account ", " relative account ", "/srv/ordinary"):
                selected = mcode.workspace_environment(Path("/state"), [], {name: value})
                self.assertEqual(Path(selected[mcode.DATA_ENV].strip()), Path.cwd() / value)

    def test_host_signal_status_survives_direct_and_supervised_launch(self):
        """Shell callers must see SIGTERM as 143 even through the cluster reservation runner."""
        with (tempfile.TemporaryDirectory() as directory,
              mock.patch.object(runtime, "inside_box", return_value=False),
              mock.patch.dict(os.environ, PATH=directory + ":" + os.environ["PATH"]),
              mock.patch.object(runtime.host_k3s, "local_podman")):
            cli = Path(directory) / "mcode"
            cli.write_text("#!/bin/sh\nkill -TERM $$\n")
            cli.chmod(0o755)
            for args in (["provider", "list"], ["exec"]):
                with self.subTest(args=args):
                    self.assertEqual(runtime.host_main("mcode", args, runtime.LaunchOptions(tmux=False)), 143)

    def test_pending_host_release_failure_cannot_replace_the_agent_result(self):
        """The launcher also releases a reservation after the runner has returned."""
        with (mock.patch.object(runtime, "inside_box", return_value=False),
              mock.patch.object(runtime.shutil, "which", return_value="/bin/mcode"),
              mock.patch.object(runtime.subprocess, "call", return_value=7),
              mock.patch.object(runtime.host_k3s, "reserve", return_value=(Path("/state"), "token")),
              mock.patch.object(runtime.host_k3s, "release", side_effect=OSError("owner write failed")),
              mock.patch.object(runtime, "warn") as warn):
            self.assertEqual(runtime.host_main("mcode", ["exec"], runtime.LaunchOptions(tmux=False)), 7)
        self.assertIn("owner write failed", warn.call_args.args[0])

    def test_host_browser_registration_requires_a_recorded_workspace(self):
        """A failed preparation must revoke only the affected browser command."""
        self.config.box.browser.enabled = self.config.host.personal_browser.enabled = True
        for failed in (0, 1):
            results = [None, None]
            results[failed] = OSError("cannot record path")
            with (mock.patch.object(runtime, "inside_box", return_value=False),
                  mock.patch.object(runtime.shutil, "which", return_value="/bin/mcode"),
                  mock.patch.object(runtime.browser, "prepare", side_effect=[["isolated"], ["personal"]]),
                  mock.patch.object(runtime.host_k3s, "reserve", return_value=None),
                  mock.patch.object(runtime.personal_browser, "prepare", return_value=({}, "fixture")),
                  mock.patch.object(runtime, "record_workspace_path", side_effect=results),
                  mock.patch.object(runtime.mcode_bridge, "command", return_value=["fixture"]) as command,
                  mock.patch.object(runtime.subprocess, "call", return_value=0)):
                runtime.host_main("mcode", ["exec"], runtime.LaunchOptions(tmux=False))
                expected = ({runtime.personal_browser.SERVER: ["personal"]} if failed == 0
                            else {runtime.BROWSER_MCP_SERVER_NAME: ["isolated"]})
                self.assertEqual(command.call_args.args[1], expected)

    def test_native_exec_preserves_python_settings_only_for_the_agent(self):
        """The host reservation runner must start even if the selected Python home is for a tool."""
        with tempfile.TemporaryDirectory() as directory:
            cli = Path(directory) / "mcode"
            cli.write_text("#!/bin/sh\n[ \"$PYTHONHOME\" = /tool-python ] && exit 42\nexit 1\n")
            cli.chmod(0o755)
            self.config.box.env.set = {"PYTHONHOME": "/tool-python"}
            with (mock.patch.object(runtime, "inside_box", return_value=False),
                  mock.patch.dict(os.environ, PATH=directory + ":" + os.environ["PATH"]),
                  mock.patch.object(runtime.host_k3s, "local_podman")):
                self.assertEqual(runtime.host_main("mcode", ["exec"], runtime.LaunchOptions(tmux=False)), 42)

    def test_nested_image_probe_ignores_parent_node_preloads(self):
        """A broken preload must not block a corrected nested launch or suggest an image rebuild."""
        with (tempfile.TemporaryDirectory() as directory,
              mock.patch.object(runtime, "inside_box", return_value=True),
              mock.patch.object(Path, "read_bytes", return_value=_mountinfo()),
              mock.patch.dict(os.environ, {"NODE_OPTIONS": "--require=/absent"})):
            cli = Path(directory) / "mcode"
            cli.write_text(f'#!/bin/sh\n[ -z "$NODE_OPTIONS" ] || exit 1\necho {mcode.IMAGE_VERSION}\n')
            cli.chmod(0o755)
            self.config.box.env.set = {"NODE_OPTIONS": ""}
            with mock.patch.object(mcode, "BINARY", str(cli)):
                self.assertEqual(runtime.host_main("mcode", ["--version"]), 0)

    def test_profile_cannot_escape_the_workspace(self):
        """Profile names become state directories before the CLI validates them."""
        for name in ("../outside", "/etc", "x/y", ".", "foo..bar", "CON", "a" * 65):
            with self.subTest(name=name), self.assertRaises(AgentBoxError):
                mcode.workspace_environment(Path("/state"), ["--profile=" + name], {})
        self.assertEqual(mcode.workspace_environment(Path("/state"), [], {"MINIMAX_PROFILE": "dev"})[mcode.DATA_ENV], "/state/dev")
        self.assertEqual(mcode.workspace_environment(Path("/state"), [], {"MAVIS_DATA_DIR": "/custom"})[mcode.DATA_ENV], "/custom")

    def test_relative_account_survives_a_nested_working_directory_change(self):
        """The nested process should use the selected directory even from a different cwd."""
        self.config.box.env.set = {"MAVIS_DATA_DIR": "./account"}
        with self.assertRaises(SystemExit):
            runtime.runtime_main(["mcode", "provider", "list"], runtime.PACKAGE_ROOT)
        parent = self.launch.call_args.args[4]
        expected = str(self.workspace.cwd / "account")
        self.assertEqual(parent[mcode.DATA_ENV], expected)
        self.config.box.env.set = {}
        nested = Workspace(self.workspace.host_root, self.workspace.cwd / "src")
        source = {mcode.DATA_ENV: parent[mcode.DATA_ENV]}
        with (mock.patch.object(runtime, "resolve_workspace", return_value=nested),
              mock.patch.object(runtime, "inside_box", return_value=True),
              mock.patch.dict(os.environ, source, clear=True), mock.patch.object(mcode, "check_image"),
              mock.patch.object(runtime.subprocess, "call", return_value=0) as call):
            runtime.host_main("mcode", ["provider", "list"])
        self.assertEqual(call.call_args.kwargs["cwd"], str(nested.cwd))
        self.assertEqual(call.call_args.kwargs["env"][mcode.DATA_ENV], expected)

    def test_missing_external_connection_is_rejected_before_native_executable_lookup(self):
        """Installing MiniMax cannot enable a missing provider connection."""
        with (mock.patch.object(runtime.shutil, "which", return_value=None),
              self.assertRaisesRegex(AgentBoxError, "missing or disabled") as host):
            runtime.host_main(None, [], api_provider="sample")
        with self.assertRaises(AgentBoxError) as box:
            runtime.runtime_main([], runtime.PACKAGE_ROOT, api_provider="sample")
        self.assertEqual(str(host.exception), str(box.exception))
        self.assertIn("sample", str(host.exception))

    def test_json_diagnostics_reach_a_terminal_without_an_unattachable_tmux_client(self):
        """Only mcode can diagnose misplaced JSON options, even at an interactive terminal."""
        with (mock.patch("sys.stdin.isatty", return_value=True), mock.patch("sys.stdout.isatty", return_value=True),
              mock.patch("sys.stderr.isatty", return_value=True), self.assertRaises(SystemExit)):
            runtime.runtime_main(["mcode", "--json"], runtime.PACKAGE_ROOT)
        self.assertFalse(self.launch.call_args.kwargs["tty"])
        self.assertEqual(self.guarded_argv(self.launch.call_args.args[2]), [mcode.BINARY, "--json"])

    def test_json_values_and_positional_prompts_do_not_disable_interactive_terminals(self):
        """An option value or quoted prompt cannot request machine-readable output."""
        for args in (["--model", "--json"], ["--", "--json"]):
            self.assertTrue(mcode.use_tty(args, stderr_terminal=True))

    def test_management_and_protocol_commands_are_direct(self):
        """Protocol stdout and login prompts must reach the original terminal."""
        for args in (["--version"], ["--profile", "dev", "acp"], ["provider", "list"],
                     ["exec", "review"], ["login", "--no-browser"], ["app-server"], ["--help"]):
            with self.subTest(args=args):
                self.assertFalse(runtime.host_interactive_invocation("mcode", args))
        for args in (["--session", "exec"], ["--", "login"], ["--model=exec"], ["--continue"]):
            with self.subTest(args=args):
                self.assertTrue(runtime.host_interactive_invocation("mcode", args))

    def test_bash_restores_directory_and_region_before_nested_account_selection(self):
        """Native Bash removes aliases even when a different named profile remains visible."""
        from agent_box.external_launch import BASELINE_ENV
        for key in (mcode.DATA_ENV, "MAVIS_DATA_DIR"):
            values = {key: "/parent account", "MAVIS_REGION": "cn", "MINIMAX_PROFILE": "other"}
            mcode.remember_account(values)
            stripped = {k: v for k, v in values.items() if k not in (key, "MAVIS_REGION")}
            for overlay in ({}, {mcode.DATA_ENV: "/explicit", "MAVIS_REGION": "en"}, {"MAVIS_DATA_DIR": "/alias"}):
                env = stripped | {mcode.BROKER: "local"} | overlay
                mcode.restore_account(env)
                self.assertEqual(env["MAVIS_REGION"], overlay.get("MAVIS_REGION", "cn"))
                self.assertEqual(mcode.account_environment(env, Path.cwd(), {}),
                                 {mcode.DATA_ENV: overlay.get(mcode.DATA_ENV, overlay.get("MAVIS_DATA_DIR", "/parent account"))})
                self.assertEqual(mcode.selects_native_profile(env, mcode.invocation(["--profile=child"])), not overlay)
            for extra in ({}, {mcode.BROKER: "local", BASELINE_ENV: "/baseline"}):
                env = stripped | extra
                mcode.restore_account(env)
                self.assertNotIn(mcode.DATA_ENV, env)
                self.assertNotIn("MAVIS_REGION", env)
            values[BASELINE_ENV] = "/baseline"
            mcode.remember_account(values)
            self.assertNotIn(mcode.SAVED_DATA, values)
            self.assertNotIn(mcode.SAVED_REGION, values)

    def test_api_baseline_restores_an_inherited_directory_for_host_and_box_children(self):
        """A named API launch replaces the account before Bash strips the directory aliases."""
        from agent_box import external_launch
        from test_mcode_workflow import connection

        self.config.agents.external_apis = connection()
        for alias in (mcode.DATA_ENV, "MAVIS_DATA_DIR"):
            with tempfile.TemporaryDirectory() as tmp:
                original = {alias: "/parent", "MAVIS_REGION": "cn", "HOME": str(paths.HOST_HOME)}
                _, env = external_launch.prepare(["mcode", "exec"], "fixture", "mcode", self.config, tmp, original)
                env[mcode.BROKER] = "local"
                for key in (mcode.DATA_ENV, "MAVIS_DATA_DIR", "MAVIS_REGION", "__MAVIS_RUNTIME_MANAGED"):
                    env.pop(key, None)
                explicit = external_launch.builtin_environment(env | {alias: "/fresh"})
                self.assertEqual(runtime.mcode_bridge.mcode_account.profile_directory(explicit, ["--profile=child"]),
                                 Path("/fresh"))
                self.assertNotIn(external_launch.API_ENV, explicit)
                for box in (False, True):
                    child = runtime.CONTAINER_MCODE_ROOT / "child" if box else paths.mcode_profile_home("child")
                    for args, overlay, expected in (([], {}, Path("/parent")), (["--profile=child"], {}, child),
                                                     (["--profile=child"], {alias: "/explicit"}, Path("/explicit"))):
                        with (self.subTest(alias=alias, box=box, args=args, overlay=overlay),
                              mock.patch.object(runtime, "inside_box", return_value=box),
                              mock.patch.object(mcode, "check_image"), mock.patch.object(mcode, "profiles_mounted", return_value=True),
                              mock.patch.object(runtime.shutil, "which", return_value="/bin/mcode"),
                              mock.patch.dict(os.environ, env, clear=True),
                              mock.patch.object(runtime.subprocess, "call", return_value=0) as call):
                            self.config.box.env.set = overlay
                            mcode.restore_account(os.environ)
                            runtime.host_main("mcode", [*args, "provider", "list"])
                            result = call.call_args.kwargs["env"]
                            self.assertEqual(runtime.mcode_bridge.mcode_account.profile_directory(result, args), expected)
                            self.assertEqual(result["MAVIS_REGION"], "cn")
                            self.assertNotIn(external_launch.API_ENV, result)

    def test_managed_host_child_honors_an_explicit_directory_with_profile(self):
        """The managed-child marker makes MiniMax ignore directory overrides with --profile."""
        with (mock.patch.object(runtime, "inside_box", return_value=False),
              mock.patch.object(runtime.shutil, "which", return_value="/bin/mcode"),
              mock.patch.dict(os.environ, {"__MAVIS_RUNTIME_MANAGED": "1", mcode.DATA_ENV: "/parent"}),
              mock.patch.object(runtime.subprocess, "call", return_value=0) as call):
            self.config.box.env.set = {mcode.DATA_ENV: "/selected"}
            runtime.host_main("mcode", ["--profile", "work", "provider", "list"])
            env = call.call_args.kwargs["env"]
            self.assertNotIn("__MAVIS_RUNTIME_MANAGED", env.keys())
            self.assertEqual(env[mcode.DATA_ENV], "/selected")

    def test_host_children_and_observers_share_the_selected_profile_without_argv(self):
        """Managed roles, quota checks and Herdr must follow the CLI's profile selection."""
        account = runtime.mcode_bridge.mcode_account
        with (mock.patch.object(runtime, "inside_box", return_value=False),
              mock.patch.object(runtime.shutil, "which", return_value="/bin/mcode"),
              mock.patch.dict(os.environ, {"HOME": str(paths.HOST_HOME), "MINIMAX_PROFILE": "prior"}),
              mock.patch.object(runtime.subprocess, "call", return_value=0) as call):
            for name in ("MINIMAX_DATA_DIR", "MAVIS_DATA_DIR", "__MAVIS_RUNTIME_MANAGED"):
                os.environ.pop(name, None)
            managed = {"__MAVIS_RUNTIME_MANAGED": "1", "MAVIS_DATA_DIR": "/parent", "MINIMAX_DATA_DIR": "/parent"}
            for desktop in (False, 123):
                for inherited, args, expected in (({}, ["--profile=work"], paths.mcode_profile_home("work")),
                                                   (managed, ["--profile", "work"], paths.mcode_profile_home("work")),
                                                   (managed, [], Path("/parent")),
                                                   ({}, ["app-server", "--data-dir=/selected"], Path("/selected"))):
                    with (self.subTest(args=args, desktop=desktop), mock.patch.dict(os.environ, inherited),
                          mock.patch.object(runtime, "desktop_launch", return_value=desktop)):
                        runtime.host_main("mcode", args, runtime.LaunchOptions(tmux=False))
                        env = call.call_args.kwargs["env"]
                        self.assertEqual(account.profile_directory(env, args), expected)
                        with mock.patch.dict(os.environ, env, clear=True):
                            self.assertEqual(account.profile_directory(account.configured_environment(self.config)), expected)

    def test_host_uses_native_home_and_preserves_exit_status(self):
        """Host account selection belongs to the installed CLI even with a workspace default."""
        with (mock.patch.object(runtime, "inside_box", return_value=False),
              mock.patch.object(runtime.shutil, "which", return_value="/bin/mcode"),
              mock.patch.dict(os.environ, MINIMAX_DATA_DIR="/native"),
              mock.patch.object(runtime.subprocess, "call", return_value=7) as call):
            self.assertEqual(runtime.host_main(None, ["provider", "list"]), 7)
        self.assertEqual(self.guarded_argv(call.call_args.args[0]), ["/bin/mcode", "provider", "list"])
        self.assertEqual(call.call_args.kwargs["env"][mcode.DATA_ENV], "/native")

    def test_host_protocol_servers_reserve_managed_k3s_without_taking_over_stdio(self):
        """An ACP or app-server tool must not silently use the operator's ambient cluster."""
        self.config.box.k3s.enabled = True
        owner = (Path("/managed"), "session")
        for args in (["--profile", "dev", "acp"], ["acp", "--system-prompt", "login"],
                     ["app-server", "--stdio"], ["app-server", "--workspace", "daemon", "--foreground"]):
            with (self.subTest(args=args), mock.patch.object(runtime, "inside_box", return_value=False),
                  mock.patch.dict(os.environ, KUBECONFIG="/ambient"),
                  mock.patch.object(runtime.shutil, "which", return_value="/bin/mcode"),
                  mock.patch.object(runtime.host_k3s, "check_launch"),
                  mock.patch.object(runtime.host_k3s, "reserve", return_value=owner) as reserve,
                  mock.patch.object(runtime.host_k3s, "release") as release,
                  mock.patch.object(runtime, "tmux_enabled", return_value=True),
                  mock.patch.object(runtime.subprocess, "call", return_value=7) as call):
                self.assertEqual(runtime.host_main("mcode", args), 7)
                reserve.assert_called_once()
                release.assert_called_once_with(*owner, pending=True)
                self.assertIn("--direct", call.call_args.args[0])
                self.assertEqual(self.guarded_argv(call.call_args.args[0]), ["/bin/mcode", *args])
                self.assertEqual(call.call_args.kwargs["env"]["KUBECONFIG"],
                                 str(runtime.k3s.kubeconfig_path(owner[0] / "k3s")))
                reserve.side_effect = AgentBoxError("managed API unavailable")
                with self.assertRaisesRegex(AgentBoxError, "API unavailable"):
                    runtime.host_main("mcode", args)
                call.assert_called_once()

    def test_server_management_and_help_do_not_start_clusters(self):
        """Login, help and daemon controls do not run local agent tools in the invoking process."""
        for args in (["acp", "--help"], ["acp", "--profile", "dev", "login"],
                     ["app-server", "proxy"], ["app-server", "daemon", "status"]):
            with self.subTest(args=args):
                self.assertFalse(runtime.host_interactive_invocation("mcode", args, batch=True))

    def test_nested_host_rejects_explicit_k3s_conflicts_in_both_directions(self):
        """A nested --host runs in the admitted box and cannot change its cluster policy."""
        self.enterContext(mock.patch.object(mcode, "profiles_mounted", return_value=True))
        for enabled in (True, False):
            self.config.box.k3s.enabled = enabled
            state = runtime.workspace_runtime_state(self.workspace)
            snapshot = runtime.session_runtime(self.config, runtime_state=state)
            source = {"AGENT_BOX_RUNTIME_CONFIG": str(snapshot), runtime.host_k3s.ENV: "outer",
                      runtime.host_k3s.CHILD_ENV: "outer", "KUBECONFIG": "/wrong"}
            with (self.subTest(enabled=enabled), mock.patch.object(runtime, "inside_box", return_value=True),
                  mock.patch.dict(os.environ, source, clear=True), mock.patch.object(mcode, "check_image"),
                  mock.patch.object(runtime.shutil, "which", side_effect=lambda name: name),
                  mock.patch.object(runtime, "tmux_enabled", return_value=False),
                  mock.patch.object(runtime, "launch_config", return_value=runtime.runtime_config_base()),
                  mock.patch.object(runtime.subprocess, "call", return_value=0) as call,
                  mock.patch.object(runtime.host_k3s, "reserve", return_value=None) as reserve):
                for agent, args in (("mcode", ["exec", "prompt"]), ("codex", ["exec", "prompt"]), ("claude", ["-p", "prompt"])):
                    with self.subTest(agent=agent):
                        call.reset_mock()
                        with self.assertRaisesRegex(AgentBoxError, "explicit k3s choice"):
                            runtime.host_main(agent, args, runtime.LaunchOptions(overrides={"k3s": not enabled}))
                        call.assert_not_called()
                        runtime.host_main(agent, args, runtime.LaunchOptions(overrides={"k3s": enabled}))
                        call.assert_called_once()
                        reserve.assert_not_called()
                        env = call.call_args.kwargs["env"]
                        self.assertNotIn(runtime.host_k3s.ENV, env)
                        self.assertNotIn(runtime.host_k3s.CHILD_ENV, env)
                        self.assertEqual(env["KUBECONFIG"], str(runtime.kubeconfigs.CONTAINER_K3S_KUBECONFIG) if enabled else "/wrong")

    def test_nested_resume_and_batch_use_the_box_cluster_without_host_ownership(self):
        """Inside a workspace the existing box owns its sidecar and already has a kubeconfig."""
        self.enterContext(mock.patch.object(mcode, "profiles_mounted", return_value=True))
        self.config.box.k3s.enabled = True
        source = {"KUBECONFIG": "/box/k3s.yaml"}
        for args in (["--profile", "work", "--continue"], ["exec", "prompt"], ["acp"], ["app-server", "--stdio"]):
            with (self.subTest(args=args), mock.patch.object(runtime, "inside_box", return_value=True), mock.patch.object(mcode, "check_image"),
                  mock.patch.object(runtime.shutil, "which", side_effect=lambda name: name),
                  mock.patch.dict(os.environ, source, clear=True),
                  mock.patch.object(runtime.host_k3s, "reserve", return_value=None) as reserve,
                  mock.patch.object(runtime, "tmux_enabled", return_value=False),
                  mock.patch.object(runtime.subprocess, "call", return_value=0) as call):
                runtime.host_main("mcode", args)
                reserve.assert_not_called()
                self.assertEqual(self.guarded_argv(call.call_args.args[0]), [mcode.BINARY, *args])
                self.assertEqual(call.call_args.kwargs["env"]["KUBECONFIG"], source["KUBECONFIG"])
                self.assertNotIn(runtime.host_k3s.ENV, call.call_args.kwargs["env"])

    def test_box_shell_host_launch_reuses_profile_and_rejects_self_update(self):
        """An in-box --host launch must find the same persistent account after a restart."""
        self.enterContext(mock.patch.object(mcode, "profiles_mounted", return_value=True))
        with (mock.patch.object(runtime, "inside_box", return_value=True), mock.patch.object(mcode, "check_image"),
              mock.patch.object(runtime.shutil, "which", side_effect=lambda name: name),
              mock.patch.dict(os.environ, {"AGENT_BOX_MCODE_ROOT": "/project"}, clear=True),
              mock.patch.object(runtime.subprocess, "call", return_value=0) as call):
            runtime.host_main("mcode", ["--profile", "demo", "provider", "list"])
            self.assertEqual(self.guarded_argv(call.call_args.args[0]), [mcode.BINARY, "--profile", "demo", "provider", "list"])
            self.assertEqual(call.call_args.kwargs["env"][mcode.DATA_ENV], str(runtime.CONTAINER_MCODE_ROOT / "demo"))
            with self.assertRaisesRegex(AgentBoxError, "agent-box build"):
                runtime.host_main("mcode", ["update"])
            call.assert_called_once()

    def test_nested_sessions_reuse_only_the_whole_parent_notification_grant(self):
        """A nested launch can downgrade only the grant it inherited from the box."""
        notify = runtime.notify_module
        parent = fixture_route(container=True)
        nested = fixture_route(container=True, inherited=True)
        token, socket = parent
        bot = self.config.host.notifications
        bot.enabled, bot.telegram_token, bot.telegram_chat_id = True, "fixture-token", "fixture-chat"
        directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        runtime.sync_tracker_runtime(self.config, directory, policy=True, container=True)
        snapshot = directory / "config.json"
        self.assertNotIn("fixture-", snapshot.read_text())
        with (mock.patch.object(runtime, "launch_config", self.real_launch_config),
              mock.patch("agent_box.project_config.load", return_value={}),
              mock.patch.object(runtime, "inside_box", return_value=True),
              mock.patch.object(mcode, "check_image"), mock.patch.object(mcode, "profiles_mounted", return_value=True),
              mock.patch.object(runtime, "tmux_enabled", return_value=False),
              mock.patch.object(runtime.shutil, "which", side_effect=lambda name: name),
              mock.patch.object(runtime.subprocess, "call", return_value=0) as call):
            for agent in ("claude", "codex", "mcode"):
                batch = ["-p", "prompt"] if agent == "claude" else ["exec", "prompt"]
                for inherited, flags, args, expected in (
                        (parent, [], [], nested),
                        (parent, [], batch, nested),
                        (parent, ["--env", socket + "=other"], [], nested),
                        (nested, ["--env", token + "=" + parent[token]], [], nested),
                        (parent | {notify.NOTIFY_OFF_ENV: "1"}, [], [], {}),
                        (parent, ["--no-notify", "--env", notify.NOTIFY_OFF_ENV + "="], [], {}),
                        (parent, ["--env", notify.NOTIFY_OFF_ENV + "=1"], [], {}),
                        ({token: parent[token]}, ["--env", socket + "=other"], [], {}),
                        ({}, ["--env", token + "=other", "--env", socket + "=other"], [], {}),
                        (parent, [], ["--version"], {})):
                    source = dict(inherited, AGENT_BOX_RUNTIME_CONFIG=str(snapshot))
                    with self.subTest(agent=agent, flags=flags, args=args), mock.patch.dict(os.environ, source, clear=True):
                        options, _ = launch_options.parse([*flags, agent])
                        runtime.host_main(agent, args, options)
                        command = call.call_args.args[0]
                        env = call.call_args.kwargs["env"]
                        self.assertNotIn("fixture-", str(command))
                        self.assertEqual({k: env[k] for k in parent if k in env}, expected)
                        self.assertTrue(set(notify.BOT_KEYS).isdisjoint(env))
                        if agent == "mcode" and args != ["--version"]:
                            bridge = runtime.mcode_bridge
                            start = command.index("_mcode-start")
                            with (mock.patch.dict(os.environ, env, clear=True),
                                  mock.patch("sys.stdin.isatty", return_value=True),
                                  mock.patch("sys.stdout.isatty", return_value=True),
                                  mock.patch.object(bridge, "selected_directory", return_value=directory / "profile"),
                                  mock.patch.object(bridge, "scout_models", return_value=None),
                                  mock.patch.object(bridge, "registrations",
                                                    side_effect=SystemExit("registration intercepted")) as register,
                                  self.assertRaisesRegex(SystemExit, "registration intercepted")):
                                bridge.start(command[start + 1], command[start + 2:])
                            events = ("Stop",) if args == batch else ("Stop", "PermissionRequest", "UserPromptSubmit")
                            self.assertEqual(register.call_args.args[2], events if expected else ())

    def test_box_information_commands_do_not_receive_notification_credentials(self):
        """Only sessions can deliver events, even when a usable bot is configured."""
        bot = self.config.host.notifications
        bot.enabled, bot.telegram_token, bot.telegram_chat_id = True, "fixture-token", "fixture-chat"
        for agent in ("claude", "codex", "mcode"):
            for args in (["--version"], ["--help"], ["auth", "login"] if agent == "claude" else ["login"]):
                with self.subTest(agent=agent, args=args), mock.patch.object(runtime, "tmux_enabled", return_value=False):
                    with self.assertRaises(SystemExit):
                        runtime.runtime_main([agent, *args], runtime.PACKAGE_ROOT)
                    _, _, command, flags, env = self.launch.call_args.args
                    self.assertTrue(set(runtime.notify_module.BOT_KEYS).isdisjoint(env))
                    self.assertTrue(set(runtime.notify_module.BOT_KEYS).isdisjoint(flags))
                    self.assertNotIn("fixture-", str((command, flags)))

    def test_nested_notification_keys_cannot_bypass_opt_out_or_reach_information_commands(self):
        """A parent client or literal session setting can carry another client's bot credentials."""
        bot = self.config.host.notifications
        bot.enabled = True
        bot.telegram_token, bot.telegram_chat_id = "configured-token", "configured-chat"
        keys = runtime.notify_module.PRIVATE_KEYS
        self.config.box.env.forward = list(keys)
        self.config.box.env.set[keys[0]] = "literal"
        for args in (["--version"], ["--help"], ["login"], ["exec", "prompt"]):
            source = dict.fromkeys(keys, "inherited")
            if args[0] == "exec":
                source[runtime.notify_module.NOTIFY_OFF_ENV] = "1"
            with (self.subTest(args=args), mock.patch.dict(os.environ, source),
                  mock.patch.object(runtime, "tmux_enabled", return_value=False)):
                with (mock.patch.object(runtime.shutil, "which", return_value="/bin/mcode"),
                      mock.patch.object(runtime.subprocess, "call", return_value=0) as call):
                    runtime.host_main("mcode", args)
                self.assertTrue(set(keys).isdisjoint(call.call_args.kwargs["env"]))
                with self.assertRaises(SystemExit):
                    runtime.runtime_main(["mcode", *args], runtime.PACKAGE_ROOT)
                _, _, command, flags, env = self.launch.call_args.args
                self.assertTrue(set(keys).isdisjoint(env))
                self.assertTrue(set(keys).isdisjoint(item.partition("=")[0] for item in flags))
                self.assertFalse(self.launch.call_args.kwargs.get("pane_env"))
                if args[0].startswith("--"):
                    self.assertNotIn("_mcode-start", command)

    def test_session_can_clear_inherited_notification_opt_out_but_not_override_no_notify(self):
        """The same session flags must select the same observer and credentials on host and in a box."""
        bot = self.config.host.notifications
        bot.enabled = True
        bot.telegram_token, bot.telegram_chat_id = "configured-token", "configured-chat"
        off = runtime.notify_module.NOTIFY_OFF_ENV
        clear = ["--env", f"{off}="]
        for inherited, flags, expected in (("1", [], False), ("1", clear, True),
                                            ("1", ["--no-notify", *clear], False),
                                            ("", ["--env", f"{off}=1"], False)):
            options, args = launch_options.parse([*flags, "mcode", "exec", "prompt"])
            with (self.subTest(inherited=inherited, flags=flags), mock.patch.dict(os.environ, {off: inherited}),
                  mock.patch.object(runtime, "launch_config", self.real_launch_config),
                  mock.patch.object(runtime, "runtime_config_base", return_value=self.config),
                  mock.patch("agent_box.project_config.load", return_value={}),
                  mock.patch.object(runtime, "tmux_enabled", return_value=False)):
                with (mock.patch.object(runtime.shutil, "which", return_value="/bin/mcode"),
                      mock.patch.object(runtime.subprocess, "call", return_value=0) as call):
                    runtime.host_main(args[0], args[1:], options)
                with self.assertRaises(SystemExit):
                    runtime.runtime_main(args, runtime.PACKAGE_ROOT, options)
                box = planned_notification_launch(self.launch.call_args)
                _, _, command, _, env = box.args
                for container, argv, environment in (
                    (False, call.call_args.args[0], call.call_args.kwargs["env"]), (True, command, env),
                ):
                    observer = json.loads(argv[argv.index("_mcode-start") + 1])
                    self.assertEqual(observer["notifications"], expected)
                    route = fixture_route(container=container)
                    self.assertEqual({key: environment[key] for key in route if key in environment},
                                     route if expected else {})
                    self.assertTrue(set(runtime.notify_module.BOT_KEYS).isdisjoint(environment))

    def test_existing_agents_keep_notification_choices_private_per_pane(self):
        """A Claude or Codex pane must neither seed tmux with a token nor inherit another pane's decision."""
        bot = self.config.host.notifications
        bot.enabled = True
        bot.telegram_token, bot.telegram_chat_id = "sensitive-token", "sensitive-chat"
        off = runtime.notify_module.NOTIFY_OFF_ENV
        for agent in ("codex", "claude"):
            for pane in (False, True):
                for inherited, explicit, expected in (("1", None, False), ("1", "", True), ("", "1", False)):
                    self.config.box.env.set = {} if explicit is None else {off: explicit}
                    with (self.subTest(agent=agent, pane=pane, explicit=explicit),
                          mock.patch.dict(os.environ, {off: inherited, **dict.fromkeys(runtime.notify_module.BOT_KEYS, "old")}),
                          mock.patch.object(runtime, "announce_existing_sessions"),
                          mock.patch.object(runtime.TmuxSession, "finish", return_value=0),
                          mock.patch.object(runtime, "tmux_enabled", return_value=pane),
                          self.assertRaises(SystemExit)):
                        runtime.runtime_main([agent], runtime.PACKAGE_ROOT)
                    plan = planned_notification_launch(self.launch.call_args)
                    _, _, command, flags, env = plan.args
                    self.assertNotIn("sensitive-", str((command, flags, env, plan.kwargs)))
                    if pane:
                        self.assertTrue(set(flags).isdisjoint(runtime.notify_module.PRIVATE_KEYS))
                        handoff = plan.kwargs.get("pane_env")
                        sent = handoff[2] if handoff else {}
                    else:
                        sent = {key: env[key] for key in flags if "=" not in key}
                    for key, value in fixture_route(container=True).items():
                        self.assertEqual(sent.get(key), value if expected else None)

    def test_explicit_notify_clears_inherited_suppression_for_one_launch_across_agents(self):
        """The observer, local hooks and private pane handoff must agree on a launch override."""
        bot = self.config.host.notifications
        bot.enabled = True
        bot.telegram_token, bot.telegram_chat_id = "fixture-token", "fixture-chat"
        off = runtime.notify_module.NOTIFY_OFF_ENV
        self.config.box.env.forward = [off]
        with (mock.patch.dict(os.environ, {off: "1"}),
              mock.patch.object(runtime, "launch_config", self.real_launch_config),
              mock.patch.object(runtime, "runtime_config_base", return_value=self.config),
              mock.patch("agent_box.project_config.load", return_value={}),
              mock.patch.object(runtime, "announce_existing_sessions"),
              mock.patch.object(runtime.TmuxSession, "finish", return_value=0)):
            for agent in ("claude", "codex", "mcode"):
                options, args = launch_options.parse(["--notify", agent])
                with (self.subTest(agent=agent, mode="host"),
                      mock.patch.object(runtime, "tmux_enabled", return_value=False),
                      mock.patch.object(runtime.shutil, "which", return_value="/bin/" + agent),
                      mock.patch.object(runtime.subprocess, "call", return_value=0) as call):
                    runtime.host_main(agent, [], options)
                    host = call.call_args.kwargs["env"]
                    self.assertFalse(host.get(off))
                    for key, value in fixture_route().items():
                        self.assertEqual(host[key], value)
                    self.assertTrue(set(runtime.notify_module.BOT_KEYS).isdisjoint(host))
                for pane in (False, True):
                    with (self.subTest(agent=agent, pane=pane),
                          mock.patch.object(runtime, "tmux_enabled", return_value=pane)):
                        with self.assertRaises(SystemExit):
                            runtime.runtime_main(args, runtime.PACKAGE_ROOT, options)
                        plan = planned_notification_launch(self.launch.call_args)
                        _, _, command, flags, env = plan.args
                        sent = {}
                        for item in flags:
                            name, sep, value = item.partition("=")
                            sent[name] = value if sep else env[name]
                        if handoff := plan.kwargs.get("pane_env"):
                            sent.update(handoff[2])
                        self.assertFalse(sent.get(off))
                        self.assertTrue(set(runtime.notify_module.BOT_KEYS).isdisjoint(sent))
                        for name, value in fixture_route(container=True).items():
                            self.assertEqual(sent.get(name), value)
                            self.assertNotIn(value, str((command, flags)))
                            if pane:
                                self.assertNotIn(name, flags)
                        if agent == "mcode":
                            self.assertTrue(json.loads(command[command.index("_mcode-start") + 1])["notifications"])
            self.assertEqual(os.environ[off], "1")
            credentials, proxy = runtime.session_notifications(runtime.launch_config(), "mcode", [])
            self.assertFalse(credentials)
            self.assertEqual(proxy, "")

    def test_notification_routes_are_scoped_to_the_observer_launch(self):
        """Send the event route to the observer without seeding tmux or a login command."""
        bot = self.config.host.notifications
        bot.telegram_token, bot.telegram_chat_id = "sensitive-token", "sensitive-chat"
        for pane in (False, True):
            for args, enabled, expected in ((["exec", "prompt"], True, True), (["login"], True, False),
                                            ([], True, True), ([], False, False)):
                bot.enabled = enabled
                with (self.subTest(args=args, enabled=enabled, pane=pane),
                      mock.patch.object(runtime, "announce_existing_sessions"),
                      mock.patch.object(runtime.TmuxSession, "finish", return_value=0),
                      mock.patch.object(runtime, "tmux_enabled", return_value=pane and not args),
                      self.assertRaises(SystemExit)):
                    runtime.runtime_main(["mcode", *args], runtime.PACKAGE_ROOT)
                plan = planned_notification_launch(self.launch.call_args)
                _, _, command, flags, env = plan.args
                self.assertNotIn("sensitive-", str((command, flags, env, plan.kwargs)))
                self.assertEqual(json.loads(command[command.index("_mcode-start") + 1])["notifications"], expected)
                if pane and not args:
                    self.assertTrue(set(flags).isdisjoint(runtime.notify_module.PRIVATE_KEYS))
                    sent = plan.kwargs["pane_env"][2]
                else:
                    sent = {key: env[key] for key in flags if "=" not in key}
                for key, value in fixture_route(container=True).items():
                    self.assertEqual(sent.get(key), value if expected else None)

    def test_provider_key_opt_in_does_not_grant_minimax_anthropic_credentials(self):
        """A new launch agent should inherit network access without inheriting provider secrets."""
        self.config.agents.host_env.api_keys = True
        keys = {"ANTHROPIC_AUTH_TOKEN": "fixture-token", "ANTHROPIC_API_KEY": "fixture-key"}
        transport = {"HTTPS_PROXY": "http://proxy.invalid", "NODE_EXTRA_CA_CERTS": "/ca.pem"}
        with (mock.patch.dict(os.environ, keys | transport),
              mock.patch.object(runtime, "announce_existing_sessions"),
              mock.patch.object(runtime.TmuxSession, "finish", return_value=0)):
            for agent in ("claude", "codex"):
                flags, _ = runtime.invocation_env(self.config, agent)
                self.assertTrue(keys.keys() <= set(flags))
            for pane in (False, True):
                for explicit in (False, True):
                    self.config.box.env.forward = ["ANTHROPIC_API_KEY"] if explicit else []
                    with (self.subTest(pane=pane, explicit=explicit),
                          mock.patch.object(runtime, "tmux_enabled", return_value=pane)):
                        with self.assertRaises(SystemExit):
                            runtime.runtime_main(["mcode"], runtime.PACKAGE_ROOT)
                        _, _, command, flags, environment = self.launch.call_args.args
                        self.assertFalse(any(secret in str((command, flags)) for secret in keys.values()))
                        received = {name: environment[name] for name in flags if "=" not in name}
                        if pane:
                            self.assertFalse(received.keys() & keys.keys())
                            received = self.launch.call_args.kwargs["pane_env"][2]
                        self.assertEqual(received.keys() & keys.keys(), set(self.config.box.env.forward))
                        self.assertTrue(transport.items() <= received.items())

    def test_reused_box_uses_current_proxy_and_bypass_only_when_forwarding(self):
        """A box must not pin proxy credentials or bypass rules from its first launch."""
        with self.assertRaises(SystemExit):
            runtime.runtime_main(["mcode"], runtime.PACKAGE_ROOT)
        spec = self.launch.call_args.args[0]
        spec.creation_config._box_policy = runtime.workspace_box_policy(spec)
        transport = {name: ("local.invalid" if name.lower() == "no_proxy" else "http://fixture.invalid")
                     for name in (*runtime.AGENT_PROXY_VARIABLES, "ALL_PROXY", "all_proxy")}
        with (mock.patch.dict(os.environ, transport),
              mock.patch.object(runtime, "existing_workspace_spec", return_value=spec),
              mock.patch.object(runtime, "announce_existing_sessions"),
              mock.patch.object(runtime.TmuxSession, "finish", return_value=0)):
            for pane in (False, True):
                for enabled in (True, False):
                    self.config.agents.host_env.transport = enabled
                    with (self.subTest(pane=pane, enabled=enabled),
                          mock.patch.object(runtime, "tmux_enabled", return_value=pane)):
                        with self.assertRaises(SystemExit):
                            runtime.runtime_main(["mcode"], runtime.PACKAGE_ROOT)
                        joined, _, command, flags, environment = self.launch.call_args.args
                        self.assertEqual(joined, spec)
                        self.assertNotIn("fixture.invalid", str((command, flags)))
                        received = {name: environment[name] for name in flags if name in transport}
                        if pane:
                            self.assertFalse(received)
                            received = self.launch.call_args.kwargs["pane_env"][2]
                        self.assertEqual({k: received[k] for k in received.keys() & transport.keys()},
                                         transport if enabled else {})
        self.assertIn("--http-proxy=false", spec.create_argv)

    def test_pane_drops_credentials_from_the_first_tmux_client(self):
        """A shell may seed tmux with arbitrary API keys, including ones unknown to agent-box."""
        with (mock.patch("sys.stdin.isatty", return_value=True), mock.patch("sys.stdout.isatty", return_value=True),
              mock.patch.object(runtime, "announce_existing_sessions"),
              mock.patch.object(runtime.TmuxSession, "finish", return_value=0)):
            for selected in (False, True):
                self.config.box.env.set = {"MCODE_PROVIDER_API_KEY": "current"} if selected else {}
                with self.subTest(selected=selected), self.assertRaises(SystemExit):
                    runtime.runtime_main(["mcode"], runtime.PACKAGE_ROOT)
                _, _, command, flags, _ = self.launch.call_args.args
                self.assertIs(self.launch.call_args.kwargs["image_probe"], mcode.check_image)
                self.assertNotIn("MCODE_PROVIDER_API_KEY", flags)
                path, _, values = self.launch.call_args.kwargs["pane_env"]
                runtime.write_session_environment(path, {"HOME": "/box"} | values)
                runner = command.index(str(runtime.CONTAINER_LAUNCHER_ROOT / "agent_box/host_session.py"))
                command[command.index(str(paths.CONTAINER_LAUNCH_ENV / path.name))] = str(path)
                args = command[runner + 1:command.index(runtime.BOX_HELPER[0], runner + 1)]
                output = subprocess.check_output([
                    sys.executable, str(runtime.HOST_SESSION_RUNNER), *args, sys.executable,
                    "-c", "import json, os; print(json.dumps(dict(os.environ)))",
                ], env={"MCODE_PROVIDER_API_KEY": "stale", "CUSTOM_KEY": "other", "TMUX": "pane"})
                received = json.loads(output)
                self.assertEqual(received.get("MCODE_PROVIDER_API_KEY"), "current" if selected else None)
                self.assertNotIn("CUSTOM_KEY", received)
                self.assertEqual(received["HOME"], "/box")
                self.assertEqual(received["TMUX"], "pane")
                self.assertIn("AGENT_BOX_RUNTIME_CONFIG", received)
                self.assertFalse(path.exists())

    def test_only_plain_release_versions_can_establish_compatibility(self):
        """A banner, prefix or prerelease can hide a different CLI contract."""
        for value in ("", "0.8", "0.8.8.1", "v0.8.9", "0.8.9\n0.7.1", "0.8.10+build",
                      "0.8.09", "0.8.-1", "0.8.９", "0.8." + "9" * 5000):
            with self.subTest(value=value[:30]):
                self.assertEqual(mcode.version_status(value), "malformed")

    def test_nested_launch_rejects_missing_or_stale_workspace_binary(self):
        """Installing a host CLI cannot repair the executable in an already running box."""
        with (tempfile.TemporaryDirectory() as directory,
              mock.patch.object(runtime, "inside_box", return_value=True),
              mock.patch.object(Path, "read_bytes", return_value=_mountinfo()),
              mock.patch.dict(os.environ, {}, clear=True),
              mock.patch.object(runtime.subprocess, "call", return_value=0) as call):
            cli = Path(directory) / "mcode"
            with mock.patch.object(mcode, "BINARY", str(cli)):
                for version in (None, "0.8.5", mcode.IMAGE_VERSION):
                    if version:
                        cli.write_text(f"#!/bin/sh\necho {version}\n")
                        cli.chmod(0o755)
                    if version == mcode.IMAGE_VERSION:
                        runtime.host_main("mcode", ["--version"])
                        call.assert_called_once()
                    else:
                        with self.assertRaisesRegex(AgentBoxError, "agent-box build.*agent-box stop"):
                            runtime.host_main("mcode", ["--version"])
                        call.assert_not_called()

    def doctor_mcode_report(self, directory, *mounts):
        """Run the doctor's MiniMax section against disposable mount and CLI fixtures."""
        lines = runtime.DOCTOR_SCRIPT.splitlines()
        start = next(i for i, line in enumerate(lines) if '"codex:"' in line) + 1
        end = next(i for i, line in enumerate(lines) if '"mcode:"' in line)
        mountinfo = directory / "mountinfo"
        mountinfo.write_bytes(_mountinfo(*mounts))
        probe = ("\n".join(lines[start:end + 1])
                 .replace(shlex.quote(str(runtime.CONTAINER_LAUNCHER_ROOT)),
                          shlex.quote(str(runtime.PACKAGE_ROOT.parent)))
                 .replace("mcode.check_local_image_mounts()",
                          f"mcode.check_local_image_mounts(mcode.Path({str(mountinfo)!r}))")
                 .replace("version, _ = probe_image()", 'mcode.BINARY = "./mcode"\n    version, _ = probe_image()'))
        return subprocess.check_output(["bash", "-c", probe], cwd=directory, text=True,
                                       env={"NODE_OPTIONS": "--require=/missing.cjs"})

    def test_doctor_checks_the_image_independently_of_project_preloads(self):
        """A missing project preload must not trigger a rebuild of a healthy image."""
        with tempfile.TemporaryDirectory() as directory:
            for version, problem in _image_versions(Path(directory)):
                with self.subTest(version=version, problem=problem):
                    report = self.doctor_mcode_report(Path(directory), "/project")
                    if problem:
                        self.assertIn(problem, report)
                        self.assertIn("0.8.8", report)
                        self.assertIn("agent-box build", report)
                    else:
                        self.assertEqual(report.split(), ["mcode:", version])

    def test_doctor_blocks_overlaid_mcode_before_the_version_probe(self):
        """An overlaid runtime can print the expected version and still be unsafe to run."""
        with tempfile.TemporaryDirectory() as temp:
            directory = Path(temp)
            cli = directory / "mcode"
            cli.write_text(f'#!/bin/sh\nprintf "%s\\n" "$*" > called\necho {mcode.IMAGE_VERSION}\n')
            cli.chmod(0o755)
            called = directory / "called"

            blocked = self.doctor_mcode_report(directory, "/project", "/opt")
            self.assertFalse(called.exists())
            self.assertIn("blocked (Mount at /opt overlaps the bundled MiniMax Code runtime.", blocked)
            self.assertNotIn("agent-box build", blocked)

            clean = self.doctor_mcode_report(directory, "/project")
            self.assertEqual(called.read_text(), "--version\n")
            self.assertEqual(clean.split(), ["mcode:", mcode.IMAGE_VERSION])

    def test_local_image_probe_is_clean_from_the_first_process(self):
        """A clean inner version command cannot undo a preload in the outer shell."""
        probe = subprocess.CompletedProcess([], 0, b"PATH=/bin\0\0" b"0.8.8\n")
        with mock.patch.object(runtime, "inside_box", return_value=False), \
                mock.patch.dict(os.environ, LD_PRELOAD="/untrusted", NODE_OPTIONS="--require=untrusted"), \
                mock.patch.object(subprocess, "run", return_value=probe) as run:
            mcode.check_image()
            self.assertEqual(run.call_args.kwargs["env"], {"PATH": os.defpath})

    def test_image_version_output_cannot_add_a_pane_environment_variable(self):
        """Even a valid first line must not let the CLI forge the launcher baseline."""
        probe = subprocess.CompletedProcess([], 0, b"BASE=kept\0\0" b"0.8.10\0EXTRA=bad\0")
        with (mock.patch.object(subprocess, "run", return_value=probe),
              self.assertRaisesRegex(AgentBoxError, "malformed.*agent-box build")):
            mcode.check_image("admitted-id", "/project")

    def test_local_image_probe_rejects_protected_mounts_before_running(self):
        """A version string from an overlaid executable cannot establish image ownership."""
        destinations = (
            ("/opt", "/opt"),
            ("/opt/agent-box-mcode", "/opt/agent-box-mcode"),
            ("/usr/bin/node", "/usr/bin/node"),
            ("/usr/local/bin/mcode", "/usr/local/bin/mcode"),
            (r"/opt/agent-box-mcode/with\040space\011tab\012newline\134slash",
             "/opt/agent-box-mcode/with space\ttab\nnewline\\slash"),
        )
        with (mock.patch.object(runtime, "inside_box", return_value=True),
              mock.patch.object(subprocess, "run", return_value=subprocess.CompletedProcess([], 0, b"PATH=/bin\0")) as run):
            for path, decoded in destinations:
                with (self.subTest(path=path),
                      mock.patch.object(Path, "read_bytes", return_value=_mountinfo(path))):
                    with self.assertRaisesRegex(AgentBoxError, "bundled MiniMax") as error:
                        mcode.check_image()
                    self.assertIn(f"Mount at {decoded} overlaps", str(error.exception))
            run.assert_not_called()

    def test_local_image_probe_accepts_normal_workspace_mounts(self):
        """The root filesystem and unrelated mounts still permit the version probe."""
        probe = subprocess.CompletedProcess([], 0, b"BASE=kept\0\0" b"0.8.10\n")
        with (mock.patch.object(runtime, "inside_box", return_value=True),
              mock.patch.object(Path, "read_bytes", autospec=True,
                                return_value=_mountinfo("/project", "/proc", "/tmp", "/opt/other", "/opt\r")) as mounts,
              mock.patch.object(subprocess, "run", return_value=probe) as run):
            self.assertEqual(mcode.check_image(), {"BASE": "kept"})
        mounts.assert_called_once_with(Path("/proc/self/mountinfo"))
        run.assert_called_once()

    def test_local_image_probe_blocks_launch_when_mountinfo_is_unreadable(self):
        """Without the live mount table, a workspace cannot vouch for the probed binary."""
        with (mock.patch.object(runtime, "inside_box", return_value=True),
              mock.patch.object(Path, "read_bytes", side_effect=PermissionError("fixture")),
              mock.patch.object(subprocess, "run", return_value=subprocess.CompletedProcess([], 0, b"BASE=kept\0")) as run):
            with self.assertRaisesRegex(AgentBoxError, "Cannot verify.*mounts"):
                mcode.check_image()
        run.assert_not_called()

    def test_nested_host_and_managed_role_check_live_mounts(self):
        """Both routes must reject a mount inherited from a shell-first workspace."""
        with (tempfile.TemporaryDirectory() as directory,
              mock.patch.object(runtime, "inside_box", return_value=True),
              mock.patch.object(Path, "read_bytes", return_value=_mountinfo("/opt")),
              mock.patch.object(subprocess, "run", return_value=subprocess.CompletedProcess([], 0, b"BASE=kept\0")) as run,
              mock.patch.object(subprocess, "call") as call):
            with self.assertRaisesRegex(AgentBoxError, "bundled MiniMax"):
                runtime.host_main("mcode", ["--version"])
            with self.assertRaisesRegex(ProviderFailure, "bundled MiniMax") as role:
                mcode_launch.role_environment(Path(directory), {})
            self.assertTrue(role.exception.before_work)
            self.assertFalse((Path(directory) / "profile").exists())
        run.assert_not_called()
        call.assert_not_called()

    def test_admitted_image_requires_a_compatible_binary(self):
        """Probe the actual launch target before a disappearing pane can hide a version error."""
        execute = subprocess.run
        def local(argv, **kwargs):
            self.assertEqual(argv[:4], ["podman", "exec", "--workdir=/project", "admitted-id"])
            return execute(argv[4:], env={"BASE": "a=b"}, **kwargs)

        with tempfile.TemporaryDirectory() as directory, mock.patch.object(subprocess, "run", side_effect=local):
            cli = Path(directory) / "mcode"
            with mock.patch.object(mcode, "BINARY", str(cli)):
                for version, problem in _image_versions(Path(directory)):
                    with self.subTest(version=version, problem=problem):
                        if problem:
                            with self.assertRaisesRegex(AgentBoxError, "agent-box build.*agent-box stop") as error:
                                mcode.check_image("admitted-id", "/project")
                            self.assertIn(problem, str(error.exception))
                            self.assertIn("0.8.8", str(error.exception))
                        else:
                            self.assertEqual(mcode.check_image("admitted-id", "/project")["BASE"], "a=b")
