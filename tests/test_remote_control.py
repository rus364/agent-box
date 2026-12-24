"""Remote startup must never cost a working local CLI or another live session."""
import contextlib
import io
import json
import os
import signal
import socket
import subprocess
import sys
import tempfile
import time
import tomllib
import unittest
from pathlib import Path
from unittest import mock

from agent_box import agent_profiles, codex_settings, config_menu, launch_options, paths, remote_control as rc, runtime
from agent_box import notify_service, telegram_control
from agent_box.config import Config
from agent_box.paths import HOST_LAUNCHER


class RemoteControlTests(unittest.TestCase):
    def test_nested_launch_snapshot_preserves_remote_choices_without_other_host_integrations(self):
        """A new nested launcher must see its captured opt-in settings."""
        config = Config()
        config.agents.claude.remote_control = True
        config.agents.codex.remote_control = True
        config.agents.agy.remote_control = True
        with tempfile.TemporaryDirectory() as temp:
            directory = Path(temp)
            runtime.sync_tracker_runtime(config, directory, policy=True)
            data = json.loads((directory / 'config.json').read_text())
            loaded = Config.from_dict(data)
            self.assertTrue(loaded.agents.claude.remote_control)
            self.assertTrue(loaded.agents.codex.remote_control)
            self.assertTrue(loaded.agents.agy.remote_control)
            self.assertEqual(loaded.agents.codex.native_agent_wait.interval_seconds, 28 * 60)
            self.assertEqual(data['agents']['claude'], {'remote_control': True, 'bypass_permissions': False})
            self.assertEqual(data['usage'], {})

    def test_off_preserves_exact_native_command_for_both_launch_modes(self):
        """Disabled RC must not impose server limitations on profiles or arguments."""
        config = Config.from_dict(Config().to_dict())
        for provider in ('claude', 'codex', 'agy'):
            self.assertFalse(getattr(config.agents, provider).remote_control)
            command = [provider, '-p', 'custom', '--', 'prompt']
            for container in (False, True):
                self.assertEqual(runtime.remote_control_command(command, provider, config, container=container), command)
        config.agents.codex.remote_control = True
        self.assertTrue(Config.from_dict(config.to_dict()).agents.codex.remote_control)
        self.assertFalse(Config.from_dict(config.to_dict()).agents.claude.remote_control)

    def test_managed_and_redirected_calls_never_enable_rc(self):
        """Delegated providers retain their own route, even inside an RC session."""
        with mock.patch.object(runtime.sys.stdin, 'isatty', return_value=True), \
             mock.patch.object(runtime.sys.stdout, 'isatty', return_value=True):
            for provider, args in [('claude', ['-p', 'prompt']), ('claude', ['--bg']),
                                   ('claude', ['auth', 'status']), ('codex', ['exec', 'prompt']),
                                   ('codex', ['remote-control', 'start']), ('codex', ['--help'])]:
                self.assertFalse(runtime.remote_control_invocation(provider, args))
        with mock.patch.object(runtime.sys.stdin, 'isatty', return_value=False):
            self.assertFalse(runtime.remote_control_invocation('codex', []))

    def test_session_fallback_only_consumes_checkout_handoffs_for_codex(self):
        """Antigravity already has its native Git grant, while Codex grants handoffs only on fallback."""
        config = Config()
        config.agents.agy.remote_control = config.agents.codex.remote_control = True
        git_dir = Path("/fixture/main/.git")
        handoffs = (Path("/fixture/workflow/workspaces/checkout"), Path("/fixture/workflow/plan-sync/checkout"))
        for container in (False, True):
            for provider, roots, native in (("agy", (git_dir,), ["agy", "--add-dir", str(git_dir), "prompt"]),
                                            ("codex", handoffs, ["codex", "prompt"])):
                with (self.subTest(provider=provider, container=container),
                      mock.patch.object(rc, "codex_commands", side_effect=rc.Unavailable("fixture fallback")),
                      mock.patch.object(rc, "agy_preflight", side_effect=rc.Unavailable("fixture fallback")) as preflight,
                      mock.patch.object(rc, "wait_for_client", return_value=19) as client,
                      mock.patch.dict(os.environ, {}, clear=True), contextlib.redirect_stderr(io.StringIO())):
                    command = runtime.remote_control_command(native, provider, config, container=container,
                                                             fallback_roots=roots)
                    session = runtime.helper_arguments(command, container=container)
                    self.assertEqual(session[0], "_session")
                    self.assertEqual(rc.main(session[1:]), 19)
                    if provider == "agy":
                        preflight.assert_called_once_with(native[0])
                        client.assert_called_once_with(native)
                    else:
                        namespace = {"AGENT_BOX_WORKFLOW_STATE": "/fixture/workflow",
                                     "AGENT_BOX_HANDOFF_DIR": str(handoffs[0])}
                        client.assert_called_once_with(["codex", "--add-dir", str(handoffs[0]),
                                                        "--add-dir", str(handoffs[1]), "prompt"], env=namespace)

    def test_agy_native_remote_control_preserves_prompt_and_explicit_flag(self):
        """The launch flag belongs before the separator and only on eligible new sessions."""
        with mock.patch.object(rc.agy, "api_key_billing", return_value=False):
            for args in (["prompt"], ["-log-file", "-settings=other.json"], ["-log-file", "-remote-control=false"]):
                command = ["agy", *args, "--", "-resume=id", "-remote-control=false"]
                with self.subTest(command=command):
                    self.assertEqual(rc.agy_command(command), ["agy", *args, "--remote-control", *command[-3:]])
            for dash in ("-", "--"):
                for option in ("remote-control", "remote-control=false"):
                    explicit = ["agy", dash + option, "--settings", "user.json"]
                    with self.subTest(explicit=explicit):
                        self.assertIs(rc.agy_command(explicit), explicit)
                for args in (["resume=id"], ["conversation", "id"], ["r", "id"], ["continue"], ["c"],
                             ["settings", "user.json"], ["settings=other.json"], ["remote-agent"]):
                    command = ["agy", dash + args[0], *args[1:]]
                    with self.subTest(command=command), self.assertRaises(rc.Unavailable):
                        rc.agy_command(command)
        with tempfile.TemporaryDirectory() as temp, mock.patch.object(paths, "CONTAINER_AGY_ROOT", Path(temp)), \
                mock.patch.dict(os.environ, {"GEMINI_API_KEY": "private"}, clear=True):
            settings = paths.agy_settings_path()
            settings.parent.mkdir()
            settings.write_text('{"modelProvider": "gemini"}')
            with self.assertRaisesRegex(rc.Unavailable, "Google OAuth"):
                rc.agy_command(["agy"])

    def test_agy_remote_control_accepts_help_on_either_stream_and_requires_login(self):
        """Antigravity writes help to stderr and must still pass both checks before enabling Remote Control."""
        with tempfile.TemporaryDirectory() as temp:
            executable = Path(temp) / "agy"
            probes = Path(temp) / "probes"
            executable.write_text(r'''#!/bin/sh
printf '%s\n' "$*" >> "$AGY_TEST_PROBES"
case "$*" in
    --help)
        printf 'private help text %s\n' "$AGY_TEST_OPTION" >&"$AGY_TEST_HELP_FD"
        exit "$AGY_TEST_HELP_STATUS" ;;
    'login --status')
        printf 'private login text\n'
        printf 'private login diagnostic\n' >&2
        exit "$AGY_TEST_LOGIN_STATUS" ;;
    *) exit 2 ;;
esac
''')
            executable.chmod(0o700)
            command = [str(executable), "prompt"]
            for help_fd, option, help_status, login_status, reason in (
                (2, "--remote-control", 0, 0, ""),
                (1, "--remote-control", 0, 0, ""),
                (2, "--remote-control", 0, 1, "requires agy login"),
                (2, "--mode", 0, 0, "does not advertise --remote-control"),
                (2, "--remote-control", 1, 0, "does not advertise --remote-control"),
            ):
                probes.write_text("")
                env = {"AGY_TEST_PROBES": str(probes), "AGY_TEST_OPTION": option,
                       "AGY_TEST_HELP_FD": str(help_fd), "AGY_TEST_HELP_STATUS": str(help_status),
                       "AGY_TEST_LOGIN_STATUS": str(login_status)}
                with (self.subTest(help_fd=help_fd, option=option, help_status=help_status, login_status=login_status),
                      mock.patch.dict(os.environ, env, clear=True),
                      mock.patch.object(rc, "wait_for_client", return_value=19) as client,
                      contextlib.redirect_stdout(io.StringIO()) as stdout,
                      contextlib.redirect_stderr(io.StringIO()) as stderr):
                    self.assertEqual(rc.main(["agy", *command]), 19)
                    client.assert_called_once_with(command if reason else [*command, "--remote-control"])
                    expected_probes = ["--help"]
                    if not help_status and option == "--remote-control":
                        expected_probes.append("login --status")
                    self.assertEqual(probes.read_text().splitlines(), expected_probes)
                    self.assertEqual(stdout.getvalue(), "")
                    if reason:
                        self.assertIn(reason, stderr.getvalue())
                        self.assertNotIn("private", stderr.getvalue())
                    else:
                        self.assertEqual(stderr.getvalue(), "")

    def test_agy_remote_control_launch_options_and_interactive_route(self):
        """Host and workspace launches share the opt-in without wrapping management commands."""
        config = Config()
        for option, enabled in (("--remote-control", True), ("--no-remote-control", False)):
            options, args = launch_options.parse([option, "agy"])
            launch_options.apply(config, options.overrides)
            self.assertEqual(args, ["agy"])
            self.assertIs(config.agents.agy.remote_control, enabled)
        with (mock.patch.object(runtime.sys.stdin, "isatty", return_value=True),
              mock.patch.object(runtime.sys.stdout, "isatty", return_value=True)):
            self.assertTrue(runtime.remote_control_invocation("agy", []))
            self.assertFalse(runtime.remote_control_invocation("agy", ["login"]))
            self.assertFalse(runtime.remote_control_invocation("agy", ["-p", "prompt"]))

    def test_agy_session_helper_preserves_normal_and_signalled_exit_status(self):
        """With no PTY observer, the helper still reports signals in shell exit status form."""
        for script, expected in (("raise SystemExit(7)", 7),
                                 ("import os, signal; os.kill(os.getpid(), signal.SIGTERM)", 143)):
            with self.subTest(expected=expected):
                result = subprocess.run([sys.executable, "-m", "agent_box", "_session", "agy", "--notify-only",
                                         sys.executable, "-c", script], stdin=subprocess.DEVNULL,
                                        capture_output=True, timeout=5)
                self.assertEqual(result.returncode, expected, result.stderr.decode())

    def test_claude_prompt_integrations_and_separator_keep_their_arguments(self):
        """Optional RC names must not swallow the prompt or variadic MCP values."""
        command = ['claude', 'prompt', '--channels', 'plugin:telegram', '--mcp-config', 'one', 'two', '--', 'literal']
        with mock.patch.dict(os.environ, {}, clear=True):
            self.assertEqual(rc.claude_command(command), [*command[:-2], '--remote-control', '--', 'literal'])
            named = ['claude', '--remote-control', 'named', 'prompt']
            self.assertEqual(rc.claude_command(named), named)

    def test_claude_settings_resume_and_custom_auth_preserve_native_behavior(self):
        """Do not rewrite settings or take control away from an existing conversation."""
        with mock.patch.dict(os.environ, {}, clear=True):
            for args in (['--settings', '{"env":{"TOKEN":"private"}}'], ['--resume', 'id'], ['--continue']):
                with self.assertRaises(rc.Unavailable):
                    rc.claude_command(['claude', *args])
        with mock.patch.dict(os.environ, {'ANTHROPIC_BASE_URL': 'https://custom.invalid'}, clear=True):
            with self.assertRaises(rc.Unavailable):
                rc.claude_command(['claude'])

    def test_claude_auth_capability_failures_keep_original_command(self):
        """A configured checkbox must not turn a usable local CLI into a login failure."""
        help_result = subprocess.CompletedProcess([], 0, b'--remote-control [name]')
        accounts = ({'loggedIn': False, 'authMethod': 'none'},
                    {'loggedIn': True, 'authMethod': 'api_key', 'apiProvider': 'firstParty'},
                    {'loggedIn': True, 'authMethod': 'claude.ai', 'apiProvider': 'firstParty'})
        for account in accounts:
            with self.subTest(account=account), mock.patch.dict(os.environ, {rc.host_k3s.CHILD_ENV: "owner"}, clear=True), \
                 mock.patch.object(rc.subprocess, 'run', side_effect=[help_result, subprocess.CompletedProcess([], 0, json.dumps(account).encode())]) as probe, \
                 mock.patch.object(rc, 'wait_for_client', return_value=23) as launch, \
                 contextlib.redirect_stderr(io.StringIO()):
                self.assertEqual(rc.main(['claude', 'claude', 'prompt']), 23)
                for call in probe.call_args_list:
                    self.assertNotIn(rc.host_k3s.CHILD_ENV, call.kwargs["env"])
                expected = ['claude', 'prompt']
                if account.get('authMethod') == 'claude.ai':
                    expected.append('--remote-control')
                launch.assert_called_once_with(expected)

    def test_server_receives_mcp_agent_and_model_overrides_with_explicit_cwd(self):
        """The TUI's narrow remote config transport must not drop integrations."""
        with tempfile.TemporaryDirectory() as temp:
            command = ['codex', '-c', 'mcp_servers.browser.command="playwright"',
                       '-c', 'agents.worker.model="worker-model"', '--model', 'chosen',
                       '-c', 'model="lower-priority"', '--enable', 'multi_agent',
                       '--dangerously-bypass-approvals-and-sandbox', '--cd', temp,
                       '--image', 'image.png', 'prompt', '--', '--literal']
            server, client, cwd = rc.codex_commands(command)
            self.assertEqual(cwd, Path(temp))
            self.assertIn('mcp_servers.browser.command="playwright"', server)
            self.assertIn('agents.worker.model="worker-model"', server)
            self.assertGreater(server.index('model="chosen"'), server.index('model="lower-priority"'))
            self.assertIn('approval_policy="never"', server)
            self.assertIn('features."multi_agent"=true', server)
            self.assertEqual(client[-4:], ['--cd', temp, '--', '--literal'])
            self.assertIn('image.png', client)

    def test_remote_config_text_is_toml_codex_can_parse(self):
        """The RC transport hands Codex TOML text, so it needs the TOML escaper.

        An astral feature name or an option value carrying DEL used to render
        through JSON escaping that TOML rejects, which fails before Codex ever
        sees the flag.
        """
        server, _client, _cwd = rc.codex_commands(
            ['codex', '--enable', '🚀', '--model', 'mod\x7fel', 'prompt'])
        values = [server[index + 1] for index, arg in enumerate(server) if arg == '-c']
        self.assertTrue(any('🚀' in value for value in values))
        for value in values:
            with self.subTest(value=value):
                tomllib.loads(value)

    def test_incompatible_codex_options_keep_original_launch(self):
        """Profiles and unsupported CLI features must remain available without RC."""
        for args in (['-p', 'provider'], ['--profile=work'], ['--remote', 'unix:///user'],
                     ['--oss'], ['--no-daemon'], ['--future-flag'], ['resume', 'id'], ['--worktree'], ['--add-dir', '/data']):
            with self.subTest(args=args), mock.patch.object(rc, 'wait_for_client', return_value=23) as run, \
                 contextlib.redirect_stderr(io.StringIO()) as output:
                command = ['codex', *args]
                self.assertEqual(rc.run_codex(command), 23)
                run.assert_called_once_with(command)
                self.assertIn('ordinary launch', output.getvalue())

    def test_only_explicit_codex_remote_control_requests_a_startup_wait(self):
        """The host and box wrappers share the same opt-in and pairing policy."""
        config = Config()
        config.agents.codex.remote_control = config.agents.claude.remote_control = True
        for container in (False, True):
            for provider in ("codex", "claude"):
                with self.subTest(container=container, provider=provider):
                    command = [provider, "prompt"]
                    automatic = runtime.remote_control_command(command, provider, config, container=container)
                    explicit = runtime.remote_control_command(command, provider, config, container=container,
                                                              wait_for_connection=True)
                    self.assertNotIn("--wait-for-connection", automatic)
                    if provider == "codex":
                        self.assertEqual(explicit[explicit.index("_session") + 1:],
                                         ["codex", "--wait-for-connection", *command])
                    else:
                        self.assertEqual(explicit, automatic)

    def test_only_the_local_remote_control_fallback_uses_the_requested_daemon_probe(self):
        """Remote Control receives the original options, and the local fallback can isolate Stop hooks."""
        config = Config()
        config.agents.codex.remote_control = True
        for container in (True, False):
            for isolate in (True, False):
                command = ["codex", "--profile", "work"]
                wrapped = runtime.remote_control_command(
                    command, "codex", config, container=container, codex_no_daemon=isolate)
                with (mock.patch.object(rc, "codex_commands", side_effect=rc.Unavailable("fixture fallback")) as remote,
                      mock.patch.object(rc, "wait_for_client", return_value=0) as launch,
                      mock.patch("agent_box.herdr.codex_args", return_value=["codex", "--no-daemon", *command[1:]]) as probe,
                      contextlib.redirect_stderr(io.StringIO())):
                    rc.main(wrapped[wrapped.index("_session") + 1:])
                    remote.assert_called_once_with(command)
                    self.assertEqual(probe.called, isolate)
                    self.assertEqual("--no-daemon" in launch.call_args.args[0], isolate)

    def test_local_fallback_alone_receives_checkout_handoff_grants(self):
        """Failure to start Remote Control must preserve the privileges of the actual local session."""
        config = Config()
        config.workflow.enabled = True
        config.agents.codex.remote_control = True
        with tempfile.TemporaryDirectory() as temp, contextlib.chdir(temp):
            root = Path(temp) / "project"
            subprocess.run(["git", "init", "-q", str(root)], check=True)
            state = Path(temp) / "state"
            (root / ".agent-box.json").write_text('{"version":2,"tracker":{"project":"1","provider":"github",'
                                                 '"connections":{"github":{"url":"https://api.github.com"}}}}')
            grants = runtime.codex_workflow_storage(config, [], root, state)
            cmd = runtime.remote_control_command(["codex", "--profile", "work"], "codex", config,
                                                 container=True, fallback_roots=grants)
            with mock.patch.object(rc, "wait_for_client", return_value=0) as launch, \
                    contextlib.redirect_stderr(io.StringIO()):
                rc.main(cmd[cmd.index("_session") + 1:])
            command = launch.call_args.args[0]
            grants = [Path(command[i + 1]) for i, arg in enumerate(command) if arg == "--add-dir"]
            self.assertEqual(grants, [state / path for path in runtime.workflow_state.checkout_directories(root)])
            self.assertTrue(all(path.is_dir() for path in grants))
            self.assertEqual(command[-2:], ["--profile", "work"])
            self.assertEqual(launch.call_args.kwargs["env"][runtime.workflow_state.HANDOFF_DIR_ENV], str(grants[0]))

    def test_shadowed_workflow_mount_stays_ineligible_on_local_fallback(self):
        """The wrapper cannot rediscover a grant refused by the host mount plan."""
        state = runtime.CONTAINER_WORKFLOW_STATE
        source = runtime.workflow_mount_source({state: (Path("/host/workflow"), False),
                                               state / "workspaces": (Path("/other"), False)}, Path.cwd(),
                                               (Path.cwd(), Path.cwd() / ".git", Path.cwd() / ".git"))
        self.assertIsNone(source)
        config = Config()
        config.workflow.enabled = config.agents.codex.remote_control = True
        command = ["codex", "--profile", "work"]
        wrapper = runtime.remote_control_command(command, "codex", config, container=True, fallback_roots=[])
        with mock.patch.object(rc, "wait_for_client", return_value=0) as launch, \
                mock.patch("agent_box.runtime.codex_workflow_storage", side_effect=AssertionError("recomputed grants")), \
                contextlib.redirect_stderr(io.StringIO()):
            rc.main(wrapper[wrapper.index("_session") + 1:])
        launch.assert_called_once_with(command)

    def test_new_remote_threads_keep_explicit_permissions_on_both_clients(self):
        """TUI thread/start overrides server defaults, so it must retain requested rights."""
        for args in (['--sandbox', 'read-only', '-a', 'never'], ['--full-auto'],
                     ['--dangerously-bypass-approvals-and-sandbox'],
                     ['-c', 'approval_policy=never', '--config', '"sandbox_mode"="read-only"'],
                     ['-c', 'permissions.custom.allow=["read"]', '-c', 'network.proxy="local"'],
                     ['-c', 'sandbox_workspace_write.network_access=true']):
            with self.subTest(args=args):
                server, client, _ = rc.codex_commands(['codex', *args, '--model', 'chosen', 'prompt'])
                self.assertEqual(client[1:1 + len(args)], args)
                self.assertEqual(client[1 + len(args):], ['--model', 'chosen', 'prompt', '--cd', str(Path.cwd())])
                self.assertIn('-c', server)
        server, client, _ = rc.codex_commands(['codex', '-c', 'tui.theme="dark"', '--', '-a'])
        self.assertIn('tui.theme="dark"', client)
        self.assertEqual(client[-2:], ['--', '-a'])

    def test_pairing_uses_registered_clients_not_connected_transport(self):
        """Transport connection alone does not prove a phone has paired."""
        status = {'status': 'connected', 'environmentId': 'env'}
        for data, paired in (([{'clientId': 'phone'}], True), ([], False),
                             ([{}, {'clientId': ''}, {'clientId': 12}], False), (None, None)):
            rpc = mock.Mock()
            rpc.call.return_value = {'data': data}
            with self.subTest(data=data), contextlib.redirect_stderr(io.StringIO()) as output:
                self.assertIs(rc.paired_client(rpc, status), paired)
                rpc.call.reset_mock()
                rpc.call.side_effect = [{'data': data}, {'manualPairingCode': 'TEST-CODE'}]
                self.assertTrue(rc.pairing_notice(rpc, status))
                self.assertEqual('Pairing code:' in output.getvalue(), not paired)
                rpc.call.assert_any_call('remoteControl/client/list', {'environmentId': 'env', 'limit': 1},
                                         timeout=None)
                self.assertEqual(rpc.call.call_count, 1 if paired else 2)

    def test_explicit_pairing_abandons_rpc_after_client_list_timeout(self):
        """A timed-out client lookup can leave the WebSocket out of sync before pairing."""
        status = {'status': 'connected', 'environmentId': 'env'}
        for check in (rc.paired_client, rc.pairing_notice):
            with self.subTest(check=check.__name__):
                rpc = mock.Mock()
                timeout = rc.Unavailable(rc.RPC_TIMEOUT_MESSAGE)
                rpc.call.side_effect = timeout
                with self.assertRaises(rc.Unavailable) as raised:
                    check(rpc, status, deadline=None)
                self.assertIs(raised.exception, timeout)
                rpc.call.assert_called_once_with('remoteControl/client/list', {'environmentId': 'env', 'limit': 1},
                                                 timeout=None)

    def test_automatic_pairing_uses_the_remaining_probe_time_for_each_request(self):
        """A slow client lookup leaves less time to request a pairing code."""
        status = {'status': 'connected', 'environmentId': 'env'}
        rpc = mock.Mock()
        rpc.call.side_effect = [{'data': []}, {'manualPairingCode': 'TEST-CODE'}]
        with mock.patch.object(rc.time, 'monotonic', side_effect=[1.5, 1.75]), \
                contextlib.redirect_stderr(io.StringIO()):
            self.assertTrue(rc.pairing_notice(rpc, status, deadline=2))
        self.assertEqual(rpc.call.call_args_list, [
            mock.call('remoteControl/client/list', {'environmentId': 'env', 'limit': 1}, timeout=0.5),
            mock.call('remoteControl/pairing/start', {'manualCode': True}, timeout=0.25),
        ])

    def test_offline_transport_has_a_bounded_wait_and_actionable_diagnostic(self):
        """A broken VPN must still allow local work without blaming account eligibility."""
        rpc = mock.Mock()
        rpc.call.return_value = {'status': 'errored'}
        with mock.patch.object(rc.time, 'monotonic', side_effect=[0, 0, rc.CONNECT_TIMEOUT]), \
             mock.patch.object(rc.time, 'sleep'), contextlib.redirect_stderr(io.StringIO()):
            with self.assertRaisesRegex(rc.Unavailable, 'phone access is unavailable.*network/VPN'):
                rc.connected_status(rpc)

        rpc.call.assert_called_once_with('remoteControl/status/read', {}, timeout=rc.CONNECT_TIMEOUT)

    def test_disabled_transport_does_not_wait_for_network_recovery(self):
        """Disabled or unsupported RC states are not transient connection failures."""
        rpc = mock.Mock()
        rpc.call.return_value = {'status': 'disabled'}
        with mock.patch.object(rc.time, 'sleep') as sleep:
            with self.assertRaisesRegex(rc.Unavailable, 'account/configuration'):
                rc.connected_status(rpc)
            sleep.assert_not_called()

    def test_unknown_pairing_still_offers_a_separated_code(self):
        """An unavailable client list must not claim the phone is unpaired."""
        for status in ({'status': 'connecting'}, {'status': 'connected', 'environmentId': 'env'}):
            rpc = mock.Mock()
            rpc.call.side_effect = ([rc.Unavailable('unsupported')] if 'environmentId' in status else []) + [
                {'manualPairingCode': 'TEST-CODE'}]
            with self.subTest(status=status), contextlib.redirect_stderr(io.StringIO()) as output:
                rc.pairing_notice(rpc, status)
                self.assertIn('--- Codex Remote Control ---\nPairing code: TEST-CODE\n', output.getvalue())
                self.assertIn('if this device needs pairing.', output.getvalue())
                self.assertTrue(output.getvalue().endswith('----------------------------\n\n'))


class NativeCodexDaemonTests(unittest.TestCase):
    def test_host_apply_disables_native_remote_control_only_for_the_saved_opt_in(self):
        """Host apply uses the effective home without registering the daemon as a cluster child."""
        config = Config()
        with tempfile.TemporaryDirectory() as temp, contextlib.ExitStack() as stack:
            home = Path(temp) / 'codex'
            stack.enter_context(mock.patch.object(paths, "FREEHAND_HOME", Path(temp) / ".freehand"))
            stack.enter_context(mock.patch.multiple(
                runtime, CODEX_HOME=home, CLAUDE_HOME=Path(temp) / 'claude',
                AGENT_SKILLS_DIR=Path(temp) / 'skills', MANAGED_SKILLS_SOURCE=Path(temp) / 'shipped',
                NOTIFY_CREDENTIALS=Path(temp) / 'notify.json',
                ensure_state_dirs=mock.DEFAULT, sync_tracker_runtime=mock.DEFAULT,
                sync_managed_skills=mock.DEFAULT, claude_skill_links=mock.DEFAULT,
            ))
            for module, name in ((codex_settings, 'retire_notify'), (runtime, 'apply_desktop_settings'),
                                 (runtime.mcode_bridge, 'cleanup_profiles'), (agent_profiles, 'sync')):
                stack.enter_context(mock.patch.object(module, name, return_value=[]))
            stack.enter_context(mock.patch.dict(os.environ, {'CODEX_HOME': '/unused',
                                                              rc.host_k3s.CHILD_ENV: 'owner'}, clear=True))
            executable = '/test/bin/codex'
            which = stack.enter_context(mock.patch.object(rc.shutil, 'which', return_value=executable))
            popen = stack.enter_context(mock.patch.object(rc.subprocess, 'Popen'))
            process = popen.return_value
            process.wait.return_value = 0
            stop = stack.enter_context(mock.patch.object(rc, 'stop'))

            config.agents.codex.remote_control = True
            report = runtime.apply_config(config)
            which.assert_called_once_with('codex')
            popen.assert_called_once_with([executable, 'app-server', 'daemon', 'disable-remote-control'],
                                          stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                          start_new_session=True, env={'CODEX_HOME': str(home)})
            process.wait.assert_called_once_with(timeout=10)
            stop.assert_called_once_with(process, group=True)
            self.assertIn('disabled native Codex daemon Remote Control', '\n'.join(report))

            stop.reset_mock()
            process.wait.side_effect = subprocess.TimeoutExpired(executable, 10, stderr=b'private diagnostic')
            warning = '\n'.join(runtime.apply_config(config))
            stop.assert_called_once_with(process, group=True)
            self.assertIn('warning: could not disable native Codex daemon Remote Control', warning)
            self.assertNotIn('private diagnostic', warning)

            which.reset_mock()
            popen.reset_mock()
            runtime.apply_config(config, session=True)
            config.agents.codex.remote_control = False
            runtime.apply_config(config)
            which.assert_not_called()
            popen.assert_not_called()

    def test_missing_codex_skips_reconciliation(self):
        """A box-only Codex installation needs no host daemon change."""
        with mock.patch.object(rc.shutil, 'which', return_value=None), \
             mock.patch.object(rc.subprocess, 'Popen') as popen:
            self.assertEqual(rc.reconcile_native_daemon(Path('/test/codex')), [])
            popen.assert_not_called()

    def test_daemon_failure_produces_a_static_warning(self):
        """CLI failures must leave apply usable without exposing raw diagnostics."""
        executable = '/test/codex'
        for failure in (1, OSError('private diagnostic')):
            with self.subTest(failure=failure), \
                 mock.patch.object(rc.shutil, 'which', return_value=executable), \
                 mock.patch.object(rc.subprocess, 'Popen') as popen, \
                 mock.patch.object(rc, 'stop'):
                if isinstance(failure, OSError):
                    popen.side_effect = failure
                else:
                    popen.return_value.wait.return_value = failure
                report = rc.reconcile_native_daemon(Path('/test/codex'))
                self.assertEqual(len(report), 1)
                self.assertIn('warning:', report[0])
                self.assertIn('codex app-server daemon disable-remote-control', report[0])
                self.assertNotIn('private diagnostic', report[0])

    def test_daemon_timeout_stops_launcher_and_child_in_their_own_session(self):
        """A hung npm-style launcher must leave a separately managed daemon alive."""
        with tempfile.TemporaryDirectory() as temp:
            home = Path(temp)
            executable = home / 'codex'
            pids = home / 'pids'
            executable.write_text('#!' + sys.executable + '\n' + """
import os
import signal
import sys
import time
from pathlib import Path

previous = signal.signal(signal.SIGTERM, signal.SIG_IGN)
child = os.fork()
if child == 0:
    time.sleep(60)
else:
    signal.signal(signal.SIGTERM, previous)
    Path(os.environ['CODEX_HOME'], 'pids').write_text(f'{os.getpid()} {child}\\n')
    print('private diagnostic', file=sys.stderr, flush=True)
    os.waitpid(child, 0)
""")
            executable.chmod(0o700)
            other = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'], start_new_session=True)
            self.addCleanup(other.wait)
            self.addCleanup(other.kill)

            try:
                with mock.patch.object(rc.shutil, 'which', return_value=str(executable)):
                    report = rc.reconcile_native_daemon(home)
                self.assertEqual(report, ["warning: could not disable native Codex daemon Remote Control. "
                                          "If Remote Control conflicts, run codex app-server daemon disable-remote-control"])
                parent, child = map(int, pids.read_text().split())
                with self.assertRaises(ProcessLookupError):
                    os.kill(parent, 0)
                stat_path = Path(f'/proc/{child}/stat')
                deadline = time.monotonic() + 2
                while time.monotonic() < deadline:
                    try:
                        if stat_path.read_text().rsplit(')', 1)[1].split()[0] == 'Z':
                            break
                    except FileNotFoundError:
                        break
                    time.sleep(.02)
                else:
                    self.fail('Daemon command child remained running after timeout')
                self.assertIsNone(other.poll())
            finally:
                with contextlib.suppress(FileNotFoundError, ProcessLookupError):
                    _, child = map(int, pids.read_text().split())
                    if os.fsencode(executable) in Path(f'/proc/{child}/cmdline').read_bytes().split(b'\0'):
                        os.kill(child, signal.SIGKILL)

    def test_config_help_explains_the_native_daemon_tradeoff(self):
        """Users need the restoration command before turning on agent-box Remote Control."""
        help_text = config_menu.help_for(('agents', 'codex', 'remote_control'))
        self.assertIn('host config apply disables Remote Control on the native Codex daemon', help_text)
        self.assertIn('codex app-server daemon enable-remote-control', help_text)


FAKE_CODEX = r'''
import base64, hashlib, json, os, signal, socket, subprocess, sys, time
from pathlib import Path
from threading import Lock, Thread
home = Path(os.environ['CODEX_HOME'])
args = sys.argv[1:]
states = iter(os.environ.get('RC_TEST_STATUSES', 'connected').split(','))
state = 'connected'
state_lock = Lock()

def event(kind, **values):
    with (home / 'events').open('a') as stream:
        stream.write(json.dumps(dict(kind=kind, pid=os.getpid(), args=args, **values)) + '\n')

def thread_fixture():
    path = home / 'thread.json'
    return json.loads(path.read_text()) if path.exists() else {}

def response(message, connection_id=None):
    global state
    method = message.get('method')
    if method == 'initialized': return None
    if method == 'initialize': result = {'userAgent':'fake'}
    elif method == 'config/read': result = {'config': {'model_provider':os.environ.get('RC_TEST_PROVIDER', 'openai')}}
    elif method == 'account/read': result = {'account': {'type':os.environ.get('RC_TEST_ACCOUNT', 'chatgpt')}}
    elif method == 'remoteControl/status/read':
        release = os.environ.get('RC_TEST_RELEASE_FILE')
        with state_lock:
            state = 'connected' if release and Path(release).exists() else next(states, state)
            result = {'status':state, 'environmentId':'test-env'}
            event('status', state=state, connection_id=connection_id)
        if os.environ.get('RC_TEST_BLOCK_STATUS'):
            while True: time.sleep(.1)
    elif method == 'remoteControl/client/list':
        current_state = state
        event('client-list', state=current_state, connection_id=connection_id)
        if current_state != 'connected' or os.environ.get('RC_TEST_LIST_FAIL'):
            return {'id':message['id'], 'error':{'message':'could not list clients'}}
        result = {'data': [{'clientId':'test-phone'}] if os.environ.get('RC_TEST_PAIRED') else []}
    elif method == 'remoteControl/pairing/start':
        current_state = state
        event('pairing', state=current_state, connection_id=connection_id)
        if current_state != 'connected': return {'id':message['id'], 'error':{'message':'not connected'}}
        if os.environ.get('RC_TEST_PAIR_FAIL'): return {'id':message['id'], 'error':{'message':'secret-not-for-output'}}
        result = {'manualPairingCode':'TEST-CODE'}
    elif method == 'thread/loaded/list':
        assert message['params'] == {}
        fixture = thread_fixture()
        if fixture.get('disconnect'):
            raise ConnectionResetError
        result = fixture.get('loaded', {'data': ['tui']})
    elif method == 'thread/read':
        event('thread_read', params=message['params'], connection_id=connection_id)
        thread_id = message['params']['threadId']
        extra = {'ephemeral': True, 'threadSource': 'thread_title'} if thread_id == 'title' else {}
        result = {'thread': {'id': thread_id, 'status': thread_fixture().get('status', {'type': 'idle'}), **extra}}
    elif method == 'thread/resume':
        event('subscribed', params=message['params'], connection_id=connection_id)
        result = {'thread': {'id': message['params']['threadId']}}
    elif method == 'turn/start':
        params = message['params']
        event('turn_request', params=params)
        mode = thread_fixture().get('start')
        if mode == 'reject':
            return {'id': message['id'], 'error': {'message': 'refused'}}
        event('turn_accepted', text=params['input'][0]['text'], connection_id=connection_id)
        if mode == 'disconnect':
            raise ConnectionResetError
        result = {'turn': {'id': 'turn-1', 'status': 'inProgress'}}
    else: return {'id':message['id'], 'error':{'message':'secret-not-for-output'}}
    return {'id':message['id'], 'result':result}

def send_message(connection, message):
    payload = json.dumps(message).encode()
    length = bytes([len(payload)]) if len(payload)<126 else b'\x7e'+len(payload).to_bytes(2,'big')
    connection.sendall(b'\x81'+length+payload)

def send_later(connection, requests):
    while not (home / 'release-approval').exists():
        time.sleep(.01)
    for request in requests:
        send_message(connection, request)

def serve_connection(connection, connection_id):
    probe_release = os.environ.get('RC_TEST_PROBE_RELEASE_FILE')
    probe_method = os.environ.get('RC_TEST_PROBE_METHOD', 'remoteControl/status/read')
    try:
        with connection, connection.makefile('rb') as stream:
            request = b''
            while not request.endswith(b'\r\n\r\n'):
                byte = stream.read(1)
                if not byte:
                    return
                request += byte
            key = next(line.split(b':',1)[1].strip() for line in request.split(b'\r\n')
                       if line.startswith(b'Sec-WebSocket-Key:'))
            accept = base64.b64encode(hashlib.sha1(key+b'258EAFA5-E914-47DA-95CA-C5AB0DC85B11').digest())
            connection.sendall(b'HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\n'
                               b'Connection: Upgrade\r\nSec-WebSocket-Accept: '+accept+b'\r\n\r\n')
            while len(header := stream.read(2)) == 2:
                size = header[1] & 127
                if size in (126,127): size = int.from_bytes(stream.read(2 if size == 126 else 8),'big')
                mask = stream.read(4)
                data = bytes(value ^ mask[index%4] for index,value in enumerate(stream.read(size)))
                message = json.loads(data)
                if 'method' not in message:
                    event('approval_reply', reply=message)
                    continue
                result = response(message, connection_id)
                if result is None:
                    continue
                if connection_id == 1 and probe_release and message['method'] == probe_method:
                    while not Path(probe_release).exists():
                        time.sleep(.02)
                send_message(connection, result)
                if message['method'] == 'thread/resume':
                    fixture = thread_fixture()
                    for request in fixture.get('requests', []):
                        send_message(connection, request)
                    if 'later' in fixture:
                        # Keep answering discovery RPCs while a Telegram prompt is open.
                        Thread(target=send_later, args=(connection, fixture['later']), daemon=True).start()
    except (BrokenPipeError, ConnectionResetError):
        pass

if 'app-server' in args:
    if os.environ.get('RC_TEST_LOG_PROXY'):
        print(os.environ['HTTPS_PROXY'], file=sys.stderr, flush=True)
    if '--stdio' in args:
        event('preflight', disabled=os.environ.get('CODEX_INTERNAL_APP_SERVER_REMOTE_CONTROL_DISABLED'))
        for line in sys.stdin:
            result = response(json.loads(line))
            if result is not None: print(json.dumps(result), flush=True)
    else:
        if os.environ.get('RC_TEST_STUBBORN'):
            signal.signal(signal.SIGTERM, signal.SIG_IGN)
            child = subprocess.Popen([sys.executable, '-c', 'import signal,time; signal.signal(signal.SIGTERM, signal.SIG_IGN); time.sleep(60)'])
            event('descendant', child=child.pid)
        path = args[args.index('--listen') + 1].removeprefix('unix://')
        event('server', path=path)
        with socket.socket(socket.AF_UNIX) as server:
            server.bind(path); server.listen()
            connection_id = 0
            while True:
                connection, _ = server.accept()
                connection_id += 1
                Thread(target=serve_connection, args=(connection, connection_id), daemon=True).start()

elif args == ['--help']:
    print('    --no-daemon')
else:
    if os.environ.get('RC_TEST_HANDLE_INT'):
        signal.signal(signal.SIGINT, lambda *_: event('client_interrupt'))
    event('client', remote='--remote' in args, handoff_dir=os.environ.get('AGENT_BOX_HANDOFF_DIR'),
          workflow_state=os.environ.get('AGENT_BOX_WORKFLOW_STATE'))
    turn_input = os.environ.get('RC_TEST_TURN_INPUT')
    if '--remote' in args and turn_input is not None:
        from agent_box.remote_control import connect_unix_rpc

        endpoint = Path(args[args.index('--remote') + 1].removeprefix('unix://'))
        with socket.socket(socket.AF_UNIX) as connection:
            rpc = connect_unix_rpc(connection, endpoint, time.monotonic() + 8)
            event('prompt_ready')
            params = {'threadId': 'tui', 'input': [{'type': 'text', 'text': turn_input}]}
            if rpc.call('turn/start', params, timeout=8)['turn']['id'] != 'turn-1':
                raise RuntimeError('Fake app-server did not accept the turn')
            event('turn_done')
    if os.environ.get('RC_TEST_WAIT') == '1':
        while True: time.sleep(.1)
    wait_file = os.environ.get('RC_TEST_WAIT_FILE')
    while wait_file and not Path(wait_file).exists():
        time.sleep(.02)
    sys.exit(23)
'''


MONITORED_SESSION = """
import sys
from pathlib import Path
from agent_box import remote_control as rc

finished, timeout = sys.argv[1:3]
if timeout:
    rc.CONNECT_TIMEOUT = float(timeout)

class ObservedMonitor(rc.Thread):
    def run(self):
        super().run()
        # Signal that the wrapper has recorded the result, before letting the TUI exit.
        Path(finished).touch()

if finished:
    rc.Thread = ObservedMonitor
raise SystemExit(rc.main(sys.argv[3:]))
"""


class CodexLifecycleTests(unittest.TestCase):
    """Exercise real process/socket/lock lifetimes with a credential-free provider."""
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.home = Path(self.temp.name)
        self.fake = self.home / 'codex'
        self.fake.write_text('#!' + sys.executable + '\n' + FAKE_CODEX)
        self.fake.chmod(0o700)
        self.environment = dict(os.environ, CODEX_HOME=str(self.home),
                                AGENT_BOX_STATE_DIR=str(self.home / 'state'),
                                PYTHONPATH=str(Path(rc.__file__).resolve().parent.parent))
        for key in list(self.environment):
            if key.startswith('RC_TEST_') or key == 'OPENAI_BASE_URL':
                del self.environment[key]
        self.processes = []
        self.addCleanup(self.cleanup_processes)

    def cleanup_processes(self):
        for process in self.processes:
            if process.poll() is None:
                os.killpg(process.pid, signal.SIGTERM)
                try:
                    process.wait(timeout=6)
                except subprocess.TimeoutExpired:
                    os.killpg(process.pid, signal.SIGKILL)
                    process.wait()
            process.stdout.close()
            process.stderr.close()
        for event in self.events():
            if event['kind'] in {'server', 'client'}:
                try:
                    command = Path(f"/proc/{event['pid']}/cmdline").read_bytes()
                    if os.fsencode(self.fake) in command.split(b'\0'):
                        os.kill(event['pid'], signal.SIGKILL)
                except (ProcessLookupError, FileNotFoundError):
                    pass

    def events(self):
        try:
            return [json.loads(line) for line in (self.home / 'events').read_text().splitlines()]
        except FileNotFoundError:
            return []

    def launch(self, *args, session_options=(), monitor_done=None, connect_timeout=None, **env):
        session = ['codex', *session_options, str(self.fake), *args]
        if monitor_done is None and connect_timeout is None:
            entry = [str(HOST_LAUNCHER), '_session']
        else:
            timeout = '' if connect_timeout is None else str(connect_timeout)
            entry = ['-c', MONITORED_SESSION, str(monitor_done or ''), timeout]
        process = subprocess.Popen([sys.executable, *entry, *session],
                                   env=dict(self.environment, **env), stdout=subprocess.PIPE,
                                   stderr=subprocess.PIPE, start_new_session=True)
        self.processes.append(process)
        return process

    def wait_event(self, kind, *, after=0):
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            matches = [event for event in self.events()[after:] if event['kind'] == kind]
            if matches:
                return matches[-1]
            time.sleep(.02)
        self.fail(f'No {kind} event: {self.events()}')

    def wait_monitor(self, marker):
        deadline = time.monotonic() + 8
        while not marker.exists() and time.monotonic() < deadline:
            time.sleep(.02)
        self.assertTrue(marker.exists(), 'Remote Control monitor did not finish')

    def assert_quiet_tui(self, process, *, checkout_grants=False):
        self.assertIsNone(process.poll())
        os.set_blocking(process.stderr.fileno(), False)
        os.set_blocking(process.stdout.fileno(), False)
        try:
            expected = (b'agent-box: Codex Remote Control setup is still in progress. Starting Codex now '
                        b'(an already paired device will attach if it connects; to pair a new device, '
                        b'run agent-box --remote-control codex (or agent-box --host --remote-control codex) '
                        b'to wait for a pairing code)\n')
            if checkout_grants:
                expected += (b'agent-box: For workflow handoff writes with checkout --add-dir grants, '
                             b'launch with --no-remote-control.\n')
            self.assertEqual(os.read(process.stderr.fileno(), 4096), expected)
            with self.assertRaises(BlockingIOError):
                os.read(process.stdout.fileno(), 4096)
        finally:
            os.set_blocking(process.stderr.fileno(), True)
            os.set_blocking(process.stdout.fileno(), True)

    def assert_gone(self, pid):
        with self.assertRaises(ProcessLookupError):
            os.kill(pid, 0)

    def queued_telegram_turn(self, value):
        token = 'a' * 64
        with notify_service._listener(self.home / 'notify.sock', socket.SOCK_STREAM) as listener:
            listener.settimeout(8)
            self.launch(RC_TEST_WAIT='1', AGENT_BOX_NOTIFY_ROUTE=token,
                        AGENT_BOX_NOTIFY_SOCKET=listener.getsockname())
            peer, _ = listener.accept()
            with peer:
                event = notify_service._read_event(peer)
                peer.sendall(b'1')
        self.assertTrue(self.wait_event('client')['remote'])
        endpoint = self.wait_event('server')['path']
        self.assertEqual(event, [token, 'codex', notify_service.CODEX_ENDPOINT, endpoint])
        service = notify_service.Service()
        origin = notify_service.Origin('codex', 'project', 'work', target='pane', provider_remote=True)
        entry = notify_service.Registration(origin, ('bot', '101'), None, control_user=202,
                                            control_marker=notify_service.pane_marker(token), codex_endpoint=endpoint)
        service.registrations[token] = entry
        api = mock.Mock(return_value={'result': {'message_id': 7}})
        bot = telegram_control.Bot(service, 'bot', 101, 202, '', request=api)
        service.bots['bot'] = bot
        self.set_threads(status={'type': 'active'})
        with service.lock:
            service.advance_locked(entry, 'started')
        bot.accept_text(entry, value, 6)
        subscriber = self.wait_event('subscribed')['connection_id']
        self.assertIsNotNone(entry.queued)
        self.assertFalse(any(e['kind'] == 'turn_request' for e in self.events()))
        return service, entry, api, subscriber

    def finish_telegram_turn(self, service, entry):
        with service.lock:
            service.advance_locked(entry, 'finished')
            service.advance_locked(entry, 'finished')
        while not service.text_jobs.empty():
            service.text_jobs.put(None)
            service.send_texts()

    def test_codex_busy_past_stop_delivers_the_queued_telegram_turn_once_when_idle(self):
        """A lagging active status after Stop must neither strand the message nor interrupt the TUI's turn."""
        value = '  literal "$(echo hello)" & π\nline two  '
        service, entry, api, subscriber = self.queued_telegram_turn(value)

        def delivery_reads():
            return [e['params'] for e in self.events()
                    if e['kind'] == 'thread_read' and e['connection_id'] != subscriber]

        def settle(_delay):
            if len(delivery_reads()) == 3:
                self.set_threads(status={'type': 'idle'})
            return False

        with mock.patch.object(service.stopped, 'wait', side_effect=settle):
            self.finish_telegram_turn(service, entry)
        self.assertEqual(delivery_reads(), [{'threadId': 'tui'}] * 4)
        self.assertEqual([e['params'] for e in self.events() if e['kind'] == 'turn_request'],
                         [{'threadId': 'tui', 'input': [{'type': 'text', 'text': value}]}])
        self.assertIs(entry.turn, notify_service.Turn.BUSY)
        self.assertEqual(api.call_args.args[2]['text'], 'Delivered.')

    def test_codex_resume_refuses_queued_telegram_text_for_the_old_conversation(self):
        """After /resume an idle replacement thread must never receive text meant for the previous one."""
        service, entry, api, _ = self.queued_telegram_turn('only for the original conversation')
        self.set_threads(loaded={'data': ['next']})
        self.finish_telegram_turn(service, entry)
        self.assertFalse(any(e['kind'] == 'turn_request' for e in self.events()))
        self.assertIsNone(entry.queued)
        self.assertIn(telegram_control.UNAVAILABLE, api.call_args.args[2]['text'])

    def set_threads(self, **fixture):
        # The live subscriber may be reading the fixture while the TUI switches threads.
        path = self.home / 'thread.tmp'
        path.write_text(json.dumps(fixture))
        path.replace(self.home / 'thread.json')

    def approval(self, key, method='item/commandExecution/requestApproval', **params):
        return {'id': key, 'method': method, 'params': {
            'threadId': 'tui', 'turnId': 'turn', 'itemId': 'item', 'reason': 'Check the project',
            'command': 'make check', 'cwd': '/workspace', 'availableDecisions': ['accept', 'decline'], **params,
        }}

    def approval_session(self, requests, *, later=None):
        fixture = {'loaded': {'data': ['title', 'tui']}, 'requests': requests}
        if later:
            fixture['later'] = later
        self.set_threads(**fixture)
        self.listener = self.enterContext(notify_service._listener(self.home / 'notify.sock', socket.SOCK_STREAM))
        self.listener.settimeout(30)  # The whole launch happens first, which a loaded machine slows.
        self.launch(RC_TEST_WAIT='1', AGENT_BOX_NOTIFY_ROUTE='a' * 64,
                    AGENT_BOX_NOTIFY_SOCKET=self.listener.getsockname())
        endpoint, path = self.notification(notify_service.CODEX_ENDPOINT)
        endpoint.close()
        self.assertEqual(path, self.wait_event('server')['path'])
        self.assertEqual(self.wait_event('subscribed')['params'], {'threadId': 'tui', 'excludeTurns': True})

    def notification(self, kind):
        peer = self.enterContext(self.listener.accept()[0])
        event = notify_service._read_event(peer)
        self.assertEqual(event[:3], ['a' * 64, 'codex', kind])
        peer.sendall(b'1')
        peer.settimeout(3)
        return peer, event[3]

    def assert_withdrawn(self, peer):
        """The reader closed the request; on a loaded machine it can do so before reading the reply, which resets the socket."""
        try:
            self.assertEqual(peer.recv(1), b'')
        except ConnectionResetError:
            pass

    def decide(self, key, decision, expected):
        peer, detail = self.notification('native-permission')
        peer.sendall(json.dumps(decision).encode() + b'\n')
        self.assertEqual(self.wait_event('approval_reply')['reply'], {'id': key, 'result': {'decision': expected}})
        return detail

    def test_codex_command_approval_accepts_only_the_telegram_decision(self):
        """The original server request ID and a one-time decision keep the grant scoped to one command."""
        self.approval_session([self.approval(0, reason='Check the project ' * 100)])
        detail = self.decide(0, 'allow', 'accept')
        self.assertIn('make check', detail)
        self.assertIn('/workspace', detail)
        self.assertIn('Check the project', detail)
        self.assertLessEqual(len(detail), 900)

    def test_codex_command_denial_declines_without_canceling_the_turn(self):
        """Deny must decline this request, leaving the rest of the turn to Codex."""
        self.approval_session([
            self.approval('request-2'),
            {'method': 'serverRequest/resolved', 'params': {'threadId': 'tui', 'requestId': 'other'}},
            {'method': 'turn/completed', 'params': {'threadId': 'tui', 'turn': {'id': 'older'}}},
            {'method': 'thread/status/changed', 'params': {'threadId': 'phone', 'status': {'type': 'idle'}}},
            {'method': 'thread/status/changed', 'params': {
                'threadId': 'tui', 'status': {'type': 'active', 'activeFlags': ['waitingOnApproval']},
            }},
        ])
        self.decide('request-2', 'deny', 'decline')

    def test_codex_file_approval_names_the_changed_paths_without_forwarding_the_patch(self):
        """The file item supplies paths when the approval itself only carries a reason."""
        started = {'method': 'item/started', 'params': {'threadId': 'tui', 'turnId': 'turn', 'item': {
            'type': 'fileChange', 'id': 'item', 'changes': [{'path': 'notes.txt', 'diff': 'private contents'}],
        }}}
        self.approval_session([started, self.approval(3, 'item/fileChange/requestApproval', command=None)])
        detail = self.decide(3, 'allow', 'accept')
        self.assertIn('notes.txt', detail)
        self.assertIn('Check the project', detail)
        self.assertNotIn('private contents', detail)

    def test_codex_missing_decision_leaves_the_dialog_to_the_tui(self):
        """Closing the prompt socket must never synthesize a denial or stop the subscriber."""
        self.approval_session([self.approval(4)], later=[self.approval(5, itemId='next', availableDecisions=['decline'])])
        peer, _ = self.notification('native-permission')
        peer.close()
        (self.home / 'release-approval').touch()
        detail = self.decide(5, 'deny', 'decline')
        self.assertEqual(detail['action'], 'deny')
        self.assertEqual([e['reply']['id'] for e in self.events() if e['kind'] == 'approval_reply'], [5])

    def assert_local_resolution(self, method, **params):
        completed = {'method': method, 'params': {'threadId': 'tui', **params}}
        self.approval_session([self.approval(6)], later=[completed, self.approval(7, turnId='new', itemId='next')])
        peer, _ = self.notification('native-permission')
        (self.home / 'release-approval').touch()
        self.assert_withdrawn(peer)
        with self.assertRaises(OSError):
            peer.sendall(b'"allow"\n')
        resumed, _ = self.notification('resumed')
        resumed.close()
        self.decide(7, 'deny', 'decline')
        self.assertEqual([e['reply']['id'] for e in self.events() if e['kind'] == 'approval_reply'], [7])

    def test_codex_terminal_resolution_cancels_the_prompt_before_a_late_answer(self):
        """The reader must see a local answer while Telegram waits and leave only the next request live."""
        self.assert_local_resolution('serverRequest/resolved', requestId=6)

    def test_codex_completed_item_cancels_its_pending_approval(self):
        """An item that already ran in the terminal must never get a second decision."""
        self.assert_local_resolution('item/completed', turnId='turn', item={'id': 'item'})

    def test_codex_completed_turn_retires_its_approvals(self):
        """A turn can end before an individual resolution reaches the subscriber."""
        self.assert_local_resolution('turn/completed', turn={'id': 'turn'})

    def test_codex_cleared_approval_flag_retires_the_dialog(self):
        """A thread that resumed work no longer has an approval to answer."""
        self.assert_local_resolution('thread/status/changed', status={'type': 'active', 'activeFlags': []})

    def test_codex_unsupported_requests_get_one_terminal_notice_and_no_decision(self):
        """A hidden command or unsupported dialog needs a local answer, even if Codex repeats the request."""
        requests = [self.approval(index, method) for index, method in enumerate((
            'item/permissions/requestApproval', 'item/tool/requestUserInput', 'mcpServer/elicitation/request',
        ))]
        requests.extend([self.approval(3, availableDecisions=['acceptForSession', 'cancel']),
                         self.approval(4, threadId='phone'), self.approval(5, availableDecisions=None),
                         self.approval(6, command='ok ' + 'x' * 900 + ' && hidden'),
                         self.approval(7, command='only this request')])
        requests[2]['params'] = {'threadId': 'tui'}
        requests.insert(1, requests[0])
        self.approval_session(requests)
        for kind in ('permission', 'input', 'input', 'permission', 'permission', 'permission'):
            peer, detail = self.notification('terminal-' + kind)
            self.assertIn('terminal or the ChatGPT app', detail)
            self.assertNotIn('hidden', detail)
            self.assert_withdrawn(peer)
        self.assertIn('only this request', self.decide(7, 'allow', 'accept'))
        self.assertEqual([e['reply']['id'] for e in self.events() if e['kind'] == 'approval_reply'], [7])

    def test_codex_disconnect_retires_the_old_prompt_and_reconnects_for_later_approvals(self):
        """A broken subscription must close stale buttons and let the same session answer a later request."""
        self.approval_session([self.approval(12)])
        old, _ = self.notification('native-permission')
        self.set_threads(disconnect=True)
        self.assert_withdrawn(old)
        resumed, _ = self.notification('resumed')
        resumed.close()
        self.set_threads(requests=[self.approval(13, command='after reconnect')])
        self.assertIn('after reconnect', self.decide(13, 'deny', 'decline'))
        self.assertEqual([e['reply']['id'] for e in self.events() if e['kind'] == 'approval_reply'], [13])

    def test_codex_switch_retires_old_prompt_and_waits_for_a_single_conversation(self):
        """An ambiguous /resume must withdraw old buttons and allow decisions only on the new thread."""
        self.approval_session([self.approval(8)])
        old, _ = self.notification('native-permission')
        self.set_threads(loaded={'data': ['tui', 'next']}, requests=[self.approval(9)])
        self.assert_withdrawn(old)
        resumed, _ = self.notification('resumed')
        resumed.close()
        self.wait_event('thread_read', after=len(self.events()))
        self.set_threads(loaded={'data': ['title', 'next']},
                         requests=[self.approval(10), self.approval(11, threadId='next', command='new command')])
        self.assertIn('new command', self.decide(11, 'deny', 'decline'))
        self.assertEqual([e['params'] for e in self.events() if e['kind'] == 'subscribed'],
                         [{'threadId': name, 'excludeTurns': True} for name in ('tui', 'next')])
        self.assertEqual([e['reply']['id'] for e in self.events() if e['kind'] == 'approval_reply'], [11])

    def test_codex_outbound_only_route_never_subscribes_after_endpoint_rejection(self):
        """A notification grant alone must not expose private Codex dialogs to the bot."""
        token = 'a' * 64
        service = notify_service.Service()
        origin = notify_service.Origin('codex', 'project', 'work', target='pane', provider_remote=True)
        entry = service.registrations[token] = notify_service.Registration(origin, ('bot', '101'), None)
        listener = self.enterContext(notify_service._listener(self.home / 'notify.sock', socket.SOCK_STREAM))
        receiver = rc.Thread(target=service.receive_events, args=(listener,), daemon=True)
        receiver.start()
        self.addCleanup(receiver.join, 2)
        self.addCleanup(service.stopped.set)
        environment = dict(self.environment, AGENT_BOX_NOTIFY_ROUTE=token, AGENT_BOX_NOTIFY_SOCKET=listener.getsockname())
        with (mock.patch.dict(os.environ, environment, clear=True),
              mock.patch.multiple(rc, CODEX_REMOTE_LOCK=self.home / 'remote-control.lock', SESSION_TEMP_ROOT=self.home),
              mock.patch.object(rc, 'Thread') as subscriber, contextlib.redirect_stderr(io.StringIO())):
            self.assertEqual(rc.run_codex([str(self.fake)], wait_for_connection=True), 23)
        self.assertTrue(self.wait_event('client')['remote'])
        self.assertFalse(entry.codex_endpoint)
        subscriber.assert_not_called()

    def test_codex_without_own_route_never_subscribes_to_approvals(self):
        """Neither a plain launch nor a nested one may expose dialogs on another session's grant."""
        for route in ({}, {'AGENT_BOX_NOTIFY_ROUTE': 'a' * 64 + notify_service.INHERITED_ROUTE_SUFFIX,
                           'AGENT_BOX_NOTIFY_SOCKET': str(self.home / 'missing.sock')}):
            with self.subTest(route=route):
                process = self.launch(RC_TEST_TURN_INPUT='local turn', **route)
                self.assertEqual(process.wait(timeout=10), 23)
                self.assertFalse(any(e['kind'] in ('thread_read', 'subscribed') for e in self.events()))
        self.assertEqual(len([e for e in self.events() if e['kind'] == 'turn_done']), 2)

    def test_codex_turn_refuses_ambiguous_active_or_blocked_threads(self):
        """An incomplete thread list or active thread must never let Telegram supersede a turn."""
        self.launch(RC_TEST_WAIT='1')
        self.wait_event('client')
        endpoint = self.wait_event('server')['path']
        command = [*runtime.helper(False), 'notify', 'codex-turn', endpoint]
        for fixture, expected in (
            ({'loaded': {'data': []}}, 'unavailable'),
            ({'loaded': {'data': ['tui', 'phone']}}, 'unavailable'),
            # Codex keeps an ephemeral title thread loaded after the first turn; it must not hide the conversation.
            ({'loaded': {'data': ['title', 'tui']}, 'status': {'type': 'active', 'activeFlags': []}}, 'busy tui'),
            ({'loaded': {'data': ['tui'], 'nextCursor': 'next'}}, 'unavailable'),
            ({'status': {'type': 'active', 'activeFlags': []}}, 'busy tui'),
            ({'status': {'type': 'idle', 'activeFlags': ['other']}}, 'busy tui'),
            ({'status': {'type': 'active', 'activeFlags': ['waitingOnApproval']}}, 'dialog'),
            ({'status': {'type': 'unknown'}}, 'unavailable'),
        ):
            with self.subTest(fixture=fixture):
                (self.home / 'thread.json').write_text(json.dumps(fixture))
                result = subprocess.run(command, input=b'never start', capture_output=True, timeout=8)
                self.assertEqual((result.returncode, result.stdout), (0, expected.encode() + b'\n'), result.stderr)
        self.assertFalse(any(e['kind'] == 'turn_request' for e in self.events()))

    def test_codex_turn_reports_rejection_separately_from_lost_reply(self):
        """A dropped WebSocket after acceptance cannot justify retrying or claiming non-delivery."""
        self.launch(RC_TEST_WAIT='1')
        self.wait_event('client')
        endpoint = self.wait_event('server')['path']
        origin = notify_service.Origin('codex', 'test', 'work', provider_remote=True)
        for mode, expected in (('reject', 'unavailable'), ('disconnect', None)):
            with self.subTest(mode=mode):
                (self.home / 'thread.json').write_text(json.dumps({'start': mode}))
                pending = telegram_control.PendingText(1, 101, mode, None)
                self.assertEqual(telegram_control._codex_turn(origin, endpoint, pending), expected)
        self.assertEqual([e['text'] for e in self.events() if e['kind'] == 'turn_accepted'], ['disconnect'])

    def test_exit_cleans_private_server_socket_and_releases_slot(self):
        """A normal terminal exit must not keep the workspace box alive."""
        process = self.launch('-c', 'mcp_servers.browser.command="fake-browser"', 'prompt')
        self.assertEqual(process.wait(timeout=10), 23)
        server = self.wait_event('server')
        self.assert_gone(server['pid'])
        self.assertFalse(Path(server['path']).parent.exists())
        self.assertIn('mcp_servers.browser.command="fake-browser"', server['args'])
        self.assertTrue(self.wait_event('client')['remote'])
        self.assertEqual(self.wait_event('preflight')['disabled'], '1')
        self.assertEqual(self.launch().wait(timeout=10), 23)
        self.assertEqual(len([e for e in self.events() if e['kind'] == 'server']), 2)

    def test_proxy_diagnostics_are_not_written_to_a_session_file(self):
        """Raw app-server errors may echo the proxy URL while a session is still running."""
        proxy = 'http://test-user:test-secret@proxy.example:8082'
        process = self.launch(RC_TEST_WAIT='1', RC_TEST_LOG_PROXY='1', HTTPS_PROXY=proxy)
        self.wait_event('client')
        directory = Path(self.wait_event('server')['path']).parent
        self.assertFalse(any(path.is_file() for path in directory.iterdir()))
        process.terminate()
        self.assertEqual(process.wait(timeout=10), 128 + signal.SIGTERM)
        self.assertNotIn(proxy.encode(), process.stderr.read())

    def test_second_session_falls_back_and_does_not_stop_the_first(self):
        """One slot is shared by all launchers using the same Codex home."""
        first = self.launch(RC_TEST_WAIT='1', RC_TEST_STATUSES='connecting')
        first_client = self.wait_event('client')
        first_server = self.wait_event('server')
        second = self.launch('-p', 'custom')
        self.assertEqual(second.wait(timeout=10), 23)
        third = self.launch('another prompt')
        self.assertEqual(third.wait(timeout=10), 23)
        self.assertIn(b'another agent-box', third.stderr.read())
        self.assertIsNone(first.poll())
        os.kill(first_client['pid'], 0)
        os.kill(first_server['pid'], 0)
        first.terminate()
        self.assertEqual(first.wait(timeout=10), 128 + signal.SIGTERM)
        self.assert_gone(first_client['pid'])
        self.assert_gone(first_server['pid'])

    def test_api_auth_and_custom_provider_never_start_remote_server(self):
        """Provider selection must not be silently replaced with OpenAI for RC."""
        for env in ({'RC_TEST_ACCOUNT':'apiKey'}, {'RC_TEST_PROVIDER':'deepseek'}):
            process = self.launch('prompt', **env)
            self.assertEqual(process.wait(timeout=10), 23)
            self.assertFalse(self.wait_event('client')['remote'])
        self.assertFalse(any(e['kind'] == 'server' for e in self.events()))

    def test_pairing_failure_cleans_server_and_launches_locally_without_private_errors(self):
        """Cloud enrollment failure must not expose logs or cost a local session."""
        process = self.launch('prompt', RC_TEST_PAIR_FAIL='1')
        self.assertEqual(process.wait(timeout=10), 23)
        server = self.wait_event('server')
        self.assert_gone(server['pid'])
        self.assertFalse(Path(server['path']).parent.exists())
        self.assertFalse(self.wait_event('client')['remote'])
        stderr = process.stderr.read()
        self.assertIn(b'ordinary launch', stderr)
        self.assertNotIn(b'secret-not-for-output', stderr)

    def test_paired_device_needs_no_new_code_to_launch_remotely(self):
        """An existing pairing remains usable even if issuing new codes fails."""
        process = self.launch(RC_TEST_PAIRED='1', RC_TEST_PAIR_FAIL='1')
        self.assertEqual(process.wait(timeout=10), 23)
        self.assertTrue(self.wait_event('client')['remote'])
        output = process.stderr.read()
        self.assertIn(b'has a paired device', output)
        self.assertNotIn(b'Pairing code:', output)

    def test_transient_connection_failure_recovers_before_pairing(self):
        """A retrying transport must not lose phone access to premature pairing."""
        process = self.launch(session_options=['--wait-for-connection'],
                              RC_TEST_STATUSES='connecting,errored,connected')
        self.assertEqual(process.wait(timeout=10), 23)
        self.assertTrue(self.wait_event('client')['remote'])
        self.assertIn(b'Pairing code:', process.stderr.read())
        events = self.events()
        pairing = self.wait_event('pairing')
        self.assertEqual(pairing['state'], 'connected')
        self.assertLess(events.index(pairing), events.index(self.wait_event('client')))

    def test_stalled_status_probe_starts_client_and_monitors_on_fresh_socket(self):
        """A stalled status reply must leave the local prompt and first turn usable."""
        release = self.home / 'connect'
        quit_file = self.home / 'quit'
        monitor_done = self.home / 'monitor-done'
        process = self.launch(monitor_done=monitor_done, RC_TEST_STATUSES='connecting',
                              RC_TEST_PROBE_RELEASE_FILE=str(release), RC_TEST_RELEASE_FILE=str(release),
                              RC_TEST_WAIT_FILE=str(quit_file), RC_TEST_PAIRED='1', RC_TEST_TURN_INPUT='hello')
        self.wait_event('turn_done')
        events = self.events()
        probe, = [event for event in events if event['kind'] == 'status' and event['connection_id'] == 1]
        server, = [event for event in events if event['kind'] == 'server']
        client, = [event for event in events if event['kind'] == 'client']
        self.assertTrue(client['remote'])
        self.assertEqual([event['kind'] for event in events if event['kind'] in
                          {'prompt_ready', 'turn_accepted', 'turn_done'}],
                         ['prompt_ready', 'turn_accepted', 'turn_done'])
        turn = self.wait_event('turn_accepted')
        self.assertEqual(turn['text'], 'hello')
        self.assertEqual(turn['pid'], server['pid'])
        self.assertNotEqual(turn['connection_id'], probe['connection_id'])
        self.assertFalse(release.exists())
        self.assertFalse(any(event['kind'] == 'status' and event['state'] == 'connected' for event in events))

        release.touch()
        self.wait_monitor(monitor_done)
        connected = next(event for event in self.events() if event['kind'] == 'status' and event['state'] == 'connected')
        self.assertEqual(connected['pid'], server['pid'])
        self.assertNotEqual(connected['connection_id'], probe['connection_id'])
        self.assertEqual(self.wait_event('client-list')['connection_id'], connected['connection_id'])
        self.assert_quiet_tui(process)
        quit_file.touch()
        self.assertEqual(process.wait(timeout=8), 23)
        self.assertEqual(process.stderr.read(), b'')

    def test_stalled_client_list_keeps_the_remote_client_on_the_private_server(self):
        """A stalled lookup must preserve an already paired phone's access to the session."""
        release = self.home / 'client-list-release'
        quit_file = self.home / 'quit'
        monitor_done = self.home / 'monitor-done'
        process = self.launch(monitor_done=monitor_done, RC_TEST_PAIRED='1',
                              RC_TEST_PROBE_METHOD='remoteControl/client/list',
                              RC_TEST_PROBE_RELEASE_FILE=str(release), RC_TEST_WAIT_FILE=str(quit_file))
        client = self.wait_event('client')
        self.assertTrue(client['remote'])
        self.wait_monitor(monitor_done)
        events = self.events()
        server, = [event for event in events if event['kind'] == 'server']
        probe, = [event for event in events if event['kind'] == 'client-list' and event['connection_id'] == 1]
        self.assertLess(events.index(probe), events.index(client))
        self.assertIn('unix://' + server['path'], client['args'])
        lookup = self.wait_event('client-list')
        self.assertEqual(lookup['pid'], server['pid'])
        self.assertNotEqual(lookup['connection_id'], probe['connection_id'])
        self.assertFalse(release.exists())
        self.assert_quiet_tui(process)

        release.touch()
        quit_file.touch()
        self.assertEqual(process.wait(timeout=8), 23)
        self.assert_gone(server['pid'])
        self.assertFalse(Path(server['path']).parent.exists())
        self.assertEqual(process.stderr.read(), b'')
        self.assertFalse(any(event['kind'] == 'pairing' for event in self.events()))

    def test_managed_worktree_fallback_keeps_the_shared_state_root(self):
        """A task worktree's handoffs nest in its family grant; the family must not become the state root."""
        family = self.home / 'families' / ('a' * 24)
        roots = [str(family / 'worktrees' / ('b' * 24)), str(family)]
        process = self.launch('fixture input', session_options=['--no-daemon-fallback', '--local-handoffs', *roots],
                              RC_TEST_PROBE_METHOD='remoteControl/pairing/start',
                              RC_TEST_PROBE_RELEASE_FILE=str(self.home / 'pairing-release'))
        self.assertEqual(process.wait(timeout=8), 23)
        client, = [event for event in self.events() if event['kind'] == 'client']
        self.assertEqual(client['handoff_dir'], roots[0])
        self.assertEqual(client['workflow_state'], str(self.home))

    @unittest.skipIf(Path('/run/.containerenv').is_file(), 'a box always names its workflow directory')
    def test_fallback_on_the_host_leaves_a_path_its_commands_derive_unnamed(self):
        """An exported path would outlive a move to another project and win over that project's directories."""
        state = (self.home / 'state').resolve()
        family = state / 'workflow/families' / ('a' * 24)
        # Commands in a subdirectory would resolve a relative one elsewhere.
        for directory, named in (str(state), ''), (os.path.relpath(state), str(state / 'workflow')):
            with self.subTest(directory=directory):
                process = self.launch('fixture input', session_options=['--no-daemon-fallback', '--local-handoffs',
                                                                        str(family / 'worktrees' / ('b' * 24)), str(family)],
                                      AGENT_BOX_STATE_DIR=directory, AGENT_BOX_WORKFLOW_STATE='',
                                      RC_TEST_PROBE_METHOD='remoteControl/pairing/start',
                                      RC_TEST_PROBE_RELEASE_FILE=str(self.home / 'pairing-release'))
                self.assertEqual(process.wait(timeout=8), 23)
                client = [event for event in self.events() if event['kind'] == 'client'][-1]
                self.assertEqual(client['workflow_state'], named)

    def test_stalled_pairing_start_falls_back_with_checkout_grants(self):
        """An unpaired user keeps local checkout grants when the code request stalls."""
        release = self.home / 'pairing-release'
        roots = [str(self.home / kind) for kind in ('workspaces', 'plan-sync')]
        process = self.launch('fixture input', session_options=['--no-daemon-fallback', '--local-handoffs', *roots],
                              RC_TEST_PROBE_METHOD='remoteControl/pairing/start',
                              RC_TEST_PROBE_RELEASE_FILE=str(release))
        self.assertEqual(process.wait(timeout=8), 23)
        events = self.events()
        client, = [event for event in events if event['kind'] == 'client']
        lookup, = [event for event in events if event['kind'] == 'client-list']
        pairing, = [event for event in events if event['kind'] == 'pairing']
        self.assertEqual(lookup['connection_id'], pairing['connection_id'])
        self.assertLess(events.index(lookup), events.index(pairing))
        self.assertLess(events.index(pairing), events.index(client))
        self.assertFalse(release.exists())
        self.assertFalse(client['remote'])
        self.assertEqual(client['args'], ['--add-dir', roots[0], '--add-dir', roots[1], '--no-daemon',
                                          'fixture input'])
        self.assertEqual(client['handoff_dir'], roots[0])
        self.assertEqual(client['workflow_state'], str(self.home))
        server = self.wait_event('server')
        self.assert_gone(server['pid'])
        self.assertFalse(Path(server['path']).parent.exists())
        output = process.stderr.read()
        self.assertIn(rc.RPC_TIMEOUT_MESSAGE.encode(), output)
        self.assertIn(b'ordinary launch', output)
        self.assertNotIn(b'Pairing code:', output)

    def test_explicit_remote_control_waits_for_a_pairing_code_before_the_client_starts(self):
        """On a slow link an explicit request can show pairing before the UI takes the terminal."""
        release = self.home / 'connect'
        quit_file = self.home / 'quit'
        process = self.launch(session_options=['--wait-for-connection'], RC_TEST_STATUSES='connecting',
                              RC_TEST_RELEASE_FILE=str(release), RC_TEST_WAIT_FILE=str(quit_file))
        self.wait_event('status')
        self.wait_event('status', after=len(self.events()))
        self.assertFalse(any(event['kind'] == 'client' for event in self.events()))
        release.touch()
        client = self.wait_event('client')
        pairing = self.wait_event('pairing')
        events = self.events()
        self.assertTrue(client['remote'])
        self.assertEqual(pairing['state'], 'connected')
        self.assertLess(events.index(pairing), events.index(client))
        os.set_blocking(process.stderr.fileno(), False)
        try:
            output = os.read(process.stderr.fileno(), 4096)
        finally:
            os.set_blocking(process.stderr.fileno(), True)
        self.assertIn(b'Pairing code: TEST-CODE', output)
        quit_file.touch()
        self.assertEqual(process.wait(timeout=8), 23)

    def test_explicit_remote_control_timeout_falls_back_with_checkout_grants(self):
        """A timed-out pairing request still gives the local CLI the verified workflow directories."""
        roots = [str(self.home / kind) for kind in ('workspaces', 'plan-sync')]
        process = self.launch('fixture input', session_options=['--no-daemon-fallback', '--wait-for-connection',
                                                                '--local-handoffs', *roots],
                              connect_timeout=0.5, RC_TEST_STATUSES='connecting', RC_TEST_BLOCK_STATUS='1')
        self.assertEqual(process.wait(timeout=8), 23)
        client = self.wait_event('client')
        self.assertFalse(client['remote'])
        self.assertEqual(client['args'], ['--add-dir', roots[0], '--add-dir', roots[1], '--no-daemon',
                                          'fixture input'])
        self.assertEqual(client['handoff_dir'], roots[0])
        self.assertEqual(client['workflow_state'], str(self.home))
        self.assert_gone(self.wait_event('server')['pid'])
        output = process.stderr.read()
        self.assertIn(b'phone access is unavailable', output)
        self.assertIn(b'ordinary launch', output)

    def check_delayed_connection(self, *, paired, list_fails=False):
        release = self.home / 'connect'
        quit_file = self.home / 'quit'
        monitor_done = self.home / 'monitor-done'
        process = self.launch('fixture input', monitor_done=monitor_done, RC_TEST_STATUSES='connecting,errored',
                              RC_TEST_RELEASE_FILE=str(release), RC_TEST_WAIT_FILE=str(quit_file),
                              RC_TEST_PAIRED='1' if paired else '', RC_TEST_LIST_FAIL='1' if list_fails else '')
        client = self.wait_event('client')
        server = self.wait_event('server')
        self.assertIn('fixture input', client['args'])
        self.assertTrue(client['remote'])
        self.assertIn('unix://' + server['path'], client['args'])
        release.touch()
        self.wait_monitor(monitor_done)

        events = self.events()
        connected = next(event for event in events if event['kind'] == 'status' and event['state'] == 'connected')
        self.assertLess(events.index(client), events.index(connected))
        client_list = self.wait_event('client-list')
        self.assertEqual(client_list['pid'], server['pid'])
        self.assertEqual(client_list['state'], 'connected')
        self.assertEqual([event for event in events if event['kind'] == 'server'], [server])
        self.assertEqual([event for event in events if event['kind'] == 'client'], [client])
        self.assertFalse(any(event['kind'] == 'pairing' for event in events))
        self.assert_quiet_tui(process)
        quit_file.touch()
        self.assertEqual(process.wait(timeout=8), 23)
        self.assert_gone(server['pid'])
        self.assertFalse(Path(server['path']).parent.exists())
        return process.stderr.read()

    def test_paired_device_connects_to_the_same_private_server_after_the_client_starts(self):
        """An already paired phone can attach without losing the first terminal conversation."""
        self.assertEqual(self.check_delayed_connection(paired=True), b'')

    def test_delayed_unpaired_connection_explains_pairing_after_the_client_exits(self):
        """A late connection must never put a pairing secret over the active terminal."""
        output = self.check_delayed_connection(paired=False)
        self.assertIn(b'no paired device was registered', output)
        self.assertIn(b'agent-box --remote-control codex', output)
        self.assertIn(b'agent-box --host --remote-control codex', output)
        self.assertNotIn(b'Pairing code:', output)

    def test_delayed_connection_with_unknown_pairing_explains_how_to_check(self):
        """A failed lookup cannot establish whether a registered device exists."""
        output = self.check_delayed_connection(paired=True, list_fails=True)
        self.assertIn(b'paired device status could not be confirmed', output)
        self.assertIn(b'If this device still needs pairing', output)
        self.assertIn(b'agent-box --remote-control codex', output)
        self.assertIn(b'agent-box --host --remote-control codex', output)
        self.assertNotIn(b'no paired device was registered', output)
        self.assertNotIn(b'Pairing code:', output)

    def test_unreachable_transport_leaves_the_remote_client_usable_and_reports_timeout_at_exit(self):
        """Permanent connecting or errored status limits phone access without replaying input."""
        for status in ('connecting', 'errored'):
            with self.subTest(status=status):
                after = len(self.events())
                quit_file = self.home / (status + '-quit')
                monitor_done = self.home / (status + '-done')
                # Leave time for background polls after the short startup probe.
                roots = [str(self.home / kind) for kind in ('workspaces', 'plan-sync')]
                process = self.launch(monitor_done=monitor_done, connect_timeout=3,
                                      session_options=['--local-handoffs', *roots],
                                      RC_TEST_STATUSES=status, RC_TEST_WAIT_FILE=str(quit_file))
                client = self.wait_event('client', after=after)
                self.assertTrue(client['remote'])
                self.assertNotIn('--add-dir', client['args'])
                self.wait_monitor(monitor_done)
                events = self.events()[after:]
                live_events = events[events.index(client) + 1:]
                self.assertTrue(any(event['kind'] == 'status' and event['connection_id'] != 1
                                    for event in live_events),
                                'No background status poll during the live client session')
                os.kill(client['pid'], 0)
                self.assert_quiet_tui(process, checkout_grants=True)
                quit_file.touch()
                self.assertEqual(process.wait(timeout=8), 23)
                output = process.stderr.read()
                self.assertIn(b'connection could not be confirmed within the retry window. '
                              b'Phone access may be unavailable', output)
                self.assertIn(b'check network/VPN', output)
                self.assertIn(b'--add-dir grants', output)
                self.assertIn(b'--no-remote-control', output)
                self.assertIn(b'codex app-server daemon disable-remote-control', output)
                self.assertFalse(any(event['kind'] == 'pairing' for event in self.events()[after:]))

    def test_monitor_start_failure_falls_back_with_desktop_and_checkout_grants(self):
        """Failure before the TUI opens must preserve the ordinary checkout launch."""
        roots = [str(self.home / kind) for kind in ('workspaces', 'plan-sync')]
        environment = dict(self.environment, RC_TEST_STATUSES='connecting')
        with (mock.patch.dict(os.environ, environment, clear=True),
              mock.patch.multiple(rc, CODEX_REMOTE_LOCK=self.home / 'remote-control.lock',
                                  SESSION_TEMP_ROOT=self.home),
              mock.patch.object(rc.Thread, 'start', side_effect=RuntimeError('private diagnostic')) as start,
              contextlib.redirect_stderr(io.StringIO()) as stderr):
            status = rc.run_codex([str(self.fake), 'fixture input'], roots, no_daemon_fallback=True)

        self.assertEqual(status, 23)
        start.assert_called_once()
        client, = [event for event in self.events() if event['kind'] == 'client']
        self.assertFalse(client['remote'])
        self.assertEqual(client['args'], ['--add-dir', roots[0], '--add-dir', roots[1], '--no-daemon',
                                          'fixture input'])
        self.assertEqual(client['handoff_dir'], roots[0])
        self.assertEqual(client['workflow_state'], str(self.home))
        server = self.wait_event('server')
        self.assert_gone(server['pid'])
        self.assertFalse(Path(server['path']).parent.exists())
        output = stderr.getvalue()
        self.assertIn('could not start Codex Remote Control monitor', output)
        self.assertIn('ordinary launch', output)
        self.assertNotIn('setup is still in progress', output)
        self.assertNotIn('private diagnostic', output)

    def test_server_exit_after_connecting_reply_falls_back_with_checkout_grants(self):
        """A dead private server must leave the first input and checkout grants to the local CLI."""
        roots = [str(self.home / kind) for kind in ('workspaces', 'plan-sync')]
        environment = dict(self.environment, RC_TEST_STATUSES='connecting')
        popen = rc.host_k3s.popen
        servers = []

        def capture_server(command, **kwargs):
            process = popen(command, **kwargs)
            if '--remote-control' in command:
                servers.append(process)
            return process

        def finish_initial_probe(rpc, **_):
            self.assertEqual(rpc.call('remoteControl/status/read', {})['status'], 'connecting')
            server, = servers
            server.terminate()
            server.wait(timeout=8)
            return None

        with (mock.patch.dict(os.environ, environment, clear=True),
              mock.patch.multiple(rc, CODEX_REMOTE_LOCK=self.home / 'remote-control.lock',
                                  SESSION_TEMP_ROOT=self.home),
              mock.patch.object(rc.host_k3s, 'popen', side_effect=capture_server),
              mock.patch.object(rc, 'connected_status', side_effect=finish_initial_probe),
              contextlib.redirect_stderr(io.StringIO()) as stderr):
            status = rc.run_codex([str(self.fake), 'fixture input'], roots, no_daemon_fallback=True)

        self.assertEqual(status, 23)
        client, = [event for event in self.events() if event['kind'] == 'client']
        self.assertFalse(client['remote'])
        self.assertEqual(client['args'], ['--add-dir', roots[0], '--add-dir', roots[1], '--no-daemon',
                                          'fixture input'])
        self.assertEqual(client['handoff_dir'], roots[0])
        self.assertEqual(client['workflow_state'], str(self.home))
        self.assertFalse(Path(self.wait_event('server')['path']).parent.exists())
        self.assertIn('Codex Remote Control server exited before the terminal started', stderr.getvalue())

    def test_server_exit_during_startup_notice_falls_back_with_desktop_and_checkout_grants(self):
        """A server exit during either startup notice must leave the first input to the local CLI."""
        roots = [str(self.home / kind) for kind in ('workspaces', 'plan-sync')]
        popen = rc.host_k3s.popen
        for transport, wait_for_connection, startup_notice in (
            ('connecting', False, 'agent-box: Codex Remote Control setup is still in progress'),
            ('connected', True, 'agent-box: send the first message in the TUI'),
        ):
            with self.subTest(transport=transport):
                after = len(self.events())
                environment = dict(self.environment, RC_TEST_STATUSES=transport, RC_TEST_PAIRED='1')
                servers = []
                stderr = io.StringIO()
                write = stderr.write

                def capture_server(command, **kwargs):
                    process = popen(command, **kwargs)
                    if '--remote-control' in command:
                        servers.append(process)
                    return process

                def write_notice(message):
                    written = write(message)
                    if message.startswith(startup_notice):
                        server, = servers
                        server.terminate()
                        server.wait(timeout=8)
                    return written

                with (mock.patch.dict(os.environ, environment, clear=True),
                      mock.patch.multiple(rc, CODEX_REMOTE_LOCK=self.home / 'remote-control.lock',
                                          SESSION_TEMP_ROOT=self.home),
                      mock.patch.object(rc.host_k3s, 'popen', side_effect=capture_server) as launch,
                      mock.patch.object(stderr, 'write', side_effect=write_notice),
                      contextlib.redirect_stderr(stderr)):
                    status = rc.run_codex([str(self.fake), 'fixture input'], roots, no_daemon_fallback=True,
                                          wait_for_connection=wait_for_connection)

                self.assertEqual(status, 23)
                self.assertFalse(any('--remote' in call.args[0] for call in launch.call_args_list))
                client, = [event for event in self.events()[after:] if event['kind'] == 'client']
                self.assertEqual(client['args'], ['--add-dir', roots[0], '--add-dir', roots[1], '--no-daemon',
                                                  'fixture input'])
                self.assertEqual(client['handoff_dir'], roots[0])
                self.assertEqual(client['workflow_state'], str(self.home))
                server = self.wait_event('server', after=after)
                self.assert_gone(server['pid'])
                self.assertFalse(Path(server['path']).parent.exists())
                output = stderr.getvalue()
                self.assertIn(startup_notice, output)
                self.assertIn('Codex Remote Control server exited before the terminal started', output)

    def test_ineligible_transport_falls_back_with_desktop_and_checkout_grants(self):
        """An ineligible status must respect the selected local launch path on its first poll."""
        roots = [str(self.home / kind) for kind in ('workspaces', 'plan-sync')]
        process = self.launch('fixture input', session_options=['--no-daemon-fallback', '--local-handoffs', *roots],
                              RC_TEST_STATUSES='disabled')
        self.assertEqual(process.wait(timeout=8), 23)
        self.assertEqual([event['state'] for event in self.events() if event['kind'] == 'status'], ['disabled'])
        client = self.wait_event('client')
        self.assertFalse(client['remote'])
        self.assertEqual(client['args'], ['--add-dir', roots[0], '--add-dir', roots[1], '--no-daemon',
                                          'fixture input'])
        self.assert_gone(self.wait_event('server')['pid'])
        self.assertIn(b'account/configuration', process.stderr.read())

    def test_ctrl_c_during_connection_wait_cleans_server_without_starting_client(self):
        """Cancelling startup must not wait for the VPN or launch a fallback session."""
        process = self.launch(session_options=['--wait-for-connection'],
                              RC_TEST_STATUSES='connecting', RC_TEST_BLOCK_STATUS='1')
        self.wait_event('status')
        server = self.wait_event('server')
        os.killpg(process.pid, signal.SIGINT)
        self.assertEqual(process.wait(timeout=3), 128 + signal.SIGINT)
        self.assert_gone(server['pid'])
        self.assertFalse(any(e['kind'] == 'client' for e in self.events()))

    def test_ctrl_c_in_running_client_does_not_stop_its_server(self):
        """The TUI owns Ctrl-C once running; cancelling a turn must keep RC alive."""
        process = self.launch(RC_TEST_WAIT='1', RC_TEST_HANDLE_INT='1', RC_TEST_STATUSES='connecting')
        self.wait_event('client')
        server = self.wait_event('server')
        os.killpg(process.pid, signal.SIGINT)
        self.wait_event('client_interrupt')
        self.assertIsNone(process.poll())
        os.kill(server['pid'], 0)
        process.terminate()
        self.assertEqual(process.wait(timeout=10), 128 + signal.SIGTERM)
        self.assert_gone(server['pid'])

    def test_server_death_ends_only_its_terminal_without_replaying_prompt(self):
        """Restarting the original command after a live server crash could duplicate work."""
        process = self.launch('do work', RC_TEST_WAIT='1', RC_TEST_STATUSES='connecting')
        client = self.wait_event('client')
        server = self.wait_event('server')
        os.kill(server['pid'], signal.SIGKILL)
        self.assertEqual(process.wait(timeout=10), 1)
        self.assert_gone(client['pid'])
        self.assertEqual(len([e for e in self.events() if e['kind'] == 'client']), 1)

    def test_timeout_stops_server_group_without_touching_another_session(self):
        """Killing only an npm-style parent leaves the real server holding the box."""
        other = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'], start_new_session=True)
        self.addCleanup(other.wait)
        self.addCleanup(other.kill)
        process = self.launch(RC_TEST_STUBBORN='1')
        descendant = self.wait_event('descendant')['child']
        try:
            self.assertEqual(process.wait(timeout=10), 23)
            server = self.wait_event('server')
            self.assert_gone(server['pid'])
            deadline = time.monotonic() + 2
            while time.monotonic() < deadline:
                stat_path = Path(f'/proc/{descendant}/stat')
                if not stat_path.exists() or stat_path.read_text().split()[2] == 'Z':
                    break
                time.sleep(.02)
            else:
                self.fail('Server descendant remained running after supervisor exit')
            self.assertIsNone(other.poll())
            self.assertFalse(Path(server['path']).parent.exists())
            self.assertEqual(self.launch().wait(timeout=10), 23)
        finally:
            with contextlib.suppress(ProcessLookupError):
                os.kill(descendant, signal.SIGKILL)
