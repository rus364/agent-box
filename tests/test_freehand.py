"""Freehand shares one native account only with explicitly admitted workspace boxes."""

import contextlib
import io
import json
import os
from dataclasses import replace
from pathlib import Path
from unittest import TestCase, mock

from agent_box import cli, config, freehand, image_build, launch_options, paths, project_config, runtime, upgrades
from agent_box.errors import AgentBoxError
from agent_box.launch_options import LaunchOptions
from agent_box.workspace import Workspace
from test_runtime import IsolatedRuntimeTest


class FreehandCommandTests(TestCase):
    def test_help_and_default_selection_offer_launch_without_provider_or_workflow_roles(self):
        """An ordinary CLI selection must not grant new routing or setup capabilities."""
        settings = config.Config.from_dict({"agents": {"default": "freehand"}})
        self.assertEqual(config.Config.from_dict(settings.to_dict()).agents.default, "freehand")
        self.assertNotIn("freehand", config.EXTERNAL_AGENTS)
        self.assertNotIn("freehand", config.AGENT_PROVIDERS)
        self.assertNotIn("freehand", config.CONFIG_AI_AGENTS)
        with contextlib.redirect_stdout(io.StringIO()) as output:
            cli.usage_text()
        self.assertIn("|freehand|shell", output.getvalue())
        self.assertIn("--freehand-state", output.getvalue())

    def test_explicit_agent_keeps_native_options_out_of_launcher_parsing(self):
        """A native version request must not trigger package refresh or print the launcher version."""
        with (mock.patch.object(project_config, "load", return_value={}),
              mock.patch.object(upgrades, "before_launch") as refresh,
              mock.patch.object(cli.sys, "argv", ["agent-box", "--host", "freehand", "--version"]),
              mock.patch.object(runtime, "host_main", return_value=0) as host,
              self.assertRaises(SystemExit)):
            cli.main()
        self.assertEqual(host.call_args.args[:2], ("freehand", ["--version"]))
        refresh.assert_not_called()

    def test_only_a_real_update_command_is_refused(self):
        """A prompt, model or session may itself be called update."""
        for prefix in ([], ["--"], ["--model", "fast"], ["--mod", "fast"], ["--effort=low"], ["-p", "prompt"]):
            with self.subTest(prefix=prefix), self.assertRaisesRegex(AgentBoxError, "image.*agent-box build"):
                freehand.check_command([*prefix, "update"])
        for args in (["-p", "update"], ["--print=update"], ["--resume", "update"],
                     ["--model", "update"], ["mcp", "update"], ["update", "--help"]):
            with self.subTest(args=args):
                freehand.check_command(args)

    def test_protocol_commands_keep_stderr_separate_even_at_a_terminal(self):
        """A PTY would corrupt machine-readable results and ACP streams."""
        for args in (["--json"], ["-p", "-"], ["-ptask"], ["--print=task"], ["acp"]):
            with self.subTest(args=args):
                self.assertFalse(freehand.interactive(args))
                self.assertFalse(freehand.use_tty(args, stderr_terminal=True))
        for command in ("login", "logout", "sessions", "models", "status", "doctor", "check", "mcp"):
            self.assertFalse(freehand.interactive([command]))

    def test_doctor_uses_the_image_pin_and_never_echoes_malformed_output(self):
        """Only a verified version can be displayed, even if a failing CLI printed a key."""
        requirements = runtime.PACKAGE_ROOT / "freehand-requirements.conf"
        self.assertIn(requirements.name, image_build.CONTEXT_FILES)
        self.assertIn("freehand-ai==" + freehand.IMAGE_VERSION, requirements.read_text())
        self.assertIn("if has_group freehand", runtime.DOCTOR_SCRIPT)
        with (mock.patch.object(freehand, "check_local_mounts"),
              mock.patch.object(image_build, "probe_cli") as probe):
            probe.return_value = (b"freehand 0.1.6\n", 0, {"BASE": "clean"})
            self.assertEqual(freehand.check_image(), {"BASE": "clean"})
            probe.return_value = (b"0.1.5", 0, {})
            with self.assertRaisesRegex(AgentBoxError, r"drift.*0\.1\.5.*0\.1\.6"):
                freehand.check_image()
            probe.return_value = (b"0.1.6\nsecret", 0, {})
            with self.assertRaises(AgentBoxError) as error:
                freehand.check_image()
            self.assertNotIn("secret", str(error.exception))


class FreehandLaunchTests(IsolatedRuntimeTest):
    def setUp(self):
        super().setUp()
        self.root = Path(self._state_tmp.name)
        self.home = self.root / "home/.freehand"
        self.home.parent.mkdir()
        self.project = self.root / "project"
        self.workspace = Workspace(self.project, self.project / "subdir")
        self.workspace.cwd.mkdir(parents=True)
        self.config = config.Config.from_dict({"agents": {"default": "freehand"}, "box": {"tools": {"freehand": True}}})
        self.enterContext(mock.patch.object(paths, "FREEHAND_HOME", self.home))
        self.enterContext(mock.patch.object(runtime, "resolve_workspace", return_value=self.workspace))
        self.enterContext(mock.patch.object(runtime, "launch_config", return_value=self.config))
        self.enterContext(mock.patch.object(runtime, "ensure_workspace_image", return_value="sha256:fixture"))
        self.enterContext(mock.patch.object(runtime.host_podman, "require"))
        self.enterContext(mock.patch.object(runtime.host_k3s, "reserve", return_value=None))
        self.launch = self.enterContext(mock.patch.object(runtime, "launch_in_workspace_container", return_value=0))

    def plan(self, args, options=None):
        with self.assertRaises(SystemExit) as status:
            runtime.runtime_main(args, runtime.PACKAGE_ROOT, options or LaunchOptions(tmux=False))
        self.assertEqual(status.exception.code, 0)
        return self.launch.call_args

    def test_inherited_paths_cannot_redirect_either_launch_or_leak_through_argv(self):
        """The same fixed home wins over relative, aliased and absolute overrides and explicit forwards."""
        alias = self.root / "alias"
        alias.symlink_to(self.project, target_is_directory=True)
        self.config.box.env.forward = ["FREEHAND_HOME"]
        args = ["--resume", "session-id", "-p", "-", "--json"]
        with mock.patch.object(runtime.subprocess, "call", return_value=0) as native:
            for value in ("../secret-home", str(alias), str(self.project / "staged")):
                with (self.subTest(value=value), mock.patch.dict(os.environ, FREEHAND_HOME=value),
                      contextlib.redirect_stderr(io.StringIO()) as notices):
                    with mock.patch.object(runtime.shutil, "which", return_value="/fixture/freehand"):
                        self.assertEqual(runtime.host_main(None, args, LaunchOptions(tmux=False)), 0)
                    self.assertEqual(native.call_args.args[0], ["/fixture/freehand", *args])
                    self.assertEqual(native.call_args.kwargs["env"]["FREEHAND_HOME"], str(self.home))
                    self.config.box.env.set["FREEHAND_HOME"] = value
                    plan = self.plan(["freehand", *args])
                    spec, workspace, command, flags, environment = plan.args
                    self.assertEqual(workspace.container_cwd, self.workspace.cwd)
                    self.assertEqual(spec.binds[self.home], (self.home, False))
                    self.assertEqual(command, [freehand.BINARY, *args])
                    self.assertFalse(plan.kwargs["tty"])
                    self.assertIn("FREEHAND_HOME", flags)
                    self.assertEqual(environment["FREEHAND_HOME"], str(self.home))
                    self.assertNotIn(value, str([command, flags, spec.create_argv]))
                    self.assertIn("caller's permissions", notices.getvalue())
                    self.assertIn("inside the workspace box", notices.getvalue())
                    self.assertNotIn(value, notices.getvalue())

    def test_unstarted_profiles_are_protected_before_any_freehand_launch(self):
        """Neither a wide workspace nor read-only aliases may expose a future account."""
        for path in (self.home.parent, self.home, self.home / "auth.json"):
            with self.subTest(path=path), self.assertRaisesRegex(AgentBoxError, "Freehand home"):
                runtime.protect_mounts({path: (path, True)})
        self.home.mkdir()
        (self.home / "auth.json").write_text("saved account")
        alias = self.root / "account-alias"
        alias.symlink_to(self.home)
        with self.assertRaisesRegex(AgentBoxError, "Freehand home"):
            self.plan(["shell"], LaunchOptions(mounts=[str(alias) + ":ro"]))
        with (mock.patch.object(runtime, "resolve_workspace", return_value=Workspace(self.home.parent, self.home.parent)),
              self.assertRaisesRegex(AgentBoxError, "Freehand home")):
            self.plan(["freehand"])
        self.launch.assert_not_called()

    def test_staged_authentication_link_cannot_expose_a_key_to_an_unrelated_box(self):
        """A directory check alone misses individual credential files stored elsewhere."""
        self.home.mkdir()
        key = self.project / "account"
        key.write_text("private-key")
        (self.home / "auth.json").symlink_to(key)
        with self.assertRaisesRegex(AgentBoxError, "Freehand home") as error:
            self.plan(["shell"])
        self.assertNotIn("private-key", str(error.exception))
        self.launch.assert_not_called()

    def test_symlinked_home_cannot_select_a_workspace_account_or_hooks(self):
        """The fixed location itself must not redirect a credential mount."""
        self.home.symlink_to(self.project)
        with self.assertRaisesRegex(AgentBoxError, "Freehand home"):
            self.plan(["freehand"])
        self.launch.assert_not_called()

    def test_only_freehand_and_opted_in_shell_boxes_can_supply_state(self):
        """An ordinary box cannot silently gain a sign-in on join, even with Freehand as default."""
        for args in (["claude", "--help"], ["codex", "--help"], ["shell"], ["doctor"], ["freehand", "--version"]):
            with self.subTest(args=args):
                without = self.plan(args).args[0]
                self.assertNotIn(self.home, without.binds)
        self.assertFalse(self.home.exists())
        settings = config.Config()
        settings._box_policy = None
        with mock.patch.object(runtime, "existing_workspace_spec",
                               return_value=replace(without, creation_config=settings, admitted_id="running")):
            with self.assertRaisesRegex(AgentBoxError, "state.*agent-box stop"):
                self.plan(["freehand", "-c"])
            self.assertNotIn(self.home, self.plan(["freehand", "--help"]).args[0].binds)
        options, args = launch_options.parse(["--freehand-state", "shell"])
        created = self.plan(args, options).args[0]
        self.assertEqual(created.binds[self.home], (self.home, False))
        with mock.patch.object(runtime, "existing_workspace_spec",
                               return_value=replace(created, creation_config=settings, admitted_id="running")):
            joined = self.plan(["--resume", "exact-session"])
            self.assertEqual(joined.args[0].admitted_id, "running")
            self.assertEqual(joined.args[2], [freehand.BINARY, "--resume", "exact-session"])
            with self.assertRaisesRegex(AgentBoxError, "Freehand home.*agent-box stop"):
                self.plan(["claude"])
        with self.assertRaisesRegex(AgentBoxError, "--freehand-state"):
            self.plan(["claude"], options)

    def test_reused_box_must_still_see_the_same_directory_as_the_host(self):
        """A matching Podman source name alone cannot prove that the account is current."""
        self.home.mkdir()
        mount = {"Source": str(self.home), "Destination": str(self.home), "RW": True, "Type": "bind"}
        current = {"Mounts": [mount], "State": {"Pid": os.getpid()}}
        freehand.verify_container(current)
        with mock.patch.object(os.path, "samefile", return_value=False), self.assertRaisesRegex(
                AgentBoxError, "agent-box stop"):
            freehand.verify_container(current)
        for changes in ({"RW": False}, {"Type": "volume"}, {"Source": str(self.project)}):
            with self.subTest(changes=changes), self.assertRaises(AgentBoxError):
                freehand.verify_container({**current, "Mounts": [mount | changes]})

    def test_image_mounts_cannot_replace_the_wrapper_or_venv(self):
        """A checkout could print any expected version from its own executable."""
        for target in (freehand.INSTALL_ROOT.parent, freehand.INSTALL_ROOT / "bin", Path(freehand.BINARY)):
            with self.subTest(target=target), self.assertRaisesRegex(AgentBoxError, "bundled Freehand"):
                freehand.check_image_mounts([target])

    def test_recreation_reuses_the_account_and_conversations_without_reseeding(self):
        """Stopping the box must not make sign-in or conversation files disposable."""
        spec = self.plan([]).args[0]
        with (mock.patch.object(runtime, "ensure_state_dirs"), mock.patch.object(runtime, "seed_git_config"),
              mock.patch.object(runtime, "seed_state_dir")):
            runtime.prepare_container_lifetime_state(self.config, runtime_state=spec.runtime_state)
            self.assertEqual(self.home.stat().st_mode & 0o777, 0o700)
            (self.home / "sessions").mkdir()
            files = {"auth.json": "saved key", "config.json": "personal hooks", "sessions/id": "conversation"}
            for name, data in files.items():
                (self.home / name).write_text(data)
            runtime.prepare_container_lifetime_state(self.config, runtime_state=spec.runtime_state)
        self.assertEqual({name: (self.home / name).read_text() for name in files}, files)
        self.assertNotIn(self.home, runtime.workspace_state_dirs(spec.workspace_id))

    def test_resume_and_continue_use_private_tmux_handoffs_in_both_modes(self):
        """A shared tmux server must not supply a previous pane's home or session ID."""
        with (mock.patch.object(runtime.sys.stdin, "isatty", return_value=True),
              mock.patch.object(runtime.sys.stdout, "isatty", return_value=True),
              mock.patch.object(runtime, "announce_existing_sessions"),
              mock.patch.object(runtime.TmuxSession, "finish", return_value=0),
              mock.patch.object(runtime, "host_tmux_launch", return_value=0) as tmux):
            for args in (["-c"], ["--continue"], ["--resume"], ["--resume", "exact-session"]):
                with self.subTest(args=args), mock.patch.dict(os.environ, FREEHAND_HOME="other"):
                    plan = self.plan(args, LaunchOptions())
                    _, session, pane = plan.kwargs["pane_env"]
                    self.assertTrue(session.name.startswith("freehand-"))
                    self.assertEqual(pane["FREEHAND_HOME"], str(self.home))
                    self.assertEqual(plan.args[2][-len(args)-1:], [freehand.BINARY, *args])
                    with mock.patch.object(runtime.shutil, "which", return_value="/fixture/freehand"):
                        self.assertEqual(runtime.host_main("freehand", args), 0)
                    self.assertEqual(tmux.call_args.args[2], ["/fixture/freehand", *args])
                    self.assertEqual(tmux.call_args.args[3]["FREEHAND_HOME"], str(self.home))

    def test_nested_host_requires_both_snapshot_permission_and_a_live_writable_bind(self):
        """A stale policy or an ordinary directory cannot substitute for durable state."""
        self.config._freehand_state_mounted = True
        snapshot = runtime.session_runtime(self.config, runtime_state=runtime.workspace_runtime_state(self.workspace))
        with (mock.patch.dict(os.environ, AGENT_BOX_RUNTIME_CONFIG=str(snapshot)),
              mock.patch.object(project_config, "load", return_value={})):
            self.assertIs(config.effective_config()._freehand_state_mounted, True)
        self.assertIs(json.loads(snapshot.read_text())["freehand_state"], True)
        with (mock.patch.object(runtime, "inside_box", return_value=True),
              mock.patch.object(runtime, "KEEPER_PATH", runtime.PACKAGE_ROOT / "keeper.sh"),
              mock.patch.object(image_build, "probe_cli", return_value=(b"0.1.6", 0, {})),
              mock.patch.object(runtime.subprocess, "call", return_value=0) as native,
              mock.patch.object(Path, "read_bytes", return_value=b"") as mounts,
              contextlib.redirect_stderr(io.StringIO()) as notices):
            with self.assertRaisesRegex(AgentBoxError, "agent-box stop"):
                runtime.host_main("freehand", ["-c"])
            mounts.return_value = f"5 1 1:2 / {self.home} rw - ext4 /dev/fixture rw\n".encode()
            self.config._freehand_state_mounted = False
            with self.assertRaisesRegex(AgentBoxError, "agent-box stop"):
                runtime.host_main("freehand", ["-c"])
            native.assert_not_called()
            self.config._freehand_state_mounted = True
            self.assertEqual(runtime.host_main("freehand", ["-c"]), 0)
            self.assertEqual(native.call_args.args[0], [freehand.BINARY, "-c"])
            self.assertIn("inside the workspace box", notices.getvalue())
            self.assertNotIn("caller's permissions", notices.getvalue())

    def test_nested_launch_keeps_only_forwarded_provider_keys(self):
        """A key a shell box inherited would silently pick Freehand's billing source."""
        self.config._freehand_state_mounted = True
        self.config.box.env.forward = ["OPENAI_API_KEY"]
        mounted = f"5 1 1:2 / {self.home} rw - ext4 /dev/fixture rw\n".encode()
        with (mock.patch.dict(os.environ, ANTHROPIC_API_KEY="inherited", ANTHROPIC_AUTH_TOKEN="inherited",
                              OPENAI_API_KEY="granted"),
              mock.patch.object(runtime, "inside_box", return_value=True),
              mock.patch.object(runtime, "KEEPER_PATH", runtime.PACKAGE_ROOT / "keeper.sh"),
              mock.patch.object(image_build, "probe_cli", return_value=(b"0.1.6", 0, {})),
              mock.patch.object(runtime.subprocess, "call", return_value=0) as native,
              mock.patch.object(Path, "read_bytes", return_value=mounted),
              contextlib.redirect_stderr(io.StringIO())):
            self.assertEqual(runtime.host_main("freehand", ["-c"]), 0)
        env = native.call_args.kwargs["env"]
        self.assertNotIn("ANTHROPIC_API_KEY", env)
        self.assertNotIn("ANTHROPIC_AUTH_TOKEN", env)
        self.assertEqual(env["OPENAI_API_KEY"], "granted")

    def test_literal_provider_keys_travel_by_name_not_in_podman_argv(self):
        """A value in argv is readable from /proc by any local process."""
        # AGENT_BOX_ENV_OPENAI_API_KEY=... reaches the configuration as an explicit assignment.
        self.config.box.env.set["OPENAI_API_KEY"] = "sk-literal-value"
        flags, env = runtime.invocation_env(self.config, "freehand")
        self.assertIn("OPENAI_API_KEY", flags)
        self.assertNotIn("sk-literal-value", str(flags))
        self.assertEqual(env["OPENAI_API_KEY"], "sk-literal-value")

    def test_listing_commands_skip_the_package_refresh_but_conversations_do_not(self):
        """Reading state must not reapply integrations; a conversation may need them."""
        for args, read_only in ((["freehand", "sessions"], True), (["freehand", "status"], True),
                                (["freehand", "--version"], True), (["freehand"], False),
                                (["freehand", "-p", "status"], False), (["freehand", "login"], False)):
            with self.subTest(args=args):
                self.assertIs(cli._read_only_launch(args), read_only)

    def test_disabled_tool_and_self_updates_fail_before_the_provider_runs(self):
        """Neither launch mode may delegate package management to the CLI."""
        self.config.box.tools.groups["freehand"] = False
        with self.assertRaisesRegex(AgentBoxError, "box.tools.freehand"):
            self.plan(["freehand"])
        with self.assertRaisesRegex(AgentBoxError, "image.*agent-box build"):
            self.plan(["freehand", "update"])
        with self.assertRaisesRegex(AgentBoxError, "image.*agent-box build"):
            runtime.host_main("freehand", ["update"])
        self.launch.assert_not_called()
