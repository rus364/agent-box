import contextlib
import io
import os
import pty
import re
import select
import shutil
import socket
import stat
import subprocess
import tempfile
import termios
import threading
import time
import unittest
from contextlib import nullcontext
from pathlib import Path
from unittest import mock

from agent_box import herdr, paths, runtime, sessions
from agent_box.errors import AgentBoxError
from agent_box.workspace import Workspace


class TmuxDecisionTests(unittest.TestCase):
    def _tty(self, value=True):
        return mock.patch.multiple(
            runtime.sys,
            stdin=mock.Mock(isatty=mock.Mock(return_value=value)),
            stdout=mock.Mock(isatty=mock.Mock(return_value=value)),
        )

    def test_interactive_agent_session_is_detachable(self):
        with self._tty():
            for agent in ("claude", "codex", "agy", "shell"):
                self.assertTrue(runtime.tmux_enabled(agent), agent)

    def test_diagnostic_command_is_never_wrapped(self):
        with self._tty():
            self.assertFalse(runtime.tmux_enabled("doctor"))

    def test_piped_run_is_never_wrapped(self):
        """`claude -p ...` and CI must keep writing straight to the caller."""
        with self._tty(False):
            self.assertFalse(runtime.tmux_enabled("claude"))

    def test_no_tmux_disables_wrapping(self):
        with self._tty():
            self.assertFalse(runtime.tmux_enabled("claude", allowed=False))


class TmuxSessionCommandTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.state = runtime.WorkspaceRuntimeState(
            root=Path(self.tmp.name), git=Path(self.tmp.name) / "git", gh=Path(self.tmp.name) / "gh", glab=Path(self.tmp.name) / "glab",
        )

    def test_box_recorder_ignores_other_clients_shell_startup(self):
        """A stale PATH or BASH_ENV must not run before the selected session."""
        startup = self.state.root / "startup"
        startup.write_text("exit 77")
        for agent in runtime.TMUX_AGENTS:
            session = runtime.tmux_session(agent, self.state)
            argv = session.wrap(["/bin/sh", "-c", "exit 23"])
            subprocess.run(argv[argv.index("--") + 1:], check=True,
                           env={"PATH": "/missing", "BASH_ENV": str(startup)})
            self.assertEqual(session.status_path.read_text(), "23")

    def test_session_is_per_launch_not_per_agent(self):
        """Two `agent-box claude` runs stay two independent Claude sessions."""
        session = runtime.tmux_session("claude", self.state)
        self.assertTrue(session.name.startswith("claude-"))
        self.assertNotEqual(session.name, runtime.tmux_session("claude", self.state).name)
        self.assertEqual(session.status_path.parent, self.state.root / "sessions")
        self.assertTrue(session.status_path.parent.is_dir())

    def test_recycled_launcher_pid_cannot_replay_a_detached_panes_exit(self):
        """An old pane can finish without a client to consume its status file."""
        previous = runtime.tmux_session("mcode", self.state)
        previous.status_path.write_text("42\n")
        current = runtime.tmux_session("mcode", self.state)
        with mock.patch.object(runtime, "tmux_session_exists", return_value=True):
            self.assertEqual(current.finish("box", 0), 0)
        self.assertEqual(previous.recorded_status(), 42)

    def test_wrapped_command_survives_the_client_and_keeps_arguments_verbatim(self):
        session = runtime.tmux_session("claude", self.state)
        argv = session.wrap(["claude", "--model", "opus", "a prompt with spaces"])
        self.assertEqual(argv[0], "tmux")
        self.assertIn("-L", argv)
        self.assertIn(sessions.TMUX_SOCKET, argv)
        self.assertIn(str(sessions.TMUX_CONFIG_PATH), argv)
        self.assertIn("new-session", argv)
        self.assertEqual(argv[argv.index("-s") + 1], session.name)
        # tmux passes the trailing argv through without re-splitting it, so
        # the agent's own arguments must remain individual argv entries.
        self.assertEqual(argv[-4:], ["claude", "--model", "opus", "a prompt with spaces"])
        self.assertIn(str(session.status_path), argv)

    def test_recorded_status_is_the_agents_own_exit_code(self):
        session = runtime.tmux_session("claude", self.state)
        session.status_path.write_text("7\n")
        self.assertEqual(session.finish("box", 0), 7)
        # Reading consumes it: nothing is left to mislead a later launch.
        self.assertFalse(session.status_path.exists())

    def test_only_a_complete_regular_exit_code_can_finish_a_session(self):
        """A shared filename may be absent, still in use, or occupied by an unrelated object."""
        session = runtime.tmux_session("codex", self.state)
        path = session.status_path
        valid = path.with_name("valid")
        valid.write_bytes(b"255\n")
        self.assertIsNone(runtime.herdr.recorded_exit(path, strict=True))
        for value in (b"256", b"-1", b"0\x00", b"1 2", b"0" * 6):
            with self.subTest(value=value):
                path.write_bytes(value)
                with self.assertRaises(ValueError):
                    runtime.herdr.recorded_exit(path, strict=True)
                self.assertIsNone(session.recorded_status())
                path.unlink()
        with path.open("wb") as sparse:
            sparse.truncate(32 * 1024 * 1024)
        with mock.patch.object(os, "read", wraps=os.read) as read:
            self.assertIsNone(session.recorded_status())
            self.assertLessEqual(read.call_args.args[1], 5)
        path.unlink()
        with socket.socket(socket.AF_UNIX) as sock:
            for make in (lambda: os.mkfifo(path), lambda: sock.bind(str(path)), lambda: path.symlink_to(valid),
                         lambda: os.link(valid, path), path.mkdir):
                make()
                with self.assertRaises((ValueError, OSError)):
                    runtime.herdr.recorded_exit(path, strict=True)
                self.assertIsNone(session.recorded_status())
                if path.is_dir():
                    path.rmdir()
                else:
                    path.unlink()
        path.touch()
        with (mock.patch.object(os, "fstat", return_value=mock.Mock(st_mode=stat.S_IFCHR)),
              mock.patch.object(os, "open", wraps=os.open) as opened):
            self.assertIsNone(session.recorded_status())
            self.assertTrue(opened.call_args.args[1] & os.O_PATH)
        self.assertIsNone(runtime.herdr.recorded_exit(path, strict=True))
        path.write_bytes(valid.read_bytes())
        self.assertEqual(session.recorded_status(), 255)
        self.assertEqual(valid.read_bytes(), b"255\n")

    def test_cleanup_preserves_an_entry_swapped_after_status_validation(self):
        """Consuming one exit code must never delete a replacement at the reserved name."""
        session = runtime.tmux_session("codex", self.state)
        path = session.status_path
        path.write_bytes(b"1")
        replacement = path.with_name("replacement")
        replacement.write_bytes(b"2")
        rename = os.rename
        def save_before_claim(*args, **kwargs):
            replacement.replace(path)
            return rename(*args, **kwargs)
        with sessions.exit_status(path) as (rc, opened):
            self.assertEqual(rc, 1)
            with mock.patch.object(os, "rename", side_effect=save_before_claim):
                sessions.discard_status(path, opened, host=False)
        self.assertEqual(path.read_bytes(), b"2")
        directory = path.parent
        with sessions.exit_status(path) as (_, opened):
            directory.rename(directory.with_name("original"))
            other = directory.with_name("other")
            other.mkdir()
            (other / path.name).write_bytes(b"3")
            directory.symlink_to(other)
            sessions.discard_status(path, opened, host=False)
        with self.assertRaises(OSError):
            runtime.herdr.recorded_exit(path, strict=True)
        self.assertIsNone(session.recorded_status())
        self.assertEqual(path.read_bytes(), b"3")

    def test_failed_session_names_the_same_launch_mode_and_keeps_provider_status(self):
        """The client may return zero even when the pane died before the provider could identify itself."""
        for agent in runtime.LAUNCH_AGENTS:
            for host in (False, True):
                with self.subTest(agent=agent, host=host):
                    session = runtime.tmux_session(agent, self.state)
                    host_root = session.status_path.parent if host else None
                    for provider in ("", "custom") if agent == "codex" else ("",):
                        session.status_path.write_text("1\n")
                        with contextlib.redirect_stderr(io.StringIO()) as stderr:
                            self.assertEqual(session.finish(None if host else "box", 0, host_root=host_root,
                                                            api_provider=provider), 1)
                        selector = f"ext {provider} {agent}" if provider else agent
                        self.assertIn(f"--no-tmux {selector}", stderr.getvalue())
                        self.assertEqual("--host" in stderr.getvalue(), host)
                        self.assertIn("status 1", stderr.getvalue())
                        self.assertNotIn("resume", stderr.getvalue())

    def test_a_clean_session_end_is_reported_only_by_its_status(self):
        session = runtime.tmux_session("claude", self.state)
        session.status_path.write_text("0\n")
        with contextlib.redirect_stderr(io.StringIO()) as stderr:
            self.assertEqual(session.finish("box", 0), 0)
        self.assertEqual(stderr.getvalue(), "")

    def test_detached_session_reports_zero_and_says_how_to_return(self):
        session = runtime.tmux_session("claude", self.state)
        with mock.patch.object(runtime, "tmux_session_exists", return_value=True):
            self.assertEqual(session.finish("box", 0), 0)

    def test_desktop_exit_without_a_result_cannot_look_like_a_successful_detach(self):
        """A lost exit code is an error once neither a recorded result nor a pane can be found."""
        session = runtime.tmux_session("codex", self.state, key="a" * 32)
        for container, host_root in (("box", None), (None, self.state.root)):
            with self.subTest(host=host_root is not None):
                session.status_path.touch()
                with mock.patch.object(runtime, "tmux_session_exists", return_value=True):
                    self.assertEqual(session.finish(container, 0, host_root=host_root), 0)
                with (mock.patch.object(runtime, "tmux_session_exists", return_value=False),
                      contextlib.redirect_stderr(io.StringIO()) as stderr):
                    self.assertEqual(session.finish(container, 0, host_root=host_root), 1)
                    self.assertEqual(session.finish(container, 5, host_root=host_root), 5)
                    self.assertIn("Could not determine the provider exit status", stderr.getvalue())
                    self.assertIn("--no-tmux ext NAME codex", stderr.getvalue())
                    self.assertIn("Tmux client status 5", stderr.getvalue())
                session.status_path.unlink()

    def test_desktop_exit_reads_a_result_saved_during_the_pane_lookup(self):
        """The last pane can exit after the first status read, with a real result ready to use."""
        directory = self.state.root / "sessions"
        directory.mkdir()
        session = runtime.TmuxSession("codex-" + "b" * 32, directory / "session.status")

        def pane_exited(*args, **kwargs):
            session.status_path.write_bytes(b"0")
            return False

        with (mock.patch.object(runtime, "tmux_session_exists", side_effect=pane_exited),
              mock.patch.object(herdr, "retire_after_exit", return_value=True),
              contextlib.redirect_stderr(io.StringIO()) as stderr):
            self.assertEqual(session.finish("box", 0), 0)
        self.assertFalse(session.status_path.exists())
        self.assertEqual(stderr.getvalue(), "")

    def test_image_without_tmux_is_named_as_the_problem(self):
        session = runtime.tmux_session("claude", self.state)
        with mock.patch.object(runtime, "warn") as warn:
            self.assertEqual(session.finish("box", 127), 127)
        self.assertIn("build", warn.call_args[0][0])


class TmuxSessionListingTests(unittest.TestCase):
    def _run(self, returncode=0, stdout="", stderr=""):
        return mock.patch.object(
            sessions.subprocess, "run",
            return_value=mock.Mock(returncode=returncode, stdout=stdout, stderr=stderr),
        )

    def test_sessions_are_listed_by_name(self):
        """Names only: tmux still calls a dead terminal's ghost client attached."""
        with self._run(stdout="claude-11\ncodex-22\n"):
            self.assertEqual(sessions.tmux_sessions("box"), ["claude-11", "codex-22"])

    def test_desktop_and_ordinary_sessions_use_distinct_servers_and_list_together(self):
        """The live container exposes both servers even after host recovery files are lost."""
        desktop = "claude-" + "a" * 32
        normal = "claude-123"
        def listing(command, **kwargs):
            name = desktop if "-S" in command else normal
            return mock.Mock(returncode=0, stdout=name, stderr="")
        with tempfile.TemporaryDirectory() as directory, mock.patch.object(sessions.paths, "STATE_ROOT", Path(directory)), \
                mock.patch.object(sessions.subprocess, "run", side_effect=listing) as run:
            self.assertFalse(sessions.paths.herdr_state_root().exists())
            self.assertEqual(sessions.tmux_sessions("box"), [normal, desktop])
            self.assertEqual(run.call_count, 2)
            for name in (normal, desktop):
                self.assertTrue(sessions.tmux_session_exists("box", name))
                argv = runtime.TmuxSession(name, Path(directory) / name).wrap(["claude"])
                self.assertEqual(argv[:5], run.call_args.args[0][3:8])

    def test_box_without_a_server_has_no_sessions(self):
        with self._run(returncode=1, stderr="no server running on /tmp/tmux-1000/agent-box"):
            self.assertEqual(sessions.tmux_sessions("box"), [])

    def test_host_desktop_sessions_list_and_reattach_through_the_protected_socket(self):
        """List both host servers together and target only the selected one's socket."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            host_root = root / "state/host-sessions/workspace"
            private = root / "private"
            desktop = "claude-" + "a" * 32
            ordinary = "codex-" + "b" * 12

            def listing(argv, **kwargs):
                if "-S" in argv:
                    socket = Path(argv[argv.index("-S") + 1])
                    self.assertEqual(socket, paths.private_host_tmux_socket(host_root))
                    self.assertEqual(socket.parent, private)
                    return subprocess.CompletedProcess(argv, 0, desktop, "")
                self.assertIn("-L", argv)
                return subprocess.CompletedProcess(argv, 0, ordinary, "")

            with (mock.patch.object(paths, "HOST_PRIVATE_STATE_ROOT", private),
                  mock.patch.object(sessions.subprocess, "run", side_effect=listing) as run):
                self.assertEqual(sessions.tmux_sessions(None, host_root=host_root), [ordinary, desktop])
                self.assertEqual(run.call_count, 2)
                self.assertTrue(sessions.tmux_session_exists(None, desktop, host_root=host_root))
                self.assertIn("-S", run.call_args.args[0])
                self.assertTrue(sessions.tmux_session_exists(None, ordinary, host_root=host_root))
                self.assertIn("-L", run.call_args.args[0])

    def test_long_private_socket_path_leaves_ordinary_host_stop_available(self):
        """The standalone server remains stoppable when a private server cannot be opened."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ordinary = "claude-" + "a" * 12

            def tmux(argv, **kwargs):
                self.assertNotIn("-S", argv)
                stdout = ordinary if "list-sessions" in argv else ""
                return subprocess.CompletedProcess(argv, 0, stdout, "")

            with (mock.patch.object(paths, "HOST_PRIVATE_STATE_ROOT", root / ("é" * 60)),
                  mock.patch.object(runtime.shutil, "which", return_value="/usr/bin/tmux"),
                  mock.patch.object(sessions.subprocess, "run", side_effect=tmux) as run):
                self.assertEqual(runtime.stop_host_sessions(root / "workspace"), [ordinary])
            self.assertEqual(run.call_count, 2)
            self.assertIn("kill-server", run.call_args.args[0])

    def test_partial_discovery_reports_the_failed_socket_and_keeps_live_names(self):
        """A peer timeout leaves live panes attachable, but cannot prove any pane absent."""
        with tempfile.TemporaryDirectory() as directory, mock.patch.object(sessions.paths, "STATE_ROOT", Path(directory)):
            sessions.paths.herdr_state_root().mkdir(parents=True)
            for desktop in (True, False):
                failed = "Desktop" if desktop else "ordinary"
                name = "claude-123" if desktop else "codex-" + "a" * 32
                def listing(argv, **kwargs):
                    if ("-S" in argv) == desktop:
                        raise subprocess.TimeoutExpired(argv, 5)
                    return subprocess.CompletedProcess(argv, 0, name, "")
                with self.subTest(desktop=desktop), mock.patch.object(subprocess, "run", side_effect=listing) as run:
                    notices = []
                    names = sessions.tmux_sessions("box", on_partial=notices.append)
                    self.assertEqual(runtime.choose_session(names, None), name)
                    self.assertEqual(len(notices), 1)
                    self.assertIn(failed, notices[0])
                    run.reset_mock()
                    with self.assertRaisesRegex(AgentBoxError, failed):
                        sessions.tmux_sessions("box", desktop=desktop, strict=True)
                    self.assertEqual(run.call_count, 1)
                    with self.assertRaisesRegex(AgentBoxError, failed):
                        sessions.tmux_sessions("box", strict=True, on_partial=notices.append)
            empty = subprocess.CompletedProcess([], 1, "", "no server running")
            broken = subprocess.CompletedProcess([], 1, "", "error connecting: Permission denied")
            for peer, error in ((broken, "ordinary.*Desktop"), (empty, "ordinary")):
                with mock.patch.object(subprocess, "run", side_effect=[broken, peer]), self.assertRaisesRegex(AgentBoxError, error):
                    sessions.tmux_sessions("box", on_partial=self.fail)
            with mock.patch.object(subprocess, "run", return_value=empty):
                self.assertEqual(sessions.tmux_sessions("box", on_partial=self.fail), [])

    def test_missing_tmux_binary_asks_for_a_rebuild(self):
        with self._run(returncode=127, stderr='exec: "tmux": executable file not found in $PATH'):
            with self.assertRaises(AgentBoxError) as caught:
                sessions.tmux_sessions("box")
        self.assertIn("build", str(caught.exception))

    def test_operational_failure_is_reported_not_swallowed(self):
        with self._run(returncode=125, stderr="container is not running"):
            with self.assertRaises(AgentBoxError):
                sessions.tmux_sessions("box")


class ExistingSessionNoticeTests(unittest.TestCase):
    def test_session_left_by_a_closed_terminal_is_announced(self):
        """The ghost client makes such a session look attached, so the notice
        must not filter on attachment or it misses its only real case."""
        with mock.patch.object(runtime, "inspect_workspace_container", return_value={"State": {"Status": "running"}}), \
             mock.patch.object(runtime, "tmux_sessions", return_value=["claude-9"]), \
             mock.patch.object(runtime, "print") as printed:
            runtime.announce_existing_sessions("box")
        self.assertIn("claude-9", printed.call_args[0][0])

    def test_first_launch_in_a_workspace_says_nothing(self):
        with mock.patch.object(runtime, "inspect_workspace_container", return_value=None), \
             mock.patch.object(runtime, "print") as printed:
            runtime.announce_existing_sessions("box")
        printed.assert_not_called()

    def test_a_notice_never_blocks_a_launch(self):
        with mock.patch.object(runtime, "inspect_workspace_container", side_effect=AgentBoxError("podman broke")):
            runtime.announce_existing_sessions("box")


class SessionChoiceTests(unittest.TestCase):
    def test_single_session_needs_no_name(self):
        self.assertEqual(runtime.choose_session(["claude-1"], None), "claude-1")

    def test_named_session_is_honoured(self):
        self.assertEqual(
            runtime.choose_session(["claude-1", "codex-2"], "codex-2"), "codex-2")

    def test_unknown_name_is_refused(self):
        with self.assertRaises(AgentBoxError):
            runtime.choose_session(["claude-1"], "codex-2")

    def test_ambiguous_box_lists_what_it_holds(self):
        with self.assertRaises(AgentBoxError) as caught:
            runtime.choose_session(["claude-1", "codex-2"], None)
        message = str(caught.exception)
        self.assertIn("claude-1", message)
        self.assertIn("codex-2", message)

    def test_empty_box_says_there_is_nothing_to_attach_to(self):
        with self.assertRaises(AgentBoxError):
            runtime.choose_session([], None)


class AttachAndStopTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name) / "project"
        root.mkdir()
        self.workspace = Workspace(root, root)
        self.name = runtime.workspace_container_name(self.workspace)
        for patch in (
            mock.patch.object(runtime.host_podman, "require"),
            mock.patch.object(runtime, "resolve_workspace", return_value=self.workspace),
            mock.patch.object(runtime, "workspace_transition_lock", return_value=nullcontext()),
            mock.patch.object(runtime, "STATE_ROOT", Path(self.tmp.name) / "state"),
            # stop also stops the workspace's k3s sidecar; keep real Podman out of reach.
            mock.patch.multiple(runtime.k3s, stop=mock.Mock(return_value=False), remove=mock.Mock()),
            # ... and deletes disposable nested Podman data; none exists here.
            mock.patch.object(runtime, "_nested_podman_volume_owner", return_value=None),
            mock.patch.object(runtime, "effective_config", return_value=runtime.Config()),
            mock.patch.multiple(
                runtime.sys,
                stdin=mock.Mock(isatty=mock.Mock(return_value=True)),
                stdout=mock.Mock(isatty=mock.Mock(return_value=True)),
            ),
        ):
            patch.start()
            self.addCleanup(patch.stop)

    def _box_with_links(self, container_id=None):
        directory = str(runtime.links.directory(runtime.workspace_identity(self.workspace)))
        return {"Id": container_id or self.name, "State": {"Status": "running"},
                "Mounts": [{"Type": "bind", "Source": directory, "Destination": directory, "RW": False}]}

    def test_ordinary_attach_reports_the_recorded_agent_exit(self):
        """A clean tmux client exit cannot hide a failed detached provider."""
        state = runtime.workspace_runtime_state(self.workspace)
        for agent in runtime.TMUX_AGENTS:
            session = runtime.tmux_session(agent, state)
            def takeover():
                session.status_path.write_text("42\n")
                self.assertEqual(session.finish(self.name, 0), 42)
                return 0
            with (self.subTest(agent=agent), mock.patch.object(runtime, "inside_box", return_value=False),
                  mock.patch.object(runtime, "inspect_workspace_container", return_value={"Id": self.name, "State": {"Status": "running"}}),
                  mock.patch.object(runtime, "tmux_sessions", return_value=[session.name]),
                  mock.patch.object(runtime, "cleanup_workspace_container_if_idle"),
                  mock.patch.object(runtime.links, "reattach"),
                  mock.patch.object(runtime.clipboard, "launcher") as launcher):
                launcher.return_value.__enter__.return_value.return_value.wait.side_effect = takeover
                self.assertEqual(runtime.attach_main([]), 42)
                self.assertFalse(session.status_path.exists())

    def test_host_takeover_keeps_the_result_for_the_attached_client(self):
        """The evicted launch wrapper may finalize while the new client is still waiting."""
        root = runtime.STATE_ROOT / "host" / runtime.workspace_identity(self.workspace)
        root.mkdir(parents=True)
        private = paths.private_host_launch_root() / root.name
        private.mkdir(parents=True, exist_ok=True)
        session = runtime.ordinary_session("mcode-abcdef012345", private)

        def takeover(*args, **kwargs):
            self.assertTrue(session.status_path.exists())
            self.assertFalse(list(root.glob("*.status")))
            session.status_path.write_text("42")
            self.assertEqual(session.finish(None, 0, host_root=root), 42)
            return 0

        with (mock.patch.object(runtime, "HOST_SESSIONS_ROOT", root.parent),
              mock.patch.object(runtime.shutil, "which", return_value="/bin/tmux"),
              mock.patch.object(runtime, "tmux_sessions", return_value=[session.name]),
              mock.patch.object(runtime.subprocess, "call", side_effect=takeover),
              mock.patch.object(runtime, "tmux_session_exists", return_value=False)):
            self.assertEqual(runtime.host_session_main([]), 42)
        self.assertFalse(session.status_path.exists())

    def test_host_stop_refuses_to_retire_another_profiles_status(self):
        """A redirected host directory cannot identify the owner of a pane's status."""
        workspace_id = runtime.workspace_identity(self.workspace)
        with mock.patch.object(paths, "STATE_ROOT", runtime.STATE_ROOT):
            directory = paths.private_host_launch_root(workspace_id)
            foreign = paths.launch_state(runtime.STATE_ROOT / "other") / "host-launch-env" / workspace_id
            foreign.mkdir(parents=True)
            status = foreign / "mcode-aabbccddeeff.status"
            status.touch()
            directory.parent.mkdir(parents=True, exist_ok=True)
            directory.symlink_to(foreign, target_is_directory=True)
            with (mock.patch.object(runtime.herdr, "request_host_recorder_stops") as stop,
                  self.assertRaises(AgentBoxError)):
                runtime.host_session_main([], stop=True)
            self.assertTrue(status.exists())
            stop.assert_not_called()

    def test_host_stop_retires_only_the_stopped_panes_private_status(self):
        """A stopped pane cannot consume its status and a sibling may still need its own."""
        root = runtime.STATE_ROOT / "host" / runtime.workspace_identity(self.workspace)
        private = paths.private_host_launch_root() / root.name
        private.mkdir(parents=True, exist_ok=True)
        status = private / "mcode-aabbccddeeff.status"
        sibling = private / "codex-001122334455.status"
        for path in (status, sibling):
            path.touch()
        with mock.patch.object(runtime, "tmux_sessions", return_value=[]):
            runtime.stop_host_sessions(root, previously_stopped=[status.stem])
        self.assertFalse(status.exists())
        self.assertTrue(sibling.exists())

    def test_attach_evicts_the_ghost_client_of_a_dead_terminal(self):
        """Refresh host link policy before a resumed CLI can request a browser over SSH."""
        events = []
        # The host bridge is under test; a suite run inside a box must not turn it off.
        with mock.patch.object(runtime, "inside_box", return_value=False), \
             mock.patch.object(runtime, "inspect_workspace_container", return_value=self._box_with_links()), \
             mock.patch.object(runtime, "tmux_sessions", return_value=["claude-9"]), \
             mock.patch.object(runtime, "cleanup_workspace_container_if_idle"), \
             mock.patch.object(runtime.links, "reattach", side_effect=lambda *a: events.append("refresh") or True) as refresh, \
             mock.patch.object(herdr, "terminal", return_value=True), \
             mock.patch.object(herdr, "clear_status", side_effect=lambda: events.append("clear")), \
             mock.patch.object(runtime.clipboard, "launcher") as launcher:
            popen = launcher.return_value.__enter__.return_value
            popen.return_value = mock.Mock(wait=mock.Mock(return_value=0))
            popen.side_effect = lambda *a, **k: (events.append("attach"), popen.return_value)[1]
            self.assertEqual(runtime.attach_main([]), 0)
        launcher.assert_called_once_with(self.name)
        self.assertEqual(events, ["refresh", "attach", "clear"])
        refresh.assert_called_once_with(runtime.workspace_runtime_state(self.workspace).root.name, self.name)
        argv = popen.call_args[0][0]
        self.assertEqual(argv[:2], ["podman", "exec"])
        self.assertIn("--tty", argv)
        self.assertIn("attach-session", argv)
        # Without -d the client left behind by the closed terminal keeps the
        # session to itself: its pty is still open, so it never sees EOF.
        self.assertIn("-d", argv[argv.index("attach-session"):])
        self.assertEqual(argv[-1], "claude-9")

    def test_attach_survives_a_link_broker_that_cannot_restart(self):
        """A live session must stay reachable when only the browser convenience is broken."""
        with mock.patch.object(runtime, "inside_box", return_value=False), \
             mock.patch.object(runtime, "inspect_workspace_container", return_value=self._box_with_links()), \
             mock.patch.object(runtime, "tmux_sessions", return_value=["claude-9"]), \
             mock.patch.object(runtime, "cleanup_workspace_container_if_idle"), \
             mock.patch.object(runtime.links, "reattach", side_effect=ValueError("broker state")), \
             mock.patch.object(herdr, "terminal", return_value=False), \
             mock.patch.object(runtime, "warn") as warn, \
             mock.patch.object(runtime.clipboard, "launcher") as launcher:
            launcher.return_value.__enter__.return_value.return_value = mock.Mock(wait=mock.Mock(return_value=0))
            self.assertEqual(runtime.attach_main([]), 0)
        self.assertIn("link forwarding is unavailable", warn.call_args.args[0])

    def test_attach_refuses_when_no_box_is_running(self):
        with mock.patch.object(runtime, "inspect_workspace_container", return_value=None):
            with self.assertRaises(AgentBoxError):
                runtime.attach_main([])

    def test_attach_checks_the_box_mounts_before_listing_sessions(self):
        """A plain terminal must refuse a live box whose binds reach host-only recovery state."""
        state = runtime.STATE_ROOT / "private-host-state"
        state.mkdir(parents=True)
        container = {"Id": self.name, "State": {"Status": "running"},
                     "Mounts": [{"Type": "bind", "Source": str(state), "Destination": "/project"}]}
        with (mock.patch.object(runtime, "inspect_workspace_container", return_value=container),
              mock.patch.object(paths, "HOST_PRIVATE_STATE_ROOT", state),
              mock.patch.object(runtime, "tmux_sessions") as discover,
              self.assertRaisesRegex(AgentBoxError, "private host state")):
            runtime.attach_main([])
        discover.assert_not_called()

    def test_clean_manual_attach_exit_revokes_recovery_even_when_receipt_is_inaccessible(self):
        """The admitted workspace and mode are enough to finalize a successful quit."""
        self.enterContext(mock.patch.object(paths, "STATE_ROOT", runtime.STATE_ROOT))
        host_root = runtime.STATE_ROOT / "host-sessions"
        self.enterContext(mock.patch.object(runtime, "HOST_SESSIONS_ROOT", host_root))
        self.enterContext(mock.patch.object(runtime, "inside_box", return_value=False))
        self.enterContext(mock.patch.object(herdr, "terminal", return_value=False))
        private = herdr.private_root()
        private.mkdir(parents=True)
        workspace_id = runtime.workspace_identity(self.workspace)
        key = "9" * 32
        name = "codex-" + key
        active = {"Id": self.name, "State": {"Status": "running"}}
        unlink = Path.unlink

        def inaccessible(path, *args, **kwargs):
            if path.parent == private:
                raise PermissionError("could not access receipt")
            return unlink(path, *args, **kwargs)

        with (mock.patch.object(runtime, "inspect_workspace_container", return_value=active),
              mock.patch.object(runtime, "tmux_sessions", return_value=[name]),
              mock.patch.object(runtime, "cleanup_workspace_container_if_idle") as cleanup,
              mock.patch.object(runtime, "release_k3s"), mock.patch.object(runtime, "release_nested_podman"),
              mock.patch.object(runtime.links, "reattach"),
              mock.patch.object(runtime.shutil, "which", return_value="/bin/tmux"),
              mock.patch.object(runtime.subprocess, "Popen", return_value=mock.Mock(wait=mock.Mock(return_value=0))),
              mock.patch.object(runtime.clipboard, "launcher", side_effect=lambda _name: nullcontext(runtime.subprocess.Popen)),
              mock.patch.object(herdr, "read_receipt", side_effect=PermissionError("could not read receipt")),
              mock.patch.object(Path, "unlink", inaccessible), contextlib.redirect_stderr(io.StringIO())):
            for host in (True, False):
                with self.subTest(host=host):
                    scope = herdr.workspace_recovery_scope(workspace_id, host, name)
                    scope.parent.mkdir(parents=True)
                    scope.touch()
                    (private / key).touch()
                    status = (host_root / workspace_id if host else
                              runtime.workspace_runtime_state(self.workspace).root / "sessions") / f"{name}.status"
                    status.parent.mkdir(parents=True, exist_ok=True)
                    status.write_text("0")
                    command = runtime.host_session_main if host else runtime.attach_main
                    self.assertEqual(command([name]), 0)
                    self.assertFalse(scope.exists())
                    self.assertFalse(status.exists())
                    self.assertTrue((private / key).is_file())
        cleanup.assert_called_once_with(self.name, runtime.workspace_runtime_state(self.workspace))

    def test_desktop_attach_pins_tmux_and_clipboard_to_the_container_id(self):
        """Both client channels use the exact box while the link broker keeps its creation name."""
        original = "a" * 64
        container = self._box_with_links(original)
        session = "codex-" + "b" * 32
        for manual in (True, False):
            process = mock.Mock(wait=mock.Mock(return_value=0))
            start = mock.Mock(return_value=process)
            with (self.subTest(manual=manual),
                  mock.patch.object(runtime, "inspect_workspace_container", return_value=container),
                  mock.patch.object(runtime, "tmux_sessions", return_value=[session]) as discover,
                  mock.patch.object(runtime, "tmux_session_exists", return_value=True),
                  mock.patch.object(runtime.links, "reattach") as broker,
                  mock.patch.object(runtime, "cleanup_workspace_container_if_idle"),
                  mock.patch.object(runtime.herdr, "terminal", return_value=False),
                  mock.patch.object(runtime.clipboard, "launcher", return_value=nullcontext(start)) as proxy):
                self.assertEqual(runtime.attach_main([session], observe_desktop=manual,
                                                     container_id=None if manual else original), 0)
            discover.assert_called_once_with(original, desktop=True)
            broker.assert_called_once_with(runtime.workspace_identity(self.workspace), self.name)
            proxy.assert_called_once_with(original)
            argv = start.call_args.args[0]
            self.assertIn(original, argv)
            self.assertNotIn(self.name, argv)

    def test_attach_automatically_bridges_agent_sessions_only_from_the_host(self):
        """Reattach needs no saved setting and cannot grant a nested box desktop access."""
        for session, nested, expected in (("codex-9", False, True), ("claude-9", False, True),
                ("mcode-9", False, True), ("mcode-9", True, False),
                ("shell-9", False, False), ("codex-9", True, False), ("claude-9", True, False)):
            process = mock.Mock(wait=mock.Mock(return_value=0))
            @contextlib.contextmanager
            def launcher(container):
                self.assertEqual(container, self.name if expected else "")
                yield mock.Mock(return_value=process)
            with self.subTest(session=session, nested=nested), \
                 mock.patch.object(runtime, "inside_box", return_value=nested), \
                 mock.patch.object(runtime, "load_config", return_value=runtime.Config()), \
                 mock.patch.object(runtime, "inspect_workspace_container", return_value={"Id": self.name, "State": {"Status": "running"}}), \
                 mock.patch.object(runtime, "tmux_sessions", return_value=[session]), \
                 mock.patch.object(runtime, "cleanup_workspace_container_if_idle"), \
                 mock.patch.object(runtime.links, "reattach"), \
                 mock.patch.object(runtime.clipboard, "launcher", side_effect=launcher):
                self.assertEqual(runtime.attach_main([]), 0)

    def test_attach_needs_a_terminal(self):
        with mock.patch.object(runtime.sys, "stdout", mock.Mock(isatty=mock.Mock(return_value=False))):
            with self.assertRaises(AgentBoxError):
                runtime.attach_main([])

    def test_stop_removes_the_box_and_its_session_records(self):
        sessions = runtime.workspace_runtime_state(self.workspace).root / "sessions"
        sessions.mkdir(parents=True)
        (sessions / "claude-9.status").write_text("0")
        with mock.patch.object(runtime, "inspect_workspace_container", return_value={"State": {"Status": "running"}}), \
             mock.patch.object(runtime, "tmux_sessions", return_value=["claude-9"]), \
             mock.patch.object(runtime.herdr, "private_root", side_effect=PermissionError("optional Desktop state")), \
             mock.patch.object(runtime, "remove_workspace_container_then_confirm_absent") as remove:
            self.assertEqual(runtime.stop_main([]), 0)
        remove.assert_called_once_with(self.name, browser_errors=[])
        self.assertFalse(sessions.exists())

    def test_stop_cannot_retire_launch_files_through_a_redirected_directory(self):
        """A valid handoff filename grants no authority over another profile's files."""
        state = runtime.workspace_runtime_state(self.workspace)
        directory = state.launch_env
        foreign = paths.workspace_launch_root(Path(self.tmp.name) / "other", state.root.name)
        foreign.mkdir(parents=True)
        handoff = foreign / "mcode-123456789abc.123.1.env.json"
        handoff.touch()
        directory.parent.mkdir(parents=True, exist_ok=True)
        directory.symlink_to(foreign, target_is_directory=True)
        with (mock.patch.object(runtime, "inspect_workspace_container", return_value=None),
              mock.patch.object(runtime.herdr, "retire_records") as retire,
              self.assertRaises(AgentBoxError)):
            runtime.stop_main([])
        self.assertTrue(handoff.exists())
        retire.assert_not_called()

    def test_stop_without_a_box_is_not_an_error(self):
        with mock.patch.object(runtime, "inspect_workspace_container", return_value=None), \
             mock.patch.object(runtime, "remove_workspace_container_then_confirm_absent") as remove:
            self.assertEqual(runtime.stop_main([]), 0)
        remove.assert_not_called()

    def test_attach_and_stop_refuse_a_box_owned_by_another_state_profile(self):
        """Using the wrong keeper lock would lose the recovery owner or restart a stopped box."""
        origin = Path(self.tmp.name) / "another state"
        with mock.patch.object(runtime, "STATE_ROOT", origin):
            lock = runtime.workspace_lock_path(self.workspace)
        current = {"Id": self.name, "State": {"Status": "running"},
                   "Config": {"CreateCommand": ["bash", str(runtime.KEEPER_PATH), str(lock)]}}
        with (mock.patch.object(runtime, "inspect_workspace_container", return_value=current),
              mock.patch.object(runtime, "tmux_sessions") as discover,
              mock.patch.object(runtime, "remove_workspace_container_then_confirm_absent") as remove,
              mock.patch.object(herdr, "retire_records") as retire):
            for operation in (runtime.attach_main, runtime.stop_main):
                with self.subTest(operation=operation), self.assertRaisesRegex(AgentBoxError, "another state profile") as error:
                    operation([])
                self.assertIn(f"AGENT_BOX_STATE_DIR='{origin}'", str(error.exception))
        discover.assert_not_called()
        remove.assert_not_called()
        retire.assert_not_called()

    def test_stop_checks_other_profiles_for_a_parked_box(self):
        """An absent box can still return from a kept terminal until its original profile revokes it."""
        self.enterContext(mock.patch.object(paths, "HOST_PRIVATE_STATE_ROOT", Path(self.tmp.name) / "private"))
        record = {"agent": "codex", "host": False, "workspace": runtime.workspace_identity(self.workspace)}
        origin = Path(self.tmp.name) / "old-state"
        with mock.patch.object(paths, "STATE_ROOT", origin):
            scope = herdr.recovery_scope(record, "a" * 32)
            scope.parent.mkdir(parents=True)
            scope.touch()
        with (mock.patch.object(runtime, "inspect_workspace_container", return_value=None),
              self.assertRaisesRegex(AgentBoxError, "original AGENT_BOX_STATE_DIR")):
            runtime.stop_main([])
        self.assertTrue(scope.is_file())
        local = herdr.recovery_scope(record, "b" * 32)
        local.parent.mkdir(parents=True)
        for current in (None, {"Id": self.name, "State": {"Status": "running"}}):
            local.touch()
            with (self.subTest(running=bool(current)),
                  mock.patch.object(runtime, "inspect_workspace_container", return_value=current),
                  mock.patch.object(runtime, "tmux_sessions", return_value=[]),
                  mock.patch.object(runtime, "remove_workspace_container_then_confirm_absent") as remove,
                  mock.patch.object(runtime.k3s, "remove") as cluster,
                  mock.patch.object(runtime, "remove_nested_podman_volume") as volume,
                  self.assertRaisesRegex(AgentBoxError, "Stopped the selected profile.*original AGENT_BOX_STATE_DIR")):
                runtime.stop_main(["--cluster-data", "--podman-data"])
            self.assertEqual(remove.call_count, int(bool(current)))
            cluster.assert_not_called()
            volume.assert_not_called()
            self.assertFalse(local.exists())
            self.assertTrue(scope.is_file())

        with (mock.patch.object(runtime, "inspect_workspace_container", return_value=None),
              mock.patch.object(paths, "STATE_ROOT", origin), mock.patch.object(runtime, "STATE_ROOT", origin)):
            self.assertEqual(runtime.stop_main([]), 0)
        self.assertFalse(scope.exists())

    def test_interrupted_box_stop_already_revoked_herdr_recovery(self):
        """A failed absence confirmation must not let the explicitly stopped conversation restart."""
        import json
        root = Path(self.tmp.name) / "herdr"
        root.mkdir()
        boxed, host = root / ("a" * 32), root / ("b" * 32)
        record = {"agent": "claude", "workspace": runtime.workspace_identity(self.workspace)}
        boxed.write_text(json.dumps(record | {"host": False}))
        host.write_text(json.dumps(record | {"host": True}))
        for mode, path in ((False, boxed), (True, host)):
            scope = runtime.herdr.recovery_scope(record | {"host": mode}, path.name)
            scope.parent.mkdir(parents=True)
            scope.touch()
        with (mock.patch.object(runtime.herdr, "private_root", return_value=root),
              mock.patch.object(runtime, "inspect_workspace_container", return_value={"State": {"Status": "running"}}),
              mock.patch.object(runtime, "tmux_sessions", return_value=[]),
              mock.patch.object(runtime, "remove_workspace_container_then_confirm_absent",
                                side_effect=AgentBoxError("absence could not be confirmed")),
              self.assertRaisesRegex(AgentBoxError, "absence could not be confirmed")):
            runtime.stop_main([])
        self.assertFalse(boxed.exists())
        self.assertTrue(host.exists())


class TmuxConfigTests(unittest.TestCase):
    def test_shipped_configuration_keeps_a_detached_session_alive(self):
        config = (Path(__file__).parents[1] / "agent_box" / "tmux.conf").read_text()
        self.assertIn("destroy-unattached off", config)
        # The agent draws a full-screen TUI; tmux must not take a row for
        # itself or sit on the escape sequences the agent reads.
        self.assertIn("status off", config)
        self.assertIn("escape-time 0", config)
        self.assertIn("set -g history-limit 1000000", config.splitlines())
        self.assertIn("set -g mouse on", config.splitlines())
        self.assertIn("set -s extended-keys on", config.splitlines())

    def test_launch_modes_select_their_bundled_configuration(self):
        """Host and box launches select the packaged settings for their private servers."""
        package = Path(__file__).resolve().parents[1] / "agent_box"
        host = sessions.tmux_argv("new-session", host_root=package)
        box = sessions.tmux_argv("new-session")
        self.assertEqual(host[:3], ["tmux", "-f", str(package / "tmux.conf")])
        self.assertEqual(box[:3], ["tmux", "-f", str(paths.CONTAINER_LAUNCHER_ROOT / "agent_box/tmux.conf")])


@unittest.skipUnless(shutil.which("tmux"), "tmux not installed")
class TmuxScrollbackTests(unittest.TestCase):
    @contextlib.contextmanager
    def _server(self, *, host=False):
        with tempfile.TemporaryDirectory(prefix="ab-tmux-") as directory:
            root = Path(directory)
            program, config_flag, config, *_ = sessions.tmux_argv(host_root=root if host else None)
            if not host:
                # Resolve the mounted bundle path against the checkout for the local server.
                config = Path(__file__).resolve().parents[1] / Path(config).relative_to(paths.CONTAINER_LAUNCHER_ROOT)
            isolated = [program, "-S", str(root / "sock")]
            try:
                yield [*isolated, config_flag, str(config)]
            finally:
                self._tmux(isolated, "kill-server", check=False)

    def _tmux(self, tmux, *args, check=True):
        result = subprocess.run([*tmux, *args], capture_output=True, text=True,
                                env=sessions.host_tmux_env(), timeout=15)
        if check:
            self.assertEqual(result.returncode, 0, result.stderr)
        return result.stdout

    def _wait_for(self, tmux, expected, *args):
        deadline = time.monotonic() + 15
        while True:
            output = self._tmux(tmux, *args)
            if expected in output.splitlines():
                return
            if time.monotonic() >= deadline:
                self.fail(f"Expected {expected!r} from {args}, got {output!r}")
            time.sleep(0.01)

    def test_ctrl_enter_reaches_a_pane_that_requests_extended_keys(self):
        """Claude Code sends queued messages on Ctrl+Enter; tmux's default turns it into Enter.

        Panes that do not ask for extended keys must still accept plain Enter.
        """
        version = self._tmux(["tmux"], "-V")
        match = re.match(r"tmux (\d+)\.(\d+)", version)
        self.assertIsNotNone(match, version)
        legacy = tuple(map(int, match.groups())) < (3, 5)
        ctrl_enter = b"\x1b[27;5;13~"
        # Before 3.5, tmux emits CSI-u and discards modified Enter in legacy panes.
        cases = ((True, ctrl_enter, b"\x1b[13;5u" if legacy else ctrl_enter),
                 (False, b"\r" if legacy else ctrl_enter, b"\r"))
        for request, key, expected in cases:
            with self.subTest(request=request), self._server(host=True) as tmux, \
                    tempfile.TemporaryDirectory(prefix="ab-keys-") as directory:
                received = Path(directory) / "received"
                prefix = "printf '\\033[>4;1m'; " if request else ""
                self._tmux(tmux, "new-session", "-d", "-s", "scrollback", "-x", "80", "-y", "24", "--",
                           "/bin/sh", "-c", f"{prefix}stty raw -echo; printf 'READY\\r\\n'; "
                           f"dd bs=1 count={len(expected)} 2>/dev/null | od -An -tx1 > {received}; read -r hold")
                self._wait_for(tmux, "READY", "capture-pane", "-p", "-t", "scrollback")
                with self._attached(tmux) as master:
                    os.write(master, key)
                    deadline = time.monotonic() + 15
                    while not (received.exists() and received.read_text().strip()):
                        self.assertLess(time.monotonic(), deadline, "pane received no key")
                        time.sleep(0.01)
                self.assertEqual(bytes.fromhex(received.read_text()), expected)

    def test_osc52_writes_reach_the_terminal_without_forwarding_reads(self):
        """Mouse-driven copies need plain OSC 52 writes without desktop read access."""
        write = b"\x1b]52;c;YWdlbnQtYm94\a"
        query = b"\x1b]52;c;?\a"
        command = [
            "/bin/sh", "-c",
            "read -r start\nprintf '%s%sCLIPBOARD_DONE\\n' \"$1\" \"$2\"\nread -r hold",
            "clipboard-probe", write.decode("ascii"), query.decode("ascii"),
        ]
        with self._server() as tmux:
            self._tmux(tmux, "new-session", "-d", "-s", "scrollback", "-x", "80", "-y", "24", "--", *command)
            with self._attached(tmux, term="xterm-256color", drain=False) as master:
                self._tmux(tmux, "send-keys", "-t", "scrollback", "Enter")
                output = bytearray()
                deadline = time.monotonic() + 30
                # The visible marker follows both sequences in the pane's output.
                while b"CLIPBOARD_DONE" not in output:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0 or not select.select([master], [], [], remaining)[0]:
                        self.fail(f"Timed out waiting for pane output: {output!r}")
                    chunk = os.read(master, 4096)
                    self.assertTrue(chunk, "tmux client closed before the pane finished writing")
                    output.extend(chunk)

        self.assertIn(write, output)
        self.assertNotRegex(output, rb"\x1b\]52;[^;]*;\?(?:\a|\x1b\\)")

    @staticmethod
    def _pane_command(count, app=""):
        return ["/bin/sh", "-c", f"seq 1 {count}\n{app}\nprintf 'READY\\n'\nread -r hold"]

    def _start(self, tmux, count, *, app=""):
        self._tmux(tmux, "new-session", "-d", "-s", "scrollback", "-n", "original",
                   "-x", "80", "-y", "24", "--", *self._pane_command(count, app))

    def _retained_range(self, tmux, target="scrollback"):
        # Wait for tmux to process the output before capturing history.
        capture = ("capture-pane", "-p", "-t", target)
        self._wait_for(tmux, "READY", *capture)
        lines = self._tmux(tmux, *capture, "-S", "-").splitlines()
        return int(lines[0]), int(lines[lines.index("READY") - 1])

    @contextlib.contextmanager
    def _attached(self, tmux, *, term="xterm", drain=True):
        with contextlib.ExitStack() as cleanup:
            master, slave = pty.openpty()
            cleanup.callback(os.close, master)
            try:
                termios.tcsetwinsize(slave, (24, 80))
                client = subprocess.Popen([*tmux, "attach-session", "-d", "-t", "scrollback"],
                                          stdin=slave, stdout=slave, stderr=slave,
                                          env={**sessions.host_tmux_env(), "TERM": term})
            finally:
                os.close(slave)

            def drain_output():
                with contextlib.suppress(OSError):
                    while os.read(master, 4096):
                        pass

            with client:
                try:
                    # A full PTY can stall tmux during attach or detach.
                    if drain:
                        reader = threading.Thread(target=drain_output, daemon=True)
                        reader.start()
                        cleanup.callback(reader.join)
                    self._wait_for(tmux, "1", "display-message", "-p", "-t", "scrollback", "#{session_attached}")
                    yield master
                    self._tmux(tmux, "detach-client", "-s", "scrollback")
                    self.assertEqual(client.wait(timeout=5), 0)
                finally:
                    if client.poll() is None:
                        client.kill()

    def test_long_history_survives_reattachment(self):
        """A terminal disconnect leaves long pane history accessible to the next client."""
        for host in (True, False):
            with self.subTest(host=host), self._server(host=host) as tmux:
                self._start(tmux, 25000)
                with self._attached(tmux):
                    self.assertEqual(self._retained_range(tmux), (1, 25000))
                with self._attached(tmux):
                    self.assertEqual(self._retained_range(tmux), (1, 25000))

    def test_history_limit_retains_output_until_it_overflows(self):
        """The oldest lines are evicted on overflow while the newest output stays accessible."""
        for count in (1000000, 1000050):
            with self.subTest(count=count), self._server() as tmux:
                self._start(tmux, count)
                first, last = self._retained_range(tmux)
                self.assertEqual(last, count)
                if count == 1000000:
                    self.assertEqual(first, 1)
                else:
                    self.assertGreater(first, 1)

    def test_running_server_keeps_its_original_limit_for_new_panes(self):
        """Passing a new config to a live server leaves its startup limit in effect."""
        with self._server() as tmux:
            old_config = Path(tmux[2]).with_name("old.conf")
            old_config.write_text("set -g history-limit 20000\n")
            self._start([*tmux[:-1], str(old_config)], 25000)
            self._tmux(tmux, "new-window", "-t", "scrollback:", "-n", "new", "--", *self._pane_command(25000))
            for window in ("original", "new"):
                with self.subTest(window=window):
                    first, last = self._retained_range(tmux, f"scrollback:{window}")
                    self.assertGreater(first, 1)
                    self.assertEqual(last, 25000)

    def test_mouse_aware_alternate_screen_preserves_normal_history(self):
        """A full-screen app can take mouse input and return to the same normal history."""
        app = (
            "printf '\\033[?1049h\\033[?1000hFULLSCREEN\\n'\n"
            "read -r resume\n"
            "printf '\\033[?1000l\\033[?1049l'\n"
        )
        with self._server() as tmux:
            self._start(tmux, 25000, app=app)
            self._wait_for(tmux, "FULLSCREEN", "capture-pane", "-p", "-t", "scrollback")
            flags = ("display-message", "-p", "-t", "scrollback", "#{alternate_on} #{mouse_standard_flag}")
            self.assertEqual(self._tmux(tmux, *flags).strip(), "1 1")
            self.assertEqual(self._tmux(tmux, "show-options", "-gv", "mouse").strip(), "on")
            self._tmux(tmux, "send-keys", "-t", "scrollback", "Enter")
            self.assertEqual(self._retained_range(tmux), (1, 25000))
            self.assertEqual(self._tmux(tmux, *flags).strip(), "0 0")


class WorkspaceTransitionTests(unittest.TestCase):
    def test_other_profile_waits_for_the_same_workspace_but_not_unrelated_workspaces(self):
        """Shared Podman resources need one host transition window even with different state roots."""
        from concurrent.futures import ThreadPoolExecutor
        from threading import Event
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            first = root / "first" / "workspace"
            second = root / "second" / "workspace"
            requested, entered = Event(), Event()

            def launch():
                requested.set()
                with runtime.workspace_transition_at(second):
                    entered.set()

            with mock.patch.object(paths, "HOST_PRIVATE_STATE_ROOT", root / "private"), ThreadPoolExecutor(1) as pool:
                with runtime.workspace_transition_at(first):
                    pending = pool.submit(launch)
                    self.assertTrue(requested.wait(30))
                    self.assertFalse(entered.wait(0.1))
                    with runtime.workspace_transition_at(root / "second" / "unrelated"):
                        self.assertFalse(entered.is_set())
                pending.result(timeout=30)
                self.assertTrue(entered.is_set())


if __name__ == "__main__":
    unittest.main()
