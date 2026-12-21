"""Host sessions must retain each launch's environment without owning the host."""
import fcntl
import json
import os
from pathlib import Path
import pty
import select
import shutil
import signal
import socket
import struct
import subprocess
import sys
import tempfile
import termios
import threading
import time
import unittest
from unittest import mock

from agent_box import paths, runtime, sessions
from agent_box.config import Config
from agent_box.workspace import Workspace
from test_runtime import IsolatedRuntimeTest


class HostLaunchDecisionTests(IsolatedRuntimeTest):
    def test_standalone_host_launch_admits_and_releases_with_read_only_home(self):
        """A relocated state profile must work without access to the Desktop state directory."""
        from agent_box.launch_options import LaunchOptions

        root = runtime.STATE_ROOT / "project"
        root.mkdir(parents=True)
        config = Config()
        config.host.herdr_desktop = False
        config.workflow.enabled = False
        workspace = Workspace(root, root)
        lock_root = root.parent.parent / "shared-locks"
        with (mock.patch.object(paths, 'HOST_PRIVATE_STATE_ROOT', Path('/proc/agent-box-private/state')),
              mock.patch.object(paths, 'HOST_LOCK_ROOT', lock_root),
              mock.patch.object(runtime, 'resolved_workspace', return_value=workspace),
              mock.patch.object(runtime, 'launch_config', return_value=config),
              mock.patch.object(runtime.shutil, 'which', return_value='/test/bin/codex'),
              mock.patch.object(runtime.subprocess, 'call', return_value=0) as launch):
            self.assertEqual(runtime.host_main('codex', [], LaunchOptions(host=True, tmux=False)), 0)
            launch.assert_called_once()
            self.assertIn('/test/bin/codex', launch.call_args.args[0])
            state = runtime.workspace_runtime_state(workspace).root
            self.assertFalse(runtime.host_k3s.has_owners(state))
            self.assertTrue(paths.host_admission_lock().is_file())
            self.assertTrue(paths.shared_workspace_lock_path(state.name).is_file())

    def test_host_lock_open_rejects_symlinks_and_special_files(self):
        """A predictable runtime path must never follow a precreated lock or directory alias."""
        from agent_box.errors import AgentBoxError

        root = runtime.STATE_ROOT
        real = root / "other-directory"
        real.mkdir(parents=True, mode=0o700)
        link = root / "linked-locks"
        link.symlink_to(real, target_is_directory=True)
        with self.assertRaisesRegex(AgentBoxError, "host lock directory"), runtime.host_coordination_lock(link / "lock"):
            self.fail("followed a link to an existing directory")
        self.assertFalse((real / "lock").exists())

        alias = real / "lock"
        alias.symlink_to(root / "unrelated")
        with self.assertRaisesRegex(AgentBoxError, "host lock"), runtime.host_coordination_lock(alias):
            self.fail("followed a link to an unrelated file")
        self.assertFalse((root / "unrelated").exists())
        alias.unlink()
        os.mkfifo(alias)
        with self.assertRaisesRegex(AgentBoxError, "unsafe host lock file"), runtime.host_coordination_lock(alias):
            self.fail("a special file cannot coordinate independent processes")

    def test_current_codex_management_commands_preserve_direct_dispatch(self):
        """Management commands verified from local CLI help must not create sessions."""
        cases = [[name] for name in ('agents', 'plugin', 'remote-control', 'update', 'doctor',
                                    'queue', 'archive', 'delete', 'migrate-rollouts', 'unarchive', 'exec-server')]
        cases += [['--local-provider', 'ollama', 'doctor'], ['--remote', 'unix://example', 'doctor'],
                  ['--remote-auth-token-env', 'TEST_NAME', 'doctor'], ['resume', '--help']]
        with mock.patch.dict(os.environ, {'PATH': os.defpath}, clear=True), \
             mock.patch.object(runtime, 'resolve_workspace', return_value=Workspace(Path('/tmp'), Path('/tmp'))), \
             mock.patch.object(runtime, 'launch_config', return_value=Config()), \
             mock.patch.object(runtime.shutil, 'which', return_value='/bin/codex'), \
             mock.patch.object(runtime, 'tmux_enabled', return_value=True), \
             mock.patch.object(runtime, 'host_tmux_launch') as wrapped, \
             mock.patch.object(runtime.subprocess, 'call', return_value=0) as direct:
            for args in cases:
                with self.subTest(args=args):
                    runtime.host_main('codex', args)
                    self.assertEqual(wrapped.call_count, 0)
                    self.assertEqual(direct.call_args.args[0], ['/bin/codex', *args])

    def test_host_selection_errors_name_the_host(self):
        """Host attach must not send the user looking for a workspace container."""
        from agent_box.errors import AgentBoxError
        with mock.patch.object(runtime.shutil, 'which', return_value='/usr/bin/tmux'), \
             mock.patch.object(runtime.sys, 'stdin', mock.Mock(isatty=lambda: True)), \
             mock.patch.object(runtime.sys, 'stdout', mock.Mock(isatty=lambda: True)), \
             mock.patch.object(runtime, 'resolved_workspace', return_value=Workspace(Path('/tmp'), Path('/tmp'))):
            for names, args in (([], []), (['one'], ['missing']), (['one', 'two'], [])):
                with mock.patch.object(runtime, 'tmux_sessions', return_value=names), \
                     self.assertRaisesRegex(AgentBoxError, 'host'):
                    runtime.host_session_main(args)

    def test_batch_and_management_stay_direct_with_a_terminal(self):
        """A TTY alone does not make print/exec or CLI management interactive."""
        for agent, argv in (
            ('claude', ['-p', 'hello']), ('claude', ['--print=hello']),
            ('claude', ['--version']), ('claude', ['plugin', 'list']),
            ('claude', ['import', 'codex', '--dry-run']), ('claude', ['import', 'codex', '--yes']),
            ('claude', ['--model', 'opus', 'import', 'codex', '--dry-run']),
            ('claude', ['--effort', 'low', 'import', 'codex', '--dry-run']),
            ('claude', ['--effort', 'low', 'import', 'codex', '--yes=digest']),
            ('codex', ['exec', 'hello']), ('codex', ['--model', 'foo', 'exec', 'hello']),
            ('codex', ['mcp', 'list']), ('codex', ['--help']),
            ('agy', ['acp']), ('agy', ['-p', 'login']), ('agy', ['login', '--no-browser']),
        ):
            with self.subTest(agent=agent, argv=argv):
                self.assertFalse(runtime.host_interactive_invocation(agent, argv))
        for agent, argv in (('claude', []), ('codex', []), ('codex', ['--model', 'exec']),
                            ('codex', ['resume']), ('claude', ['--', '-p']), ('agy', ['-r', 'session'])):
            self.assertTrue(runtime.host_interactive_invocation(agent, argv))

    def test_missing_tmux_preserves_arguments_and_native_permissions(self):
        """An optional dependency must not prevent or change the direct launch."""
        with mock.patch.object(runtime, 'resolve_workspace', return_value=Workspace(Path('/tmp'), Path('/tmp'))), \
             mock.patch.object(runtime, 'launch_config', return_value=Config()), \
             mock.patch.object(runtime.shutil, 'which', side_effect=lambda name: '/bin/codex' if name == 'codex' else None), \
             mock.patch.object(runtime, 'tmux_enabled', return_value=True), \
             mock.patch.object(runtime.subprocess, 'call', return_value=7) as call, \
             mock.patch.object(runtime, 'warn') as warn:
            self.assertEqual(runtime.host_main('codex', ['hello']), 7)
        self.assertEqual(call.call_args.args[0][-2:], ['/bin/codex', 'hello'])
        self.assertIn('starting directly', warn.call_args.args[0])

    def test_tmux_error_never_retries_the_agent_directly(self):
        """The tmux client may fail after starting the agent; a retry duplicates work."""
        with mock.patch.object(runtime, 'resolve_workspace', return_value=Workspace(Path('/tmp'), Path('/tmp'))), \
             mock.patch.object(runtime, 'launch_config', return_value=Config()), \
             mock.patch.object(runtime.shutil, 'which', return_value='/bin/tmux'), \
             mock.patch.object(runtime, 'tmux_enabled', return_value=True), \
             mock.patch.object(runtime, 'host_tmux_launch', return_value=1), \
             mock.patch.object(runtime.subprocess, 'call') as direct:
            self.assertEqual(runtime.host_main('claude', []), 1)
        direct.assert_not_called()

    def test_launch_environment_is_private_and_absent_from_argv(self):
        """Secrets must travel via a consumed private file, not tmux arguments."""
        with tempfile.TemporaryDirectory() as tmp, \
             mock.patch.object(runtime, 'HOST_SESSIONS_ROOT', Path(tmp)), \
             mock.patch.object(runtime, 'tmux_sessions', return_value=[]), \
             mock.patch.object(runtime, 'tmux_session_exists', return_value=False):
            def launch(argv, **kwargs):
                self.assertFalse(list(Path(tmp).rglob('*.env.json')))
                payload, = paths.private_host_launch_root().joinpath(runtime.workspace_identity(
                    Workspace(Path(tmp), Path(tmp)))).glob('*.env.json')
                status = Path(argv[argv.index("agent-box-session") + 1])
                self.assertEqual(status.parent, payload.parent)
                self.assertFalse(status.is_relative_to(Path(tmp)))
                self.assertEqual(payload.stat().st_mode & 0o777, 0o600)
                self.assertEqual(json.loads(payload.read_text())['TOKEN'], 'private test value')
                self.assertEqual(os.fsencode(json.loads(payload.read_text())['BYTE_VALUE']), b'\xff')
                self.assertNotIn('private test value', str(argv))
                self.assertNotIn('TOKEN', kwargs['env'])
                return 1
            with mock.patch.object(runtime.subprocess, 'call', side_effect=launch):
                runtime.host_tmux_launch(Workspace(Path(tmp), Path(tmp)), 'codex',
                                         ['/bin/false'], {'TOKEN': 'private test value',
                                                         'BYTE_VALUE': os.fsdecode(b'\xff')}, '/usr/bin/tmux')
            self.assertFalse(list(Path(tmp).rglob('*.env.json')))

    def test_recovery_handoff_is_written_only_after_private_state_admission(self):
        """A writable mount of ordinary workspace state must never contain the host launch handoff."""
        state = runtime.STATE_ROOT
        root = state / "host-sessions"
        workspace = Workspace(state, state)
        host_root = root / runtime.workspace_identity(workspace)
        key = "a" * 32
        order = []

        def admit():
            self.assertFalse(list(state.parent.rglob("*.env.json")))
            order.append("admitted")

        def launch(argv, **kwargs):
            if "new-session" in argv:
                self.assertEqual(order, ["admitted"])
                self.assertEqual(Path(argv[argv.index("-S") + 1]), paths.private_host_tmux_socket(host_root))
                directory = paths.private_host_launch_root() / runtime.workspace_identity(workspace)
                handoff, = directory.glob("*.env.json")
                self.assertIn(str(handoff), argv)
                self.assertEqual(json.loads(handoff.read_text())["TOKEN"], "fixture")
                self.assertEqual(handoff.stat().st_mode & 0o777, 0o600)
                self.assertFalse(list(state.rglob("*.env.json")))
                order.append("created")
            if "attach-session" in argv:
                (host_root / f"codex-{key}.status").write_bytes(b"0")
            return 0

        with (mock.patch.object(paths, "STATE_ROOT", state),
              mock.patch.object(paths, "HOST_PRIVATE_STATE_ROOT", state.parent / "private"),
              mock.patch.object(runtime, "HOST_SESSIONS_ROOT", root),
              mock.patch.object(runtime, "tmux_sessions", return_value=[]),
              mock.patch.object(runtime.subprocess, "call", side_effect=launch)):
            rc = runtime.host_tmux_launch(workspace, "codex", ["/bin/true"], {"TOKEN": "fixture"},
                                          "/usr/bin/tmux", herdr_key=key, before_start=admit,
                                          on_started=lambda: order.append("committed"))
            self.assertEqual(rc, 0)
            self.assertFalse(list(state.parent.rglob("*.env.json")))
        self.assertEqual(order, ["admitted", "created", "committed"])

    def test_attach_clears_desktop_status_after_detaching_an_ordinary_host_session(self):
        """A status relay can be active when a launch had to fall back to ordinary tmux."""
        workspace = Workspace(runtime.STATE_ROOT, runtime.STATE_ROOT)
        with (mock.patch.object(runtime, "HOST_SESSIONS_ROOT", runtime.STATE_ROOT / "host-sessions"),
              mock.patch.object(runtime.shutil, "which", return_value="/usr/bin/tmux"),
              mock.patch.object(runtime.sys, "stdin", mock.Mock(isatty=lambda: True)),
              mock.patch.object(runtime.sys, "stdout", mock.Mock(isatty=lambda: True)),
              mock.patch.object(runtime, "resolved_workspace", return_value=workspace),
              mock.patch.object(runtime, "tmux_sessions", return_value=["codex-123456789abc"]),
              mock.patch.object(runtime.subprocess, "call", return_value=0),
              mock.patch.object(runtime.herdr, "terminal", return_value=True),
              mock.patch.object(runtime.herdr, "clear_status") as clear):
            self.assertEqual(runtime.host_session_main([]), 0)
        clear.assert_called_once_with()

    def test_host_status_fallback_passes_the_tmux_executable_resolved_before_provider_overrides(self):
        """A provider-specific PATH may omit tmux while the launch shell can still start it."""
        from agent_box.errors import HerdrStateUnavailable
        config = Config()
        config.box.env.set["PATH"] = "/provider/bin"
        workspace = Workspace(runtime.STATE_ROOT, runtime.STATE_ROOT)
        with (mock.patch.object(runtime, "resolved_workspace", return_value=workspace),
              mock.patch.object(runtime, "launch_config", return_value=config),
              mock.patch.object(runtime, "desktop_launch", return_value=123),
              mock.patch.object(runtime.herdr, "codex_args", side_effect=lambda argv, **kwargs: argv),
              mock.patch.object(runtime.shutil, "which", side_effect=lambda name: "/usr/bin/tmux" if name == "tmux" else "/bin/codex"),
              mock.patch.object(runtime, "tmux_enabled", return_value=True),
              mock.patch.object(runtime, "host_tmux_launch",
                                side_effect=[HerdrStateUnavailable("fixture state unavailable"), 0]) as launch):
            self.assertEqual(runtime.host_main("codex", []), 0)
        self.assertEqual(launch.call_count, 2)
        command, env = launch.call_args.args[2:4]
        self.assertIn("--status-only", command)
        self.assertEqual(env["PATH"], "/provider/bin")
        self.assertEqual(env[runtime.herdr.HELPERS_ENV], str(Path("/usr/bin/tmux").resolve()))

    def test_long_private_socket_path_falls_back_to_starting_the_host_provider(self):
        """A pathname unsuitable for a Unix socket must not block ordinary host tmux."""
        workspace = Workspace(runtime.STATE_ROOT, runtime.STATE_ROOT)
        state = runtime.STATE_ROOT
        with (mock.patch.object(paths, "HOST_PRIVATE_STATE_ROOT", state / ("é" * 60)),
              mock.patch.object(runtime, "HOST_SESSIONS_ROOT", state / "host-sessions"),
              mock.patch.object(runtime, "resolved_workspace", return_value=workspace),
              mock.patch.object(runtime, "launch_config", return_value=Config()),
              mock.patch.object(runtime, "desktop_launch", return_value=123),
              mock.patch.object(runtime.herdr, "codex_args", side_effect=lambda argv, **kwargs: argv),
              mock.patch.object(runtime.herdr, "start_record") as prepare,
              mock.patch.object(runtime.shutil, "which", side_effect=lambda name: f"/usr/bin/{name}"),
              mock.patch.object(runtime, "tmux_enabled", return_value=True),
              mock.patch.object(runtime, "tmux_sessions", return_value=[]),
              mock.patch.object(runtime.subprocess, "call", return_value=0) as launch):
            self.assertEqual(runtime.host_main("codex", []), 0)
        prepare.assert_not_called()
        launch.assert_called_once()
        argv = launch.call_args.args[0]
        self.assertIn("-L", argv)
        self.assertIn("--status-only", argv)

    def test_client_gets_the_launch_locale_but_no_secrets(self):
        """tmux renders through the client's locale; nothing else joins the sanitized env."""
        with tempfile.TemporaryDirectory() as tmp, \
             mock.patch.object(runtime, 'HOST_SESSIONS_ROOT', Path(tmp)), \
             mock.patch.object(runtime, 'tmux_sessions', return_value=[]), \
             mock.patch.object(runtime, 'tmux_session_exists', return_value=False):
            environment = {'TOKEN': 'private test value', 'LANG': 'de_DE.UTF-8',
                           'LC_CTYPE': 'de_DE.UTF-8', 'LC_ALL': 'de_DE.UTF-8'}
            with mock.patch.object(runtime.subprocess, 'call', return_value=1) as launch:
                runtime.host_tmux_launch(Workspace(Path(tmp), Path(tmp)), 'codex',
                                         ['/bin/false'], environment, '/usr/bin/tmux')
        client_env = launch.call_args.kwargs['env']
        for key in ('LANG', 'LC_CTYPE', 'LC_ALL'):
            self.assertEqual(client_env[key], 'de_DE.UTF-8')
        self.assertNotIn('TOKEN', client_env)
        self.assertEqual(client_env['PATH'], os.defpath)

    def test_host_recorder_uses_shell_from_the_callers_path(self):
        """The sanitized server PATH must not hide an otherwise installed shell."""
        with tempfile.TemporaryDirectory() as tmp, \
             mock.patch.object(runtime, 'HOST_SESSIONS_ROOT', Path(tmp)), \
             mock.patch.object(runtime.shutil, 'which', return_value='/custom/bin/bash'), \
             mock.patch.object(runtime, 'tmux_sessions', return_value=[]), \
             mock.patch.object(runtime, 'tmux_session_exists', return_value=False):
            def launch(argv, **kwargs):
                self.assertIn('/custom/bin/bash', argv)
                return 1
            with mock.patch.object(runtime.subprocess, 'call', side_effect=launch):
                runtime.host_tmux_launch(Workspace(Path(tmp), Path(tmp)), 'codex',
                                         ['/bin/false'], {'PATH': '/custom/bin'}, '/usr/bin/tmux')

    def test_missing_host_recorder_shell_is_actionable_before_start(self):
        """The optional wrapper must explain its dependency without starting work."""
        from agent_box.errors import AgentBoxError
        with mock.patch.object(runtime.shutil, 'which', return_value=None), \
             mock.patch.object(runtime.subprocess, 'call') as launch, \
             self.assertRaisesRegex(AgentBoxError, 'bash on PATH.*--no-tmux'):
            runtime.host_tmux_launch(Workspace(Path('/tmp'), Path('/tmp')), 'codex',
                                     ['/bin/false'], {}, '/usr/bin/tmux')
        self.assertEqual(launch.call_count, 0)


@unittest.skipUnless(shutil.which('tmux'), 'native tmux is not installed')
class NativeHostSessionsTests(unittest.TestCase):
    """Real PTYs/tmux; only temporary state, synthetic agents and private servers."""
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix='ab-native-host-')
        self.root = Path(self.tmp.name)
        self.state = self.root / 'state'
        self.projects = [self.root / 'one', self.root / 'two']
        for path in self.projects:
            path.mkdir()
        self.clients = []
        self.patch = mock.patch.object(runtime, 'HOST_SESSIONS_ROOT', self.state)
        self.patch.start()
        self.addCleanup(self.cleanup)

    def cleanup(self):
        for project in self.projects:
            subprocess.run(sessions.tmux_argv('kill-server', host_root=self.session_root(project)),
                           capture_output=True, env=sessions.host_tmux_env())
        for pid, fd in self.clients:
            try:
                os.kill(pid, signal.SIGTERM)
                os.waitpid(pid, 0)
            except (ProcessLookupError, ChildProcessError):
                pass
            os.close(fd)
        self.patch.stop()
        self.tmp.cleanup()

    def session_root(self, project):
        return self.state / runtime.workspace_identity(Workspace(project, project))

    def spawn(self, project, *, output=None, environment=None, attach=False, argv=None):
        pid, fd = pty.fork()
        if pid == 0:
            try:
                os.environ.pop('TMUX', None)
                os.environ['TERM'] = 'xterm-256color'
                os.chdir(project)
                if attach:
                    runtime.resolve_workspace = lambda **_: Workspace(project, project)
                    rc = runtime.host_session_main([])
                else:
                    if argv is None:
                        script = ('import json,os,sys; from pathlib import Path; '
                                  'Path(sys.argv[1]).write_text(json.dumps(dict(os.environ))); '
                                  'print("ready",flush=True); sys.exit(int(input()))')
                        argv = [sys.executable, '-c', script, str(output)]
                    rc = runtime.host_tmux_launch(
                        Workspace(project, project), 'codex', argv, environment, shutil.which('tmux'))
                os._exit(rc)
            except BaseException:
                import traceback
                traceback.print_exc()
                os._exit(99)
        fcntl.ioctl(fd, termios.TIOCSWINSZ, struct.pack('HHHH', 24, 100, 0, 0))
        self.clients.append((pid, fd))
        return pid, fd

    def until(self, predicate):
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            if predicate():
                return
            ready, _, _ = select.select([fd for _, fd in self.clients], [], [], 0.02)
            for fd in ready:
                try:
                    os.read(fd, 65536)
                except OSError:
                    pass
        self.fail('native tmux did not reach the expected state within 10 seconds')

    def wait_client(self, client):
        pid, fd = client
        result = []
        def exited():
            found, status = os.waitpid(pid, os.WNOHANG)
            if found:
                result.append(os.waitstatus_to_exitcode(status))
            return bool(found)
        self.until(exited)
        self.clients.remove(client)
        os.close(fd)
        return result[0]

    def test_detach_environment_reattach_exit_and_project_stop(self):
        """Reuse a live server without stale secrets, then stop only its project."""
        project, other = self.projects
        first_output = self.root / 'first.json'
        first = self.spawn(project, output=first_output,
                           environment={'PATH': os.defpath, 'TERM': 'xterm', 'OLD_ONLY': 'old', 'VALUE': 'first'})
        self.until(first_output.exists)
        os.write(first[1], b'\x1cd')
        self.assertEqual(self.wait_client(first), 0)
        self.assertEqual(len(sessions.tmux_sessions(None, host_root=self.session_root(project))), 1)

        second_output = self.root / 'second.json'
        second = self.spawn(project, output=second_output,
                            environment={'PATH': os.defpath, 'TERM': 'xterm', 'VALUE': 'second secret',
                                         os.fsdecode(b'KEY-\xff'): os.fsdecode(b'\xfe')})
        self.until(second_output.exists)
        actual = json.loads(second_output.read_text())
        self.assertEqual(actual['VALUE'], 'second secret')
        self.assertEqual(os.fsencode(actual[os.fsdecode(b'KEY-\xff')]), b'\xfe')
        self.assertNotIn('OLD_ONLY', actual)
        self.assertIn('TMUX_PANE', actual)
        self.assertFalse(list(self.session_root(project).glob('*.env.json')))
        os.write(second[1], b'7\n')
        self.assertEqual(self.wait_client(second), 7)

        attached = self.spawn(project, attach=True)
        self.until(lambda: subprocess.run(
            sessions.tmux_argv('list-clients', '-F', '#{client_pid}', host_root=self.session_root(project)),
            capture_output=True, text=True, env=sessions.host_tmux_env()).stdout.strip())
        os.write(attached[1], b'9\n')
        self.assertEqual(self.wait_client(attached), 9)

        live = []
        for index, location in enumerate(self.projects):
            output = self.root / f'live-{index}.json'
            client = self.spawn(location, output=output, environment={'PATH': os.defpath, 'TERM': 'xterm'})
            self.until(output.exists)
            live.append(client)
        with mock.patch.object(runtime, 'resolved_workspace', return_value=Workspace(project, project)):
            self.assertEqual(runtime.host_session_main([], stop=True), 0)
        self.assertIn(self.wait_client(live[0]), (0, 1))
        self.assertEqual(len(sessions.tmux_sessions(None, host_root=self.session_root(other))), 1)
        os.write(live[1][1], b'0\n')
        self.assertEqual(self.wait_client(live[1]), 0)

    def test_closed_terminal_preserves_the_agent_for_a_new_client(self):
        """Closing the real PTY must not kill the detached pane process."""
        project = self.projects[0]
        output = self.root / 'closed.json'
        client = self.spawn(project, output=output, environment={'PATH': os.defpath, 'TERM': 'xterm'})
        self.until(output.exists)
        self.clients.remove(client)
        os.close(client[1])
        self.until(lambda: os.waitpid(client[0], os.WNOHANG)[0])
        self.assertEqual(len(sessions.tmux_sessions(None, host_root=self.session_root(project))), 1)
        attached = self.spawn(project, attach=True)
        self.until(lambda: subprocess.run(
            sessions.tmux_argv('list-clients', '-F', '#{client_pid}', host_root=self.session_root(project)),
            capture_output=True, text=True, env=sessions.host_tmux_env()).stdout.strip())
        os.write(attached[1], b'0\n')
        self.assertEqual(self.wait_client(attached), 0)

    def test_tmux_command_separators_reach_the_agent_as_literal_arguments(self):
        """tmux parses a trailing semicolon even after the new-session option terminator."""
        output = self.root / 'argv.json'
        args = ['--system-prompt', ';', 'two words;', r'\;', r'\\;', ';;', 'a;b', '', 'tail']
        script = ('import json,sys; from pathlib import Path; '
                  'Path(sys.argv[1]).write_text(json.dumps(sys.argv[2:]))')
        client = self.spawn(self.projects[0], argv=[sys.executable, '-c', script, str(output), *args],
                            environment={'PATH': os.defpath, 'TERM': 'xterm'})
        self.assertEqual(self.wait_client(client), 0)
        self.assertEqual(json.loads(output.read_text()), args)

    def test_non_latin_pane_text_reaches_a_utf8_client_verbatim(self):
        """A client that declares a UTF-8 locale must see the pane's text, not underscores.

        tmux picks UTF-8 from the *client's* locale and draws "_" for every
        other character, so the sanitized launch environment has to carry it.
        """
        project = self.projects[0]
        argv = [sys.executable, '-c',
                'import sys; print("こんにちは世界", flush=True); sys.stdin.read(1)']
        client = self.spawn(project, argv=argv, environment={
            'PATH': os.defpath, 'TERM': 'xterm',
            'LANG': 'C.UTF-8', 'LC_ALL': 'C.UTF-8', 'LC_CTYPE': 'C.UTF-8'})
        _, fd = client
        seen = b''
        deadline = time.monotonic() + 10
        target = 'こんにちは世界'.encode()
        while time.monotonic() < deadline and target not in seen and b'_____' not in seen:
            ready, _, _ = select.select([fd], [], [], 0.05)
            if ready:
                try:
                    seen += os.read(fd, 65536)
                except OSError:
                    break
        self.assertIn(target, seen)
        os.write(fd, b'\n')
        self.assertEqual(self.wait_client(client), 0)

    def test_posix_byte_paths_work_for_project_and_session_state(self):
        """Normal filesystem bytes must survive identity hashing and tmux argv."""
        project = self.root / os.fsdecode(b'project-\xff')
        project.mkdir()
        self.projects[0] = project
        self.state = self.root / os.fsdecode(b'state-\xfe')
        output = self.root / 'byte-path.json'
        with mock.patch.object(runtime, 'HOST_SESSIONS_ROOT', self.state):
            client = self.spawn(project, output=output, environment={'PATH': os.defpath, 'TERM': 'xterm'})
            self.until(output.exists)
            os.write(client[1], b'0\n')
            self.assertEqual(self.wait_client(client), 0)

    def test_recorder_shell_survives_an_empty_sanitized_path(self):
        """Use the caller's installed Bash even when the server PATH cannot find it."""
        project = self.projects[0]
        empty = self.root / 'empty-bin'
        empty.mkdir()
        output = self.root / 'shell-path.json'
        with mock.patch.object(runtime.os, 'defpath', str(empty)):
            client = self.spawn(project, output=output, environment={'TERM': 'xterm'})
            self.until(output.exists)
            os.write(client[1], b'0\n')
            self.assertEqual(self.wait_client(client), 0)

    def test_listing_while_the_server_exits_finds_no_sessions(self):
        """Right after kill-server tmux answers 'server exited unexpectedly'; stop then polled into an error."""
        root = self.session_root(self.projects[0])
        socket_name = sessions.tmux_argv(host_root=root)[-1]
        server = ['tmux', '-f', os.devnull, '-L', socket_name]
        env = sessions.host_tmux_env()
        subprocess.run([*server, 'new-session', '-d', 'sleep 60'], check=True, env=env)
        path = subprocess.run([*server, 'display-message', '-p', '#{socket_path}'],
                              check=True, capture_output=True, text=True, env=env).stdout.strip()
        subprocess.run([*server, 'kill-server'], check=True, env=env)

        def gone():
            with socket.socket(socket.AF_UNIX) as probe:
                return probe.connect_ex(path) != 0
        self.until(gone)
        if os.path.exists(path):
            os.unlink(path)
        # Accepting and closing at once is exactly what a server caught mid-exit does.
        listener = socket.socket(socket.AF_UNIX)
        listener.bind(path)
        self.addCleanup(os.unlink, path)
        self.addCleanup(listener.close)
        listener.listen()

        def exiting_server():
            try:
                while True:
                    listener.accept()[0].close()
            except OSError:
                pass
        threading.Thread(target=exiting_server, daemon=True).start()
        self.assertEqual(sessions.tmux_sessions(None, host_root=root), [])

    def test_socket_discovery_survives_a_changed_tmux_tmpdir(self):
        """A later shell must find and stop the same project's existing server."""
        project = self.projects[0]
        original, changed = self.root / 'tmp-a', self.root / 'tmp-b'
        original.mkdir()
        changed.mkdir()
        output = self.root / 'tmpdir.json'
        try:
            with mock.patch.dict(os.environ, {'TMUX_TMPDIR': str(original)}):
                client = self.spawn(project, output=output, environment={'PATH': os.defpath, 'TERM': 'xterm'})
                self.until(output.exists)
                os.write(client[1], b'\x1cd')
                self.assertEqual(self.wait_client(client), 0)
            with mock.patch.dict(os.environ, {'TMUX_TMPDIR': str(changed)}):
                self.assertEqual(len(sessions.tmux_sessions(None, host_root=self.session_root(project))), 1)
                attached = self.spawn(project, attach=True)
                self.until(lambda: subprocess.run(
                    sessions.tmux_argv('list-clients', '-F', '#{client_pid}', host_root=self.session_root(project)),
                    capture_output=True, text=True, env=sessions.host_tmux_env()).stdout.strip())
                os.write(attached[1], b'\x1cd')
                self.assertEqual(self.wait_client(attached), 0)
                with mock.patch.object(runtime, 'resolved_workspace', return_value=Workspace(project, project)):
                    self.assertEqual(runtime.host_session_main([], stop=True), 0)
            self.assertEqual(sessions.tmux_sessions(None, host_root=self.session_root(project)), [])
        finally:
            with mock.patch.dict(os.environ, {'TMUX_TMPDIR': str(original)}):
                subprocess.run(sessions.tmux_argv('kill-server', host_root=self.session_root(project)),
                               capture_output=True, env=sessions.host_tmux_env())


class HostTmuxEnvironmentTests(unittest.TestCase):
    def test_production_clients_ignore_an_inherited_tmux_directory(self):
        """Every shell must reach the same server; the runner's socket override must not hide a regression here."""
        with mock.patch.object(sessions, 'HOST_TMUX_TMPDIR', None):
            env = sessions.host_tmux_env({'TMUX_TMPDIR': '/elsewhere', 'TMUX': '/tmp/x,1,0', 'PATH': '/bin'})
        self.assertEqual(env, {'PATH': '/bin'})
