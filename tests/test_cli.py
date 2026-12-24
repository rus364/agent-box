import contextlib
import io
import json
import os
import tempfile
import unittest
import unittest.mock
from pathlib import Path

from agent_box import notify as notify_module
from agent_box import usage as usage_module
from agent_box.cli import notify_command, usage_command
from agent_box.errors import AgentBoxError
from agent_box.launch_options import LaunchOptions, parse, parse_spec


class LaunchOptionParsingTests(unittest.TestCase):
    def test_k3s_is_a_paired_option_before_the_agent(self):
        """Cluster selection is explicit without needing a project settings file."""
        from agent_box.launch_options import help_text
        from test_completion import words
        for flag, enabled in (('--k3s', True), ('--no-k3s', False)):
            options, rest = parse([flag, 'codex'])
            self.assertEqual(options.overrides, {'k3s': enabled})
            self.assertEqual(rest, ['codex'])
            self.assertIn(flag, words('--')[1])
        self.assertIn('--[no-]k3s', help_text())

    def test_agent_arguments_pass_through_untouched(self):
        """Everything after the agent is the agent's, even spellings agent-box also uses."""
        options, rest = parse(["claude", "--model", "opus", "--host", "--mount", "/x", "--review", "off"])
        self.assertEqual(options, LaunchOptions())
        self.assertEqual(rest, ["claude", "--model", "opus", "--host", "--mount", "/x", "--review", "off"])

    def test_double_dash_ends_options_early(self):
        options, rest = parse(["--host", "--", "--review", "always"])
        self.assertTrue(options.host)
        self.assertEqual(rest, ["--review", "always"])

    def test_space_and_equals_forms_are_one_option(self):
        for argv in (["--mount", "/has spaces", "--review", "always"], ["--mount=/has spaces", "--review=always"]):
            with self.subTest(argv=argv):
                options, rest = parse([*argv, "codex"])
                self.assertEqual((options.mounts, options.overrides, rest),
                                 (["/has spaces"], {"review": "always"}, ["codex"]))

    def test_launch_options_shape_this_launch_and_are_not_session_overrides(self):
        """Mounts, env, tmux and KVM describe how to start, so the snapshot never carries them."""
        options, rest = parse(["--host", "--workspace", "/w", "--mount", "/a", "--mount", "/b:ro",
                               "--env", "TZ=UTC", "--env=TOKEN", "--no-tmux", "--no-kvm", "codex"])
        self.assertEqual(options, LaunchOptions(True, "/w", ["/a", "/b:ro"], [("TZ", "UTC"), ("TOKEN", None)],
                                                False, False, {}))
        self.assertEqual(rest, ["codex"])

    def test_session_options_become_overrides_in_one_normalized_form(self):
        options, _ = parse(["--worker", "codex:gpt-5.5:high",
                            "--reviewer", "claude@deepseek:deepseek-v4", "--rounds", "5", "--no-push",
                            "--gh-token", "--no-notify", "--tracker", "HTTPS://Tasks.Example.org/", "--project", "12"])
        self.assertEqual(options.overrides, {
            "worker": "codex:gpt-5.5:high", "reviewer": "claude@deepseek:deepseek-v4",
            "rounds": 5, "push": False, "gh-token": True, "notify": False,
            "tracker": "https://tasks.example.org", "project": "12"})

    def test_invalid_or_repeated_options_fail_before_anything_starts(self):
        """A typo must not start an agent with the intended setting silently missing."""
        for argv in (["--review", "sometimes"], ["--rounds", "0"],
                     ["--reviewer", "gpt:x"], ["--reviewer", "claude"], ["--reviewer", "claude::high"], ["--scout", "codex@Bad:m"],
                     ["--push=yes"], ["--review", "off", "--review", "auto"],
                     ["--mount"], ["--env", "1BAD"], ["--tracker", "ftp://tasks.example.org"]):
            with self.subTest(argv=argv), self.assertRaises(AgentBoxError):
                parse(argv)

    def test_the_first_foreign_option_starts_the_default_agents_arguments(self):
        """`agent-box --host --model x` passes --model to the default agent, so unknown flags end ours."""
        options, rest = parse(["--no-push", "--model", "x", "--review", "off"])
        self.assertEqual((options.overrides, rest), ({"push": False}, ["--model", "x", "--review", "off"]))

    def test_help_stays_a_command(self):
        for flag in ("--help", "-h"):
            self.assertEqual(parse([flag]), (LaunchOptions(), [flag]))

    def test_unsupported_known_efforts_cannot_silently_change_the_requested_model(self):
        """An explicit default disambiguates a model name ending in a reserved effort."""
        for head, suffix in (("codex", "minimal"), ("claude", "ultra"), ("claude@lab", "none"),
                             ("mcode@lab", "max"), ("mcode", "ultra")):
            pin = f"{head}:org/model:{suffix}"
            with self.subTest(pin=pin), self.assertRaisesRegex(AgentBoxError, "append :default"):
                parse_spec("--reviewer", pin)
            literal, = parse_spec("--reviewer", pin + ":default")
            self.assertEqual(literal["model"], "org/model:" + suffix)
        self.assertEqual(parse_spec("--worker", "mcode@lab:org/model:free")[0]["model"], "org/model:free")
        self.assertEqual(parse_spec("--worker", "codex@lab:org/model:minimal")[0]["effort"], "minimal")

    def test_an_effort_suffix_is_optional_and_a_model_may_contain_colons(self):
        """Only a known effort is split off, so provider model IDs such as `name:free` survive."""
        self.assertEqual(parse_spec("--reviewer", "claude:opus:high"),
                         [{"provider": "claude", "model": "opus", "effort": "high", "speed": "inherit", "api_provider": ""}])
        self.assertEqual(parse_spec("--worker", "codex@openrouter:deepseek/v4:free"),
                         [{"provider": "codex", "model": "deepseek/v4:free", "effort": "default", "speed": "inherit", "api_provider": "openrouter"}])


class LaunchOptionDispatchTests(unittest.TestCase):
    def run_main(self, argv):
        from agent_box import cli, project_config, runtime
        with unittest.mock.patch.object(project_config, "load", return_value={}), \
             unittest.mock.patch("sys.argv", ["agent-box", *argv]), \
             unittest.mock.patch.object(runtime, "host_main", return_value=0) as host, \
             unittest.mock.patch.object(runtime, "runtime_main") as box, \
             unittest.mock.patch.object(runtime, "attach_main", return_value=0) as attach, \
             unittest.mock.patch.object(runtime, "host_session_main", return_value=0), \
             unittest.mock.patch.object(cli, "config_show") as show, \
             unittest.mock.patch.object(cli, "die", side_effect=SystemExit(1)) as die:
            try:
                cli.main()
            except SystemExit:
                pass
        return die, (host, box, attach, show)

    def test_version_prints_the_installed_version_without_starting_an_agent(self):
        """A version query must work outside a valid project without preparing or launching a box."""
        from agent_box import cli, project_config, runtime
        for spelling in (["version"], ["--version"], ["-v"], ["-V"], ["--", "version"]):
            with self.subTest(spelling=spelling):
                with unittest.mock.patch("sys.argv", ["agent-box", *spelling]), \
                     unittest.mock.patch("importlib.metadata.version", return_value="2.3.4") as version, \
                     unittest.mock.patch.object(project_config, "load", side_effect=AgentBoxError("broken project")), \
                     unittest.mock.patch("agent_box.upgrades.before_launch") as prepare, \
                     unittest.mock.patch.object(runtime, "runtime_main") as launch, \
                     unittest.mock.patch.object(runtime, "build_image") as build, \
                     contextlib.redirect_stdout(io.StringIO()) as output:
                    cli.main()
                version.assert_called_once_with("agent-box-tool")
                self.assertEqual(output.getvalue(), "2.3.4\n")
                prepare.assert_not_called()
                launch.assert_not_called()
                build.assert_not_called()

    def test_version_refuses_extra_words_instead_of_launching_an_agent(self):
        """The default agent would take the rest as options; `codex -V` stays the way to ask an agent."""
        for argv in (["version", "codex"], ["-v", "codex"], ["--host", "version"], ["--", "version", "x"]):
            with self.subTest(argv=argv):
                die, (host, box, _, _) = self.run_main(argv)
                die.assert_called_once()
                self.assertIn("version", die.call_args.args[0])
                host.assert_not_called()
                box.assert_not_called()
        for argv in (["codex", "-V"], ["claude", "-v"]):
            with self.subTest(argv=argv):
                die, (_, box, _, _) = self.run_main(argv)
                die.assert_not_called()
                self.assertEqual(box.call_args.args[0], argv)

    def test_options_that_cannot_apply_are_refused_instead_of_ignored(self):
        for argv, message in ((["--host", "--mount", "/x", "claude"], "--mount needs a container"),
                              (["--host", "--network=host"], "--network needs a container"),
                              (["--host", "--publish=8080:80"], "--[no-]publish needs a container"),
                              (["--host", "--host-port=5432:15432"], "--host-port needs a container"),
                              (["--host", "--no-host-ports"], "--host-port needs a container"),
                              (["--host", "--no-kvm", "codex"], "--no-kvm needs a container"),
                              (["--review", "always", "config", "show"], "not valid before config"),
                              (["--mount", "/x", "attach"], "not valid before attach")):
            with self.subTest(argv=argv):
                die, calls = self.run_main(argv)
                self.assertIn(message, die.call_args.args[0])
                for call in calls:
                    call.assert_not_called()

    def test_an_unknown_command_is_refused_instead_of_becoming_a_prompt(self):
        """A typo used to start the default agent with the typo as its request."""
        for argv, message in ((["confg"], "unknown command 'confg'; did you mean 'config'?"),
                              (["--host", "fix", "it"], "unknown command 'fix'"),
                              (["--no-push", "hello"], "unknown command 'hello'"),
                              (["ext", "openrouter", "hello"], "unknown command 'hello'")):
            with self.subTest(argv=argv):
                die, calls = self.run_main(argv)
                error = die.call_args.args[0]
                launch = "agent-box ext openrouter" if argv[0] == "ext" else "agent-box"
                self.assertIn(message, error)
                self.assertIn(f"{launch} claude|codex|mcode PROMPT", error)
                self.assertIn(f"{launch} agy --print PROMPT", error)
                for call in calls:
                    call.assert_not_called()

    def test_ext_rejects_empty_or_invalid_provider_names_before_host_or_container_dispatch(self):
        """An empty provider must never turn a named Antigravity launch into a built-in account session."""
        for flags in ([], ["--host"]):
            for name in ("", "bad/name"):
                with (self.subTest(flags=flags, name=name),
                      unittest.mock.patch("agent_box.upgrades.before_launch") as prepare):
                    die, (host, box, _, _) = self.run_main([*flags, "ext", name, "agy"])
                    self.assertIn("valid provider name", die.call_args.args[0])
                    prepare.assert_not_called()
                    host.assert_not_called()
                    box.assert_not_called()

    def test_options_and_named_agents_still_launch(self):
        """Only a bare word is refused: options reach the default agent, a prompt reaches a named one."""
        for argv in ([], ["--continue"], ["claude", "fix it"], ["codex", "--version"],
                     ["ext", "openrouter", "--model", "x"]):
            with self.subTest(argv=argv):
                die, (_, box, _, _) = self.run_main(argv)
                die.assert_not_called()
                box.assert_called_once()

    def test_workspace_reaches_attach(self):
        die, (_, _, attach, _) = self.run_main(["--workspace", "/w", "attach"])
        die.assert_not_called()
        attach.assert_called_once_with([], "/w")

    def test_manual_attachment_can_reach_an_existing_session_with_broken_launch_settings(self):
        """The recovery command targets a running pane using the previously admitted policy."""
        from agent_box import cli, runtime
        with tempfile.TemporaryDirectory(prefix="agent box ") as workspace, contextlib.chdir(workspace):
            Path(".agent-box.json").write_text("{")
            name = "codex-" + "a" * 32
            for host_flags in ([], ["--host"]):
                argv = ["agent-box", *host_flags, "--workspace", workspace]
                with self.subTest(host=bool(host_flags)), \
                     unittest.mock.patch("sys.argv", [*argv, "attach", name]), \
                     unittest.mock.patch.object(runtime, "host_session_main", return_value=0) as host, \
                     unittest.mock.patch.object(runtime, "attach_main", return_value=0) as box, \
                     self.assertRaises(SystemExit) as result:
                    cli.main()
                self.assertEqual(result.exception.code, 0)
                if host_flags:
                    host.assert_called_once_with([name], stop=False, workspace_root=workspace)
                    box.assert_not_called()
                else:
                    box.assert_called_once_with([name], workspace)
                    host.assert_not_called()

                with unittest.mock.patch("sys.argv", [*argv, "codex"]), \
                     unittest.mock.patch.object(runtime, "host_main") as host, \
                     unittest.mock.patch.object(runtime, "runtime_main") as box, \
                     unittest.mock.patch("agent_box.upgrades.before_launch"), \
                     contextlib.redirect_stderr(io.StringIO()) as stderr, self.assertRaises(SystemExit) as result:
                    cli.main()
                self.assertEqual(result.exception.code, 1)
                self.assertIn("Invalid project configuration", stderr.getvalue())
                host.assert_not_called()
                box.assert_not_called()

    def test_missing_box_attachment_reports_its_own_failure_even_if_cleanup_fails(self):
        """Cleanup of a departed box must not hide why an attachment could not start."""
        from agent_box import cli, runtime
        with tempfile.TemporaryDirectory() as workspace, \
             contextlib.chdir(workspace), \
             unittest.mock.patch("sys.argv", ["agent-box", "--workspace", workspace, "attach"]), \
             unittest.mock.patch("sys.stdin.isatty", return_value=True), \
             unittest.mock.patch("sys.stdout.isatty", return_value=True), \
             unittest.mock.patch.object(runtime.host_podman, "require"), \
             unittest.mock.patch.object(runtime, "workspace_transition_lock", return_value=contextlib.nullcontext()), \
             unittest.mock.patch.object(runtime, "inspect_workspace_container", return_value=None), \
             unittest.mock.patch.object(runtime, "release_k3s", side_effect=AgentBoxError("unreadable cleanup settings")), \
             contextlib.redirect_stderr(io.StringIO()) as stderr, self.assertRaises(SystemExit) as result:
            cli.main()
        self.assertEqual(result.exception.code, 1)
        self.assertIn("unreadable cleanup settings", stderr.getvalue())
        self.assertTrue(stderr.getvalue().rstrip().endswith("no running agent-box container for this workspace"))

    def test_help_lists_every_option_and_command(self):
        """The option table renders the help, so nothing can be accepted without being documented."""
        from agent_box import cli
        from agent_box.launch_options import OPTIONS, spelling
        with contextlib.redirect_stdout(io.StringIO()) as output:
            cli.usage_text()
        for option in OPTIONS:
            self.assertIn(spelling(option), output.getvalue())
        self.assertIn("worker, reviewer and sync models", output.getvalue())
        for command in cli.NON_RUNTIME - {"-h", "--help"}:
            self.assertRegex(output.getvalue(), rf"\b{command}\b")


class HostSessionDispatchTests(unittest.TestCase):
    def test_host_attach_and_stop_never_dispatch_to_container_commands(self):
        """The explicit mode must survive CLI dispatch without touching Podman."""
        from agent_box import cli, project_config, runtime
        for command, args in (("attach", ["codex-123"]), ("stop", [])):
            with unittest.mock.patch.object(project_config, "load", return_value={}), \
                 unittest.mock.patch("sys.argv", ["agent-box", "--host", command, *args]), \
                 unittest.mock.patch.object(runtime, "host_session_main", return_value=7) as host, \
                 unittest.mock.patch.object(runtime, "attach_main") as attach, \
                 unittest.mock.patch.object(runtime, "stop_main") as stop, \
                 self.assertRaises(SystemExit) as result:
                cli.main()
            self.assertEqual(result.exception.code, 7)
            host.assert_called_once_with(args, stop=command == "stop", workspace_root="")
            attach.assert_not_called()
            stop.assert_not_called()

    def test_host_without_an_agent_is_left_to_the_default_agent(self):
        """A bare --host is a launch, not an error; the host launch resolves the default."""
        from agent_box import cli, project_config, runtime
        for argv, agent, rest in ((["--host"], None, []), (["--host", "--model", "x"], None, ["--model", "x"]),
                                  (["--host", "codex", "exec"], "codex", ["exec"])):
            with self.subTest(argv=argv), \
                 unittest.mock.patch.object(project_config, "load", return_value={}), \
                 unittest.mock.patch("sys.argv", ["agent-box", *argv]), \
                 unittest.mock.patch.object(runtime, "host_main", return_value=0) as host, \
                 self.assertRaises(SystemExit):
                cli.main()
            self.assertEqual(host.call_args.args[:2], (agent, rest))
            self.assertTrue(host.call_args.args[2].host)

    def test_host_refuses_container_only_commands(self):
        from agent_box import cli, project_config, runtime
        for command in ("shell", "doctor"):
            with self.subTest(command=command), \
                 unittest.mock.patch.object(project_config, "load", return_value={}), \
                 unittest.mock.patch("sys.argv", ["agent-box", "--host", command]), \
                 unittest.mock.patch.object(runtime, "host_main") as host, \
                 unittest.mock.patch.object(cli, "die", side_effect=SystemExit(1)) as die, \
                 self.assertRaises(SystemExit):
                cli.main()
            host.assert_not_called()
            self.assertIn("container-only", die.call_args.args[0])


class TelegramCommandTests(unittest.TestCase):
    def test_config_check_reports_outbound_setup_and_notify_test_sends(self):
        """Checking setup does not send a message or reveal the configured destination."""
        from agent_box import cli, project_config, runtime
        from agent_box.config import Config, NotificationsConfig

        config = Config()
        config.host.notifications = NotificationsConfig(
            enabled=True, telegram_token="fixture-token", telegram_chat_id="fixture-chat",
        )
        output = io.StringIO()
        with (
            unittest.mock.patch.dict(os.environ, {}, clear=True),
            unittest.mock.patch.object(project_config, "load", return_value={}),
            unittest.mock.patch.object(runtime, "inside_box", return_value=False),
            unittest.mock.patch.object(cli, "load_config", return_value=config),
            unittest.mock.patch.object(notify_module, "telegram_send", return_value=True) as send,
            contextlib.redirect_stdout(output),
        ):
            with unittest.mock.patch("sys.argv", ["agent-box", "config", "check"]):
                cli.main()
            send.assert_not_called()
            self.assertIn("configured for outbound delivery", output.getvalue())
            self.assertNotIn("fixture-token", output.getvalue())
            self.assertNotIn("fixture-chat", output.getvalue())

            with unittest.mock.patch("sys.argv", ["agent-box", "notify", "test"]):
                cli.main()
            send.assert_called_once_with(
                "🧪 <b>agent-box</b>\nTest notification",
                credentials=("fixture-token", "fixture-chat"),
                proxy="",
            )
            self.assertIn("test notification sent", output.getvalue())

    def test_notify_menu_preserves_the_first_effective_private_menu(self):
        """A chat inherits custom entries and descriptions, but reply-only commands would be dead ends."""
        from agent_box import cli, runtime
        from agent_box.config import Config, NotificationsConfig

        config = Config()
        config.host.notifications = NotificationsConfig(True, "fixture-token", "123", True, "123")
        scopes = [{"type": "chat", "chat_id": 123}, {"type": "all_private_chats"}, {"type": "default"}]
        base_commands = [
            {"command": "start", "description": "Start existing bot"},
            {"command": "custom", "description": "Existing action"},
            {"command": "screen", "description": "Existing screen description"},
        ]
        reply_only = [
            {"command": "send", "description": "Existing send action"},
            {"command": "allow", "description": "Existing allow action"},
            {"command": "deny", "description": "Existing deny action"},
            {"command": "sessions", "description": "List live agent-box sessions"},
            {"command": "status", "description": "Check the selected session"},
        ]
        custom_retired_names = [
            {"command": "sessions", "description": "Custom session action"},
            {"command": "status", "description": "Custom status action"},
        ]
        with (
            unittest.mock.patch.dict(os.environ, {"HTTPS_PROXY": "http://fixture-proxy"}, clear=True),
            unittest.mock.patch.object(runtime, "inside_box", return_value=False),
            unittest.mock.patch.object(cli, "load_config", return_value=config),
            unittest.mock.patch("builtins.print"),
        ):
            for inherited_from, extra_commands in ((0, []), (0, reply_only), (1, reply_only), (2, reply_only),
                                                    (0, custom_retired_names)):
                kept = base_commands + (custom_retired_names if extra_commands is custom_retired_names else [])
                existing = [*base_commands, *extra_commands]
                with self.subTest(
                    scope=scopes[inherited_from], reply_only=bool(extra_commands),
                ), unittest.mock.patch.object(
                    notify_module, "bot_request", side_effect=[
                        *([{"result": []}] * inherited_from), {"result": existing}, {"result": True},
                    ],
                ) as api:
                    with unittest.mock.patch("sys.argv", ["agent-box", "notify", "menu"]):
                        cli.main()
                    self.assertEqual([call.args[:2] for call in api.call_args_list], [
                        *([("fixture-token", "getMyCommands")] * (inherited_from + 1)),
                        ("fixture-token", "setMyCommands"),
                    ])
                    for call, scope in zip(api.call_args_list[:-1], scopes):
                        self.assertEqual(call.args[2], {"scope": scope})
                    self.assertEqual(api.call_args.args[2]["scope"], scopes[0])
                    self.assertEqual([call.kwargs for call in api.call_args_list],
                                     [{"proxy": "http://fixture-proxy"}] * (inherited_from + 2))
                    commands = api.call_args.args[2]["commands"]
                    self.assertEqual(commands[:len(kept)], kept)
                    self.assertEqual([item["command"] for item in commands[len(kept):]],
                                     ["menu", "usage", "help"])

    def test_notify_menu_guards_settings_and_fails_safely_on_fetch_error(self):
        """An unapproved destination never reaches Telegram, and a failed read prevents a write."""
        from agent_box import cli, runtime
        from agent_box.config import Config, NotificationsConfig

        config = Config()
        with (
            unittest.mock.patch.dict(os.environ, {}, clear=True),
            unittest.mock.patch.object(runtime, "inside_box", return_value=False) as in_box,
            unittest.mock.patch.object(cli, "load_config", return_value=config),
            unittest.mock.patch.object(notify_module, "bot_request") as api,
            contextlib.redirect_stderr(io.StringIO()),
        ):
            for enabled, chat, control, user, container in (
                (False, "123", True, "123", False),
                (True, "123", False, "123", False),
                (True, "-123", True, "123", False),
                (True, "123", True, "456", False),
                (True, "123", True, "123", True),
            ):
                with self.subTest(chat=chat, control=control, user=user, container=container):
                    config.host.notifications = NotificationsConfig(enabled, "fixture-token", chat, control, user)
                    in_box.return_value = container
                    with self.assertRaises(SystemExit):
                        cli.notify_command(["menu"])
                    api.assert_not_called()
            in_box.return_value = False
            api.side_effect = [{"result": []}, None]
            with self.assertRaises(SystemExit):
                cli.notify_command(["menu"])
            self.assertEqual([call.args[1] for call in api.call_args_list], ["getMyCommands", "getMyCommands"])


class NotifyCodexDispatchTests(unittest.TestCase):
    """The Codex Stop hook payload reaches the notification handler unchanged."""

    def test_payload_argument_reaches_notify(self):
        payload = json.dumps({"hook_event_name": "Stop", "cwd": "/work/project"})
        with unittest.mock.patch.object(notify_module, "notify_codex") as notify_codex:
            notify_command(["codex", payload])
        notify_codex.assert_called_once_with(payload)

    def test_stdin_payload_reaches_notify(self):
        payload = json.dumps({"hook_event_name": "Stop", "cwd": "/work/project"})
        with unittest.mock.patch.object(notify_module, "notify_codex") as notify_codex, \
             unittest.mock.patch("sys.stdin") as stdin:
            stdin.read.return_value = payload
            notify_command(["codex"])
        stdin.read.assert_called_once_with()
        notify_codex.assert_called_once_with(payload)

    def test_too_many_payload_arguments_dies(self):
        with self.assertRaises(SystemExit):
            notify_command(["codex", "a", "b"])


class UsageCommandColorTests(unittest.TestCase):
    """Colour separates segments, so only the combined line carries it."""
    def setUp(self):
        from agent_box.usage_config import Layout
        self.layout = Layout({"enabled": ["claude", "codex"]})
        patcher = unittest.mock.patch.object(usage_module, "configured_usage_layout", return_value=self.layout)
        patcher.start()
        self.addCleanup(patcher.stop)


    def _run(self, args: list[str], custom: str = "") -> str:
        self.layout.commands = ({"command:balance": {"name": "Balance", "command": "echo fixture", "enabled": True}}
                                if custom else {})
        out = io.StringIO()
        with (
            unittest.mock.patch.dict(os.environ, {}, clear=True),
            unittest.mock.patch.object(
                usage_module, "claude_usage", return_value="88/59 · 2h29m/4d15h"),
            unittest.mock.patch.object(
                usage_module, "codex_usage", return_value="91/17 · 2h11m/4d9h"),
            unittest.mock.patch.object(usage_module, "_command_usage", return_value=(custom, False)),
            contextlib.redirect_stdout(out),
        ):
            usage_command(args)
        return out.getvalue().rstrip("\n")

    def test_single_provider_output_is_never_colored(self):
        for args in (["claude"], ["codex"]):
            with self.subTest(args=args):
                self.assertNotIn("\x1b[", self._run(args))

    def test_refresh_flags_allow_default_provider_and_any_order(self):
        """Fresh machine output must not require an otherwise optional provider."""
        for args, providers in ((["--json", "--no-cache"], ["codex", "claude"]),
                                (["--no-cache", "codex", "--json"], ["codex"])):
            with self.subTest(args=args), contextlib.redirect_stdout(io.StringIO()), \
                    unittest.mock.patch.object(usage_module, "usage_snapshot", return_value={"fresh": True}) as snapshot:
                usage_command(args)
                self.assertEqual(snapshot.call_args_list,
                                 [unittest.mock.call(p, no_cache=True, allow_refresh=True) for p in providers])

    def test_single_provider_prints_only_the_numbers(self):
        self.assertEqual(self._run(["claude"]), "88/59 · 2h29m/4d15h")

    def test_combined_line_colors_every_segment(self):
        self.assertEqual(self._run(["all"]), usage_module.STATUSLINE_SEPARATOR.join([
            f"\x1b[{usage_module.CLAUDE_COLOR}m88/59 · 2h29m/4d15h{usage_module.COLOR_OFF}",
            f"\x1b[{usage_module.CODEX_COLOR}m91/17 · 2h11m/4d9h{usage_module.COLOR_OFF}",
        ]))

    def test_configured_command_adds_its_own_hue_after_codex(self):
        """Without a provider name, only a distinct hue tells the extra segment apart."""
        self.assertEqual(self._run(["all"], custom="$4.20"), usage_module.STATUSLINE_SEPARATOR.join([
            f"\x1b[{usage_module.CLAUDE_COLOR}m88/59 · 2h29m/4d15h{usage_module.COLOR_OFF}",
            f"\x1b[{usage_module.CODEX_COLOR}m91/17 · 2h11m/4d9h{usage_module.COLOR_OFF}",
            f"\x1b[{usage_module.CUSTOM_COLOR}m$4.20{usage_module.COLOR_OFF}",
        ]))
        self.assertNotIn(usage_module.CUSTOM_COLOR, (usage_module.CONTEXT_COLOR, usage_module.CLAUDE_COLOR,
                                                     usage_module.CODEX_COLOR))

    def test_every_provider_rejects_arguments(self):
        for args in (["claude", "--statusline"], ["codex", "-x"], ["all", "--statusline"]):
            with (
                self.subTest(args=args),
                contextlib.redirect_stderr(io.StringIO()),
                self.assertRaises(SystemExit),
            ):
                self._run(args)

    def test_no_color_disables_the_combined_line_too(self):
        out = io.StringIO()
        with (
            unittest.mock.patch.dict(os.environ, {"NO_COLOR": "1"}, clear=True),
            unittest.mock.patch.object(usage_module, "claude_usage", return_value="a"),
            unittest.mock.patch.object(usage_module, "codex_usage", return_value="b"),
            contextlib.redirect_stdout(out),
        ):
            usage_command(["all"])
        self.assertEqual(out.getvalue().rstrip("\n"), "a │ b")


if __name__ == "__main__":
    unittest.main()
