"""Freehand shares one native account only with explicitly admitted workspace boxes."""

import contextlib
import io
import json
import os
import subprocess
import sys
from dataclasses import replace
from pathlib import Path
from unittest import TestCase, mock

from agent_box import cli, config, freehand, image_build, launch_options, paths, project_config, runtime, upgrades
from agent_box import external_launch as ext
from agent_box.errors import AgentBoxError
from agent_box.launch_options import LaunchOptions
from agent_box.workspace import Workspace
from test_runtime import IsolatedRuntimeTest


MODEL = "Vendor/Exact-v2:fast"
SECRET = "fixture-named-key"
SESSION_ID = "20261221-154843-fd49c3"


def named_settings():
    lab = {"enabled": True, "api_key": SECRET, "models": {"first": {}, MODEL: {"effort": "high"}},
           "mcode": {"url": "https://chat.invalid/tenant/v1/", "default_model": MODEL},
           "claude": {"url": "https://messages.invalid/tenant/v1/", "default_model": "first",
                      "env": {"CLAUDE_ONLY": "unused"}}}
    return config.Config.from_dict({"agents": {"external_apis": {
        "team-a": lab, "team_a": {**lab, "api_key": "separate-account"},
    }}})


class FreehandCommandTests(TestCase):
    def test_freehand_offers_workflow_roles_without_a_separate_endpoint(self):
        """Managed and interactive Freehand use the shared connection schema."""
        settings = config.Config.from_dict({"agents": {"default": "freehand"}})
        self.assertEqual(config.Config.from_dict(settings.to_dict()).agents.default, "freehand")
        self.assertIn("freehand", config.EXTERNAL_AGENTS)
        self.assertNotIn("freehand", config.EXTERNAL_ENDPOINTS)
        self.assertIn("freehand", config.AGENT_PROVIDERS)
        with contextlib.redirect_stdout(io.StringIO()) as output:
            cli.usage_text()
        self.assertRegex(output.getvalue(), r"agent-box \[OPTIONS\] \[.*\bfreehand\b.*\] \[AGENT ARGS")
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

    def named(self):
        self.enterContext(mock.patch.object(runtime, "is_host_local", return_value=False))
        self.config.agents.external_apis = named_settings().agents.external_apis
        return self.config.agents.external_apis["team-a"]

    def prepare_named(self, *args, name="team-a"):
        inherited = {key: "inherited" for key in (*freehand.API_KEY_ENV, "ANTHROPIC_AUTH_TOKEN")}
        inherited["AGENT_BOX_FREEHAND_KEY_OTHER"] = "stale"
        return ext.prepare(["freehand", *args], name, "freehand", self.config, self.root, inherited)

    def session(self, session_id=SESSION_ID, *, cwd=None, interactive=True, **settings):
        path = self.home / "sessions" / session_id
        path.mkdir(parents=True)
        directory = str(cwd or self.workspace.cwd)
        metadata = dict(id=session_id, cwd=directory, project=str(self.project), created="2026-12-21T15:48:43",
                        interactive=interactive, title="Fixture")
        saved = dict(provider="openai-chat", model=MODEL, reasoning_effort="high", workdir=directory,
                     api_key_env=freehand.key_name("team-a"), api_base="https://chat.invalid/tenant/v1")
        (path / "session.json").write_text(json.dumps(metadata))
        (path / "config.json").write_text(json.dumps(saved | settings))
        return path

    def test_shared_catalog_and_route_defaults_preserve_the_exact_wire_model(self):
        """Each provider appends its own request suffix and only explicit efforts may cross CLIs."""
        lab = self.named()
        for api_format, provider, target, base, suffixes, expected in (
            ("openai-completions", "openai-chat", lab.mcode, "https://chat.invalid/tenant/v1",
             ("", "/", "/chat/completions"), MODEL),
            ("openai-responses", "anthropic", lab.claude, "https://messages.invalid/tenant",
             ("", "/", "/v1", "/v1/", "/v1/messages"), "first"),
        ):
            lab.mcode.api_format = api_format
            for suffix in suffixes:
                with self.subTest(provider=provider, suffix=suffix):
                    target.url = base + suffix
                    command, env = self.prepare_named()
                    self.assertEqual(command[command.index("--provider") + 1], provider)
                    self.assertEqual(command[command.index("--api-base") + 1], base)
                    self.assertEqual(command[command.index("--model") + 1], expected)
                    self.assertNotIn("--effort", command)
                    self.assertNotIn("CLAUDE_ONLY", env)
                    self.assertNotIn(SECRET, str(command))
                    self.assertEqual(env, {command[command.index("--api-key-env") + 1]: SECRET})
            for effort in ("none", "low", "medium", "high", "xhigh", "max"):
                command, _ = self.prepare_named("--model=Org/Manual:V3", "--effort", effort, "-p", "login")
                self.assertEqual(command.count("--model"), 1)
                self.assertEqual(command[command.index("--model") + 1], "Org/Manual:V3")
                self.assertEqual(command[command.index("--effort") + 1], effort)
                self.assertEqual(command[-2:], ["-p", "login"])
        self.assertFalse(any(path.is_file() for path in self.root.glob("*.json")))

    def test_openai_chat_keeps_the_service_version_and_strips_only_the_request_suffix(self):
        """Freehand adds /chat/completions itself, and a v4 gateway may have no v1 route."""
        lab = self.named()
        for base in ("https://chat.invalid/tenant", "https://chat.invalid/api/paas/v4"):
            for suffix in ("", "/", "/chat/completions", "/chat/completions/"):
                with self.subTest(base=base, suffix=suffix):
                    lab.mcode.url = base + suffix
                    command, _ = self.prepare_named()
                    self.assertEqual(command[command.index("--api-base") + 1], base)

    def test_catalog_lists_configured_models_without_opening_a_native_account(self):
        """Native model discovery would list the sign-in's models and might contact another service."""
        self.named()
        with (mock.patch.object(project_config, "load", return_value={}),
              mock.patch.object(cli, "effective_config", return_value=self.config),
              mock.patch.object(cli.sys, "argv", ["agent-box", "ext", "team-a", "freehand", "models"]),
              mock.patch.object(upgrades, "before_launch") as refresh,
              contextlib.redirect_stdout(io.StringIO()) as output):
            cli.main()
        self.assertEqual(output.getvalue().splitlines(), ["first", MODEL])
        refresh.assert_not_called()
        self.launch.assert_not_called()

    def test_named_route_cannot_be_replaced_by_native_flags_or_an_unrelated_endpoint(self):
        """A failure must not permit fallback to a subscription or another provider."""
        lab = self.named()
        for args in (["--provider", "openai"], ["--prov=openai"], ["--api-base", "https://wrong.invalid"],
                     ["--api-k=OPENAI_API_KEY"], ["--effort", "minimal"], ["login"], ["--model", ""]):
            with self.subTest(args=args), self.assertRaises(AgentBoxError):
                self.prepare_named(*args)
        lab.mcode.api_format = "anthropic-messages"
        lab.claude.url = ""
        with self.assertRaisesRegex(AgentBoxError, "mcode.url.*claude.url"):
            self.prepare_named()
        lab.mcode.api_format = "openai-completions"
        lab.api_key = ""
        with self.assertRaisesRegex(AgentBoxError, "API key"):
            self.prepare_named()

    def test_named_resume_pins_the_full_id_and_rejects_another_account(self):
        """Identical models, URLs and similar connection names must not make accounts interchangeable."""
        self.named()
        self.session(cwd=self.project)
        (self.home / "sessions" / (SESSION_ID + "-notes")).touch()
        variable = freehand.key_name("team-a")
        other, other_env = self.prepare_named(name="team_a")
        self.assertNotIn(variable, other)
        self.assertEqual(other_env[other[other.index("--api-key-env") + 1]], "separate-account")
        for args in (["--resume", SESSION_ID], ["--resume", SESSION_ID[:12]], ["--resume=" + SESSION_ID[:12]]):
            with self.subTest(args=args):
                resumed, env = self.prepare_named(*args)
                self.assertEqual(resumed[-2:], ["--resume", SESSION_ID])
                self.assertEqual(env, {variable: SECRET})
                with self.assertRaisesRegex(AgentBoxError, "agent-box ext team-a freehand --resume " + SESSION_ID):
                    self.prepare_named(*args, name="team_a")

    def test_a_save_during_resume_rechecks_the_session_before_granting_a_key(self):
        """The retry still needs the saved connection to match the one supplying the key."""
        self.named()
        self.session()
        for name in ("team-a", "team_a"):
            with (self.subTest(name=name), mock.patch("time.sleep") as pause,
                  mock.patch.object(freehand, "read_shared_file", wraps=freehand.read_shared_file,
                                    side_effect=[freehand.SharedFileConflict("saving"), mock.DEFAULT, mock.DEFAULT])):
                if name == "team-a":
                    command, _ = self.prepare_named("--resume", SESSION_ID, name=name)
                    self.assertEqual(command[-2:], ["--resume", SESSION_ID])
                else:
                    with self.assertRaisesRegex(AgentBoxError, "belongs to connection team-a"):
                        self.prepare_named("--resume", SESSION_ID, name=name)
                pause.assert_called_once()
        with (mock.patch("time.sleep") as pause,
              mock.patch.object(freehand, "read_shared_file", side_effect=freehand.SharedFileConflict("saving")),
              self.assertRaisesRegex(AgentBoxError, "Freehand session metadata")):
            self.prepare_named("--resume", SESSION_ID, name="team-a")
        self.assertEqual(pause.call_count, 2)

    def test_named_resume_keeps_the_session_model_unless_one_is_given(self):
        """Freehand applies --model to a resumed session; a connection default would switch it silently."""
        self.named()
        self.session()
        for args in (["--resume", SESSION_ID], ["-c"]):
            with self.subTest(args=args), contextlib.chdir(self.workspace.cwd):
                resumed, _ = self.prepare_named(*args)
                self.assertNotIn("--model", resumed)
        new, _ = self.prepare_named()
        self.assertIn("--model", new)
        chosen, _ = self.prepare_named("--model", "other-model", "--resume", SESSION_ID)
        self.assertEqual(chosen[chosen.index("--model") + 1], "other-model")
        # The default model must not judge an effort meant for the session's own model.
        with mock.patch.object(ext, "model_effort_error") as check:
            kept, _ = self.prepare_named("--effort", "high", "--resume", SESSION_ID)
            ext.selected_model(self.config, "team-a", "freehand", ["--effort", "high", "--resume", SESSION_ID])
        self.assertEqual(kept[kept.index("--effort") + 1], "high")
        check.assert_not_called()

    def test_named_resume_without_a_catalog_keeps_the_manual_session_model(self):
        """The launch precheck and the helper must both accept a model supplied by the saved session."""
        self.config = config.Config.from_dict({"agents": {"external_apis": {
            "team-a": {"enabled": True, "api_key": SECRET, "mcode": {"url": "https://chat.invalid/tenant/v1"}},
        }}})
        manual = "Org/Manual:V3"
        new, _ = self.prepare_named("--model", manual)
        self.assertEqual(new[new.index("--model") + 1], manual)
        self.session(model=manual)
        with contextlib.chdir(self.workspace.cwd):
            for args in (["--resume", SESSION_ID], ["-c"]):
                with self.subTest(args=args):
                    ext.selected_model(self.config, "team-a", "freehand", args)
                    resumed, _ = self.prepare_named(*args)
                    self.assertNotIn("--model", resumed)
                    self.assertEqual(resumed[-len(args):], args)
        with self.assertRaisesRegex(AgentBoxError, "requires a model ID"):
            ext.selected_model(self.config, "team-a", "freehand", [])
        with self.assertRaisesRegex(AgentBoxError, "requires a model ID"):
            self.prepare_named()

    def test_named_resume_checks_the_saved_route_even_when_the_key_name_matches(self):
        """Freehand ignores launch provider and URL overrides on resume, so stale settings must fail early."""
        lab = self.named()
        self.session()
        self.session("20261221-154844-111111", provider="anthropic")
        self.session("20261221-154845-222222", api_key_env="")
        for prefix in ("20261221-154844", "20261221-154845"):
            with self.subTest(prefix=prefix), self.assertRaisesRegex(AgentBoxError, "route"):
                self.prepare_named("--resume", prefix)
        lab.mcode.url = "https://different.invalid/v1"
        with self.assertRaisesRegex(AgentBoxError, "route"):
            self.prepare_named("--resume", SESSION_ID)

    def test_named_resume_requires_a_unique_prefix_across_directories(self):
        """Filtering by cwd or connection could hide a second match Freehand would see."""
        self.named()
        self.session()
        self.session("20261221-154844-111111", cwd=self.project, api_key_env=freehand.key_name("team_a"))
        with self.assertRaisesRegex(AgentBoxError, "Ambiguous.*--resume ID"):
            self.prepare_named("--resume", "20261221")

    def test_named_resume_refuses_the_picker_even_for_a_single_matching_session(self):
        """A choice made after launch would bypass the account check."""
        self.named()
        self.session()
        with contextlib.chdir(self.workspace.cwd):
            for args in (["--resume"], ["--resume", "-p", "next"]):
                with self.subTest(args=args), self.assertRaisesRegex(
                        AgentBoxError, "requires --resume ID.*agent-box freehand sessions"):
                    self.prepare_named(*args)

    def test_named_continue_leaves_ordering_to_freehand_only_if_every_local_session_matches(self):
        """An older or noninteractive conversation can belong to another account even in the same project."""
        lab = self.named()
        self.session()
        self.session("20261221-154844-111111")
        self.session("20261221-154845-222222", cwd=self.project, workdir=str(self.workspace.cwd),
                     api_key_env=freehand.key_name("team_a"))
        with contextlib.chdir(self.workspace.cwd):
            for args in (["-c"], ["--continue"], ["-cp", "next"]):
                with self.subTest(args=args):
                    command, _ = self.prepare_named(*args)
                    self.assertEqual(command[-len(args):], args)
                    self.assertNotIn("--resume", command)
            with (mock.patch.object(lab.mcode, "url", "https://different.invalid/v1"),
                  self.assertRaisesRegex(AgentBoxError, "route.*--resume ID")):
                self.prepare_named("-c")
            self.session("20261221-154840-333333", interactive=False, api_key_env=freehand.key_name("team_a"))
            with self.assertRaisesRegex(AgentBoxError, "route.*--resume ID"):
                self.prepare_named("-c")
        with (mock.patch.object(runtime.subprocess, "call") as native,
              self.assertRaisesRegex(AgentBoxError, "route.*--resume ID")):
            runtime.host_main("freehand", ["-c"], api_provider="team-a")
        native.assert_not_called()
        with self.assertRaisesRegex(AgentBoxError, "route.*--resume ID"):
            runtime.runtime_main(["freehand", "-c"], runtime.PACKAGE_ROOT, api_provider="team-a")
        self.launch.assert_not_called()

    def test_plain_resume_names_the_original_connection_but_leaves_continue_and_picker_untouched(self):
        """Only an explicit ID lets the launcher identify the native session before starting Freehand."""
        self.session()
        with mock.patch.object(runtime.subprocess, "call", return_value=0) as native:
            for selector in (SESSION_ID, SESSION_ID[:12]):
                args = ["--resume", selector]
                hint = "agent-box ext team-a freehand --resume " + SESSION_ID
                with self.subTest(selector=selector), self.assertRaisesRegex(AgentBoxError, hint):
                    runtime.host_main("freehand", args)
                with self.assertRaisesRegex(AgentBoxError, hint):
                    self.plan(["freehand", *args])
            native.assert_not_called()
            self.launch.assert_not_called()
            for args in (["-c"], ["--continue"], ["-cp", "next"], ["--resume"]):
                with self.subTest(args=args):
                    with mock.patch.object(runtime.shutil, "which", return_value="/fixture/freehand"):
                        self.assertEqual(runtime.host_main("freehand", args, LaunchOptions(tmux=False)), 0)
                    self.assertEqual(native.call_args.args[0], ["/fixture/freehand", *args])
                    self.assertEqual(self.plan(["freehand", *args]).args[2], [freehand.BINARY, *args])

    def test_resume_rejects_redirected_session_directories_and_metadata(self):
        """Neither half of the account check may be supplied by a symlink outside the session."""
        self.named()
        session = self.session()
        for path in (session / "session.json", session / "config.json", session, session.parent):
            with self.subTest(path=path):
                target = path.rename(self.root / "redirected")
                path.symlink_to(target)
                try:
                    with self.assertRaisesRegex(AgentBoxError, "Cannot verify Freehand session metadata"):
                        self.prepare_named("--resume", SESSION_ID)
                finally:
                    path.unlink()
                    target.rename(path)

    def test_named_box_passes_the_key_by_name_for_direct_exec_and_privately_to_a_tmux_pane(self):
        """Only the intended process may inherit the key, never the shared server or Podman argv."""
        self.named()
        self.session()
        self.config.box.env.set.update(OPENAI_API_KEY="metered", ANTHROPIC_API_KEY="other-key")
        with (mock.patch.object(runtime.sys.stdin, "isatty", return_value=True),
              mock.patch.object(runtime.sys.stdout, "isatty", return_value=True),
              mock.patch.object(runtime, "announce_existing_sessions"),
              mock.patch.object(runtime.TmuxSession, "finish", return_value=0)):
            for tmux in (False, True):
                args = ["freehand", "--resume", SESSION_ID[:12]] if tmux else ["freehand"]
                with self.subTest(tmux=tmux), self.assertRaises(SystemExit) as status:
                    runtime.runtime_main(args, runtime.PACKAGE_ROOT, LaunchOptions(tmux=tmux), api_provider="team-a")
                self.assertEqual(status.exception.code, 0)
                plan = self.launch.call_args
                spec, workspace, command, flags, environment = plan.args
                variable = freehand.key_name("team-a")
                argv = runtime.exec_argv(spec.name, workspace, command, flags)
                self.assertNotIn("OPENAI_API_KEY", environment)
                self.assertNotIn("ANTHROPIC_API_KEY", environment)
                self.assertNotIn(SECRET, str([argv, spec.create_argv]))
                self.assertIn("_external", command)
                if tmux:
                    self.assertEqual(command[-2:], ["--resume", SESSION_ID])
                    self.assertNotIn(variable, str(argv))
                    self.assertNotIn(variable, environment)
                    _, _, pane = plan.kwargs["pane_env"]
                    self.assertEqual(pane[variable], SECRET)
                    self.assertNotIn("OPENAI_API_KEY", pane)
                    self.assertNotIn("ANTHROPIC_API_KEY", pane)
                else:
                    self.assertIn("--env=" + variable, argv)
                    self.assertEqual(environment[variable], SECRET)

    def test_host_handoff_reconstructs_only_the_selected_key_and_reports_billing_on_stderr(self):
        """An exhausted connection must fail once even when metered provider keys were available."""
        self.named()
        with (mock.patch.dict(os.environ, OPENAI_API_KEY="metered", ANTHROPIC_AUTH_TOKEN="other"),
              mock.patch.object(runtime.shutil, "which", return_value="/fixture/freehand"),
              mock.patch.object(runtime.subprocess, "call", return_value=0) as launch):
            runtime.host_main("freehand", ["-p", "hello"], LaunchOptions(tmux=False), api_provider="team-a")
        command = launch.call_args.args[0]
        env = launch.call_args.kwargs["env"]
        self.assertNotIn(SECRET, str(command))
        self.assertNotIn(SECRET, Path(env["AGENT_BOX_RUNTIME_CONFIG"]).read_text())
        self.assertNotIn("OPENAI_API_KEY", env)
        self.assertNotIn("ANTHROPIC_AUTH_TOKEN", env)
        with (mock.patch.dict(os.environ, env, clear=True), mock.patch.object(ext, "SESSION_TEMP_ROOT", self.root),
              mock.patch.object(runtime.host_k3s, "popen") as spawn, contextlib.redirect_stderr(io.StringIO()) as notice):
            spawn.return_value.wait.return_value = 41
            self.assertEqual(ext.main(command[command.index("_external") + 1:]), 41)
        spawn.assert_called_once()
        native = spawn.call_args.args[0]
        self.assertEqual(spawn.call_args.kwargs["env"][native[native.index("--api-key-env") + 1]], SECRET)
        for part in ("openai-chat", "connection team-a", MODEL, "API key of connection team-a", "metered or plan"):
            self.assertIn(part, notice.getvalue())
        self.assertNotIn(SECRET, str(native) + notice.getvalue())

    def test_nested_host_claude_uses_only_the_selected_freehand_connection_key(self):
        """The Freehand snapshot omits its active key, so the nested helper needs a private handoff."""
        self.named()
        snapshot = runtime.session_runtime(self.config, container=False, freehand_connection="team-a")
        variable = freehand.key_name("team-a")
        with (mock.patch.dict(os.environ, {"AGENT_BOX_RUNTIME_CONFIG": str(snapshot), variable: SECRET}),
              mock.patch.object(runtime, "launch_config", return_value=runtime.runtime_config_base()),
              mock.patch.object(runtime.shutil, "which", return_value="/fixture/claude"),
              mock.patch.object(runtime.subprocess, "call", return_value=0) as launch,
              mock.patch.object(ext, "SESSION_TEMP_ROOT", self.root),
              mock.patch.object(runtime.host_k3s, "popen") as spawn):
            spawn.return_value.wait.return_value = 0
            for name, key in (("team-a", SECRET), ("team_a", "separate-account")):
                with self.subTest(connection=name):
                    runtime.host_main("claude", ["-p", "hello"], LaunchOptions(tmux=False), api_provider=name)
                    command = launch.call_args.args[0]
                    env = launch.call_args.kwargs["env"]
                    self.assertNotIn(SECRET, Path(env["AGENT_BOX_RUNTIME_CONFIG"]).read_text())
                    if name != "team-a":
                        self.assertNotIn(variable, env)
                    with mock.patch.dict(os.environ, env, clear=True):
                        self.assertEqual(ext.main(command[command.index("_external") + 1:]), 0)
                    native = spawn.call_args.kwargs["env"]
                    self.assertEqual(native["ANTHROPIC_API_KEY"], key)
                    self.assertNotIn(variable, native)
                    self.assertNotIn(key, str([command, spawn.call_args.args[0]]))

    def test_host_tmux_passes_the_key_only_through_the_private_pane_file(self):
        """The first client seeds the shared server, so it must never receive the connection key."""
        name = freehand.key_name("team-a")
        pane = "import os, sys; assert os.environ[sys.argv[1]] == sys.stdin.read()"
        command = [sys.executable, "-I", "-S", "-c", pane, name]

        def launch(argv, *, cwd, env):
            self.assertNotIn(name, env)
            self.assertNotIn(SECRET, str([argv, env]))
            runner = argv.index(str(paths.HOST_SESSION_RUNNER))
            path = Path(argv[runner + 1])
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)
            self.assertEqual(json.loads(path.read_text())[name], SECRET)
            result = subprocess.run(argv[argv.index(sys.executable):], cwd=cwd, env=env, input=SECRET, text=True,
                                    capture_output=True, timeout=10)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertNotIn(SECRET, result.stdout + result.stderr)
            self.assertFalse(path.exists())
            return result.returncode

        with (mock.patch.object(paths, "STATE_ROOT", runtime.STATE_ROOT),
              mock.patch.object(paths, "HOST_LOCK_ROOT", self.root / "locks"),
              mock.patch.object(runtime, "HOST_SESSIONS_ROOT", self.root / "host-sessions"),
              mock.patch.object(runtime, "tmux_sessions", return_value=[]),
              mock.patch.object(runtime.TmuxSession, "finish", return_value=0),
              mock.patch.object(runtime.subprocess, "call", side_effect=launch) as client):
            runtime.host_tmux_launch(self.workspace, "freehand", command, {name: SECRET},
                                     "/usr/bin/tmux", api_provider="team-a")
        client.assert_called_once()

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
        with mock.patch.object(runtime, "warn") as warn:
            ignored = self.plan(["claude"], options).args[0]
        self.assertNotIn(self.home, ignored.binds)
        self.assertTrue(any("--freehand-state ignored" in str(call) for call in warn.call_args_list))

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
            session = self.session()
            files = {self.home / "auth.json": "saved key", self.home / "config.json": "personal hooks"}
            for path, data in files.items():
                path.write_text(data)
            files.update({path: path.read_text() for path in session.iterdir()})
            runtime.prepare_container_lifetime_state(self.config, runtime_state=spec.runtime_state)
        self.assertEqual({path: path.read_text() for path in files}, files)
        self.assertNotIn(self.home, runtime.workspace_state_dirs(spec.workspace_id))

    def test_freehand_tmux_gets_distinct_browser_and_telegram_routes_in_both_modes(self):
        """A shared profile must neither share session sockets nor hand bot credentials to the provider."""
        from agent_box import browser, notify_service
        from test_notify_service import planned_notification_launch

        self.config.host.notifications = config.NotificationsConfig(True, "bot-secret", "42", True, "73")
        self.config.box.browser.enabled = True
        self.config.host.personal_browser.enabled = True
        box_dir = self.root / "workspace-browser"
        with (mock.patch.object(runtime.sys.stdin, "isatty", return_value=True),
              mock.patch.object(runtime.sys.stdout, "isatty", return_value=True),
              mock.patch.object(runtime.TmuxSession, "finish", return_value=0),
              mock.patch.object(runtime, "HOST_SESSIONS_ROOT", self.root / "host-sessions"),
              mock.patch.object(runtime, "browser_session", return_value=box_dir),
              mock.patch.object(runtime, "record_workspace_path"),
              mock.patch.object(runtime.personal_browser, "prepare") as personal,
              mock.patch.object(browser, "prepare") as prepare):
            launch = self.plan(["freehand"], LaunchOptions())
            self.assertTrue(launch.kwargs["clipboard_input"])
            planned = planned_notification_launch(launch)
            _, session, pane = planned.kwargs["pane_env"]
            origin, credentials = notify_service.launch.call_args.args
            self.assertEqual((origin.agent, origin.target), ("freehand", session.name))
            self.assertEqual(credentials, ("bot-secret", "42", 73))
            self.assertIn(notify_service.ROUTE_ENV, pane)
            self.assertNotIn("bot-secret", str(pane))
            self.assertEqual(pane[browser.FREEHAND_SOCKET], str(box_dir / "mcp.sock"))
            self.assertEqual(prepare.call_args.kwargs["session"], session.name)
            with (mock.patch.object(runtime.shutil, "which", return_value="/fixture/freehand"),
                  mock.patch.object(runtime, "host_tmux_launch", return_value=0) as tmux):
                self.assertEqual(runtime.host_main("freehand", []), 0)
                host = tmux.call_args
            self.assertEqual(host.kwargs["notification_credentials"], credentials)
            self.assertNotIn("bot-secret", str(host.args[3]))
            self.assertEqual(host.args[3][browser.FREEHAND_SOCKET], str(prepare.call_args.args[0] / "mcp.sock"))
            self.assertTrue(host.kwargs["session_name"].startswith("freehand-"))
            self.assertEqual(prepare.call_args.kwargs["session"], host.kwargs["session_name"])
            self.assertNotEqual(host.args[3][browser.FREEHAND_SOCKET], pane[browser.FREEHAND_SOCKET])
            personal.assert_not_called()

    def test_freehand_browser_probe_uses_the_same_isolated_socket_as_conversations(self):
        """The MCP helper can run on its own, without opening a TUI or granting Telegram control."""
        from agent_box import browser

        args = ["mcp", "tools", "agent_box_browser"]
        self.config.box.browser.enabled = True
        self.config.host.notifications = config.NotificationsConfig(True, "secret", "42", True, "73")
        with (mock.patch.object(runtime, "HOST_SESSIONS_ROOT", self.root / "sessions"),
              mock.patch.object(runtime, "browser_session", return_value=self.root / "box"),
              mock.patch.object(runtime, "record_workspace_path"),
              mock.patch.object(browser, "prepare") as prepare,
              mock.patch.object(runtime.shutil, "which", return_value="/fixture/freehand"),
              mock.patch.object(runtime.subprocess, "call", return_value=0) as native):
            plan = self.plan(["freehand", *args])
            self.assertIn(browser.FREEHAND_SOCKET, plan.args[3])
            self.assertEqual(plan.args[4][browser.FREEHAND_SOCKET], str(self.root / "box/mcp.sock"))
            self.assertNotIn("prepare_notifications", plan.kwargs)
            self.assertEqual(runtime.host_main("freehand", args), 0)
            self.assertEqual(native.call_args.kwargs["env"][browser.FREEHAND_SOCKET],
                             str(prepare.call_args.args[0] / "mcp.sock"))
            self.assertEqual(prepare.call_count, 2)
            self.plan(["freehand", "mcp", "tools", "user-server"])
            self.assertEqual(prepare.call_count, 2)

    def test_nested_host_and_box_launches_cannot_reuse_the_parent_freehand_socket(self):
        """A different CLI or a --no-browser launch must not get the parent grant, even by explicit forwarding."""
        from agent_box import browser

        key = browser.FREEHAND_SOCKET
        self.config.box.env.forward = [key]
        self.config.box.browser.enabled = True
        options, _ = launch_options.parse(["--no-browser", "--no-tmux", "freehand"])
        launch_options.apply(self.config, options.overrides)
        with (mock.patch.dict(os.environ, {key: "/parent/mcp.sock"}),
              mock.patch.object(runtime.shutil, "which", return_value="/fixture/cli"),
              mock.patch.object(runtime.subprocess, "call", return_value=0) as native,
              mock.patch.object(browser, "prepare") as prepare):
            for agent in ("claude", "freehand"):
                with self.subTest(agent=agent):
                    self.assertEqual(runtime.host_main(agent, [], options), 0)
                    self.assertNotIn(key, native.call_args.kwargs["env"])
                    plan = self.plan([agent], options)
                    self.assertNotIn(key, plan.args[4])
                    self.assertNotIn(key, plan.args[3])
            self.config.box.env.set[key] = "/configured/mcp.sock"
            for agent in ("shell", "doctor"):
                with self.subTest(agent=agent):
                    flags, env = runtime.invocation_env(self.config, agent)
                    self.assertNotIn(key, env)
                    self.assertFalse(any(item.partition("=")[0] == key for item in flags))
            prepare.assert_not_called()

    def test_project_only_browser_opt_in_warns_and_skips_freehand_brokers_in_both_modes(self):
        """A project cannot register MCP in the shared profile, so starting a broker would waste resources."""
        from agent_box import browser

        overlay = project_config.apply(self.config, {"box": {"browser": {"enabled": True}}})
        with (mock.patch.object(runtime, "launch_config", return_value=overlay),
              mock.patch.object(runtime.shutil, "which", return_value="/fixture/freehand"),
              mock.patch.object(runtime.subprocess, "call", return_value=0) as native,
              mock.patch.object(runtime, "browser_session") as session,
              mock.patch.object(browser, "prepare") as prepare):
            with contextlib.redirect_stderr(io.StringIO()) as log:
                self.assertEqual(runtime.host_main("freehand", [], LaunchOptions(tmux=False)), 0)
            self.assertIn("box.browser.enabled globally", log.getvalue())
            self.assertNotIn(browser.FREEHAND_SOCKET, native.call_args.kwargs["env"])
            with contextlib.redirect_stderr(io.StringIO()) as log:
                plan = self.plan(["freehand"])
            self.assertIn("box.browser.enabled globally", log.getvalue())
            self.assertNotIn(browser.FREEHAND_SOCKET, plan.args[4])
            session.assert_not_called()
            prepare.assert_not_called()
        with (mock.patch.object(cli, "effective_config", return_value=overlay),
              mock.patch.object(cli, "_show_notes", return_value={}),
              contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()) as log):
            cli.config_show()
        self.assertIn("box.browser.enabled globally", log.getvalue())
        self.assertEqual(runtime.browser_warnings(overlay, "claude"), [])
        overlay.box.browser.off = True
        self.assertEqual(runtime.browser_warnings(overlay, "freehand"), [])

    def test_joined_box_snapshot_keeps_project_browser_access_distinct_from_freehand_registration(self):
        """A nested launch must not mistake another CLI's project opt-in for a global Freehand grant."""
        spec = runtime.workspace_container_spec(self.workspace, [], runtime.PACKAGE_ROOT, self.config)
        with mock.patch.object(runtime, "image_tool_groups", return_value=None):
            config.apply_box_policy(self.config, runtime.workspace_box_policy(spec))
        with mock.patch.object(project_config, "load", return_value={"box": {"browser": {"enabled": True}}}):
            joined = config.effective_config(self.config)
            path = runtime.session_runtime(joined, runtime_state=spec.runtime_state)
            with mock.patch.dict(os.environ, AGENT_BOX_RUNTIME_CONFIG=str(path)):
                nested = config.effective_config()
        self.assertTrue(nested.box.browser.active())
        self.assertEqual(runtime.browser_warnings(nested, "claude"), [])
        self.assertIn("box.browser.enabled", " ".join(runtime.browser_warnings(nested, "freehand")))

    def test_freehand_browser_uses_only_the_launch_socket_and_opt_out_withholds_it(self):
        """A disabled or management launch cannot reuse a parent session's browser through user environment."""
        from agent_box import browser, browser_client

        key = browser.FREEHAND_SOCKET
        self.config.box.env.set[key] = "/override"
        with (mock.patch.dict(os.environ, {key: "/inherited"}),
              mock.patch.object(browser, "prepare") as prepare,
              mock.patch.object(runtime.shutil, "which", return_value="/fixture/freehand"),
              mock.patch.object(runtime.subprocess, "call", return_value=0) as native):
            for args in ([], ["status"], ["stats"], ["skills"]):
                with self.subTest(args=args):
                    self.config.box.browser.enabled = bool(args)
                    self.assertEqual(runtime.host_main("freehand", args, LaunchOptions(tmux=False)), 0)
                    self.assertNotIn(key, native.call_args.kwargs["env"])
                    plan = self.plan(["freehand", *args])
                    self.assertNotIn(key, plan.args[4])
                    self.assertFalse(any(item.partition("=")[0] == key for item in plan.args[3]))
            prepare.assert_not_called()
        with (mock.patch.dict(os.environ, {}, clear=True),
              mock.patch.object(browser_client, "connect") as connect,
              mock.patch.object(browser_client, "empty_server") as empty):
            browser.main(["freehand"])
            empty.assert_called_once_with()
            connect.assert_not_called()
            os.environ[key] = "/session/mcp.sock"
            browser.main(["freehand"])
            connect.assert_called_once_with(Path("/session/mcp.sock"))

    def test_resume_and_continue_use_private_tmux_handoffs_in_both_modes(self):
        """A shared tmux server must not supply a previous pane's home or session ID."""
        self.session(provider="openai", api_key_env="", api_base="")
        with (mock.patch.object(runtime.sys.stdin, "isatty", return_value=True),
              mock.patch.object(runtime.sys.stdout, "isatty", return_value=True),
              mock.patch.object(runtime, "announce_existing_sessions"),
              mock.patch.object(runtime.TmuxSession, "finish", return_value=0),
              mock.patch.object(runtime, "host_tmux_launch", return_value=0) as tmux):
            for args in (["-c"], ["--continue"], ["--resume"], ["--resume", SESSION_ID]):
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

    def test_nested_launch_keeps_only_granted_provider_keys(self):
        """A shell's assigned and forwarded keys grant billing access. Other inherited keys must not."""
        self.config._freehand_state_mounted = True
        self.config.box.env.forward = ["OPENAI_API_KEY"]
        self.config.box.env.set = {"DEEPSEEK_API_KEY": "fixture-assigned-key", "ANTHROPIC_AUTH_TOKEN": ""}
        flags, shell = runtime.invocation_env(self.config, "shell")
        self.assertIn("DEEPSEEK_API_KEY", flags)
        snapshot = runtime.session_runtime(self.config, runtime_state=runtime.workspace_runtime_state(self.workspace))
        self.assertNotIn("fixture-assigned-key", snapshot.read_text())
        mounted = f"5 1 1:2 / {self.home} rw - ext4 /dev/fixture rw\n".encode()
        with (mock.patch.dict(os.environ, AGENT_BOX_RUNTIME_CONFIG=str(snapshot),
                              ANTHROPIC_API_KEY="inherited", ANTHROPIC_AUTH_TOKEN="inherited",
                              OPENAI_API_KEY="granted", DEEPSEEK_API_KEY=shell["DEEPSEEK_API_KEY"]),
              mock.patch.object(runtime, "launch_config", return_value=runtime.runtime_config_base()),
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
        self.assertEqual(env["DEEPSEEK_API_KEY"], "fixture-assigned-key")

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
