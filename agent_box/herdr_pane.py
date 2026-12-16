"""Carry native program-status reports through a detachable agent-box tmux pane."""
from __future__ import annotations

from contextlib import ExitStack
import fcntl
import os
from pathlib import Path
import re
import shutil
import signal
import subprocess
import sys

from .clipboard import TerminalProxy
from .errors import AgentBoxError
from .sessions import DESKTOP_PROGRAMS, shell_status


OPEN = b"\x1b]7501;"
END = b"\x1b\\"
CAPABILITIES = OPEN + b"?:states=idle,working,done,blocked,error:kinds=permission,question,auth" + END
STATES = {b"idle", b"working", b"done", b"blocked", b"error", b"clear"}
KINDS = {b"permission", b"question", b"auth"}


def status(body, agent):
    """Keep structural provider facts. Never re-emit arbitrary PTY payload as passthrough."""
    fields = dict(part.split(b"=", 1) for part in body.split(b":") if b"=" in part)
    state = fields.get(b"state")
    if state not in STATES:
        return None
    parts = [b"state=" + state, b"app=" + DESKTOP_PROGRAMS[agent]]
    if fields.get(b"kind") in KINDS:
        parts.append(b"kind=" + fields[b"kind"])
    if fields.get(b"id"):
        if not re.fullmatch(rb"[A-Za-z0-9_./-]{1,160}", fields[b"id"]):
            return None
        parts.append(b"id=" + fields[b"id"])
    return b":".join(parts)


def passthrough_frame(report):
    frame = OPEN + report + END
    return b"\x1bPtmux;" + frame.replace(b"\x1b", b"\x1b\x1b") + END


class Reports:
    def __init__(self, agent, watcher=None):
        self.agent = agent
        self.watcher = watcher
        self.replay_requested = False
        self.children = {}
        self.pending = b""
        self.root = None
        self.skipping = False

    def request_replay(self, *_):
        self.replay_requested = True

    def replay(self):
        if not self.replay_requested:
            return b""
        self.replay_requested = False
        # A previous attachment may have replayed into a non-Desktop terminal.
        # Each client starts with a clear before receiving the current reports.
        return b"".join(passthrough_frame(report) for report in
                        (b"state=clear", self.root, *self.children.values()) if report)

    def feed(self, chunk, incoming):
        data = self.pending + chunk
        self.pending = b""
        out = bytearray()
        while data:
            if self.skipping:
                end = re.search(rb"\x07|\x1b\\|\x18|\x1a", data)
                if not end:
                    self.pending = b"\x1b" if data.endswith(b"\x1b") else b""
                    break
                self.skipping = False
                data = data[end.end():]
                continue
            start = data.find(OPEN)
            if start < 0:
                # A PTY read can end partway through the OSC introducer.
                cut = next((n for n in range(len(OPEN) - 1, 0, -1) if data.endswith(OPEN[:n])), 0)
                if cut:
                    self.pending = data[-cut:]
                    data = data[:-cut]
                out.extend(data)
                break
            out.extend(data[:start])
            data = data[start:]
            end = re.search(rb"\x07|\x1b\\|\x18|\x1a", data)
            if end is None:
                if len(data) <= 8192:
                    self.pending = data
                else:
                    self.skipping = True
                    self.pending = b"\x1b" if data.endswith(b"\x1b") else b""
                break
            body = data[len(OPEN):end.start()]
            terminator = end.group()
            data = data[end.end():]
            if len(body) > 8192 or terminator not in (b"\x07", END):
                continue
            if body == b"?":
                # Answer in the provider's own PTY before the DA fence can return via tmux.
                incoming.extend(CAPABILITIES)
                continue
            report = status(body, self.agent)
            if report:
                if self.watcher is not None:
                    self.watcher.feed(OPEN + report + END, incoming)
                child = report.partition(b":id=")[2]
                if not child:
                    if report.startswith(b"state=clear:"):
                        self.root = None
                        self.children.clear()
                    else:
                        self.root = report
                elif report.startswith(b"state=clear:"):
                    self.children = {k: v for k, v in self.children.items() if k != child and not k.startswith(child + b"/")}
                else:
                    if child not in self.children and len(self.children) >= 255:
                        del self.children[min(self.children)]
                    self.children[child] = report
                out.extend(passthrough_frame(report))
        return bytes(out)


def wait_for_provider(command, stop):
    """The recorder can still stop its own child when the tmux socket is missing."""
    with subprocess.Popen(command) as child:
        while not os.path.lexists(stop):
            try:
                return child.wait(timeout=1)
            except subprocess.TimeoutExpired:
                continue
        child.terminate()
        try:
            return child.wait(timeout=5)
        except subprocess.TimeoutExpired:
            child.kill()
            return child.wait()


def record(path, command, *, scope=None):
    with ExitStack() as stack:
        if scope is not None:
            # A host status directory can disappear while the pane is live.
            # Use a POSIX lock independent of the attachment owner's flock.
            fd = os.open(scope, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
            stack.callback(os.close, fd)
            fcntl.lockf(fd, fcntl.LOCK_SH)
            if not os.path.samestat(os.fstat(fd), os.lstat(scope)):
                raise AgentBoxError("Herdr host recovery was replaced before pane startup")
        return _record(path, command)


def _record(path, command):
    fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "wb", buffering=0) as stream:
        fcntl.flock(stream, fcntl.LOCK_EX)
        stop = Path(path).with_suffix(".stop")
        status = 1
        try:
            rc = 0 if os.path.lexists(stop) else wait_for_provider(command, stop)
            status = shell_status(rc)
        finally:
            try:
                # An exception still has to cross the tmux client, which may exit zero.
                stream.write(str(status).encode("ascii"))
            finally:
                stop.unlink(missing_ok=True)
        return status


def exec_provider(command):
    # Preserve the PID across the Codex probe without a shell startup file
    # changing the environment or directory agent-box already admitted.
    from . import herdr, host_k3s, runtime
    if marker := os.environ.pop(herdr.HOST_ADMISSION_ENV, ""):
        herdr.prepare_host_provider(marker)
    os.environ.pop(herdr.BOX_HOOK_ENV, None)
    if run := os.environ.get(herdr.RUN_ENV):
        if runtime.inside_box():
            # The collector verifies the interpreter as well as hook ancestry.
            os.environ[herdr.BOX_HOOK_ENV] = "1"
        elif run.partition("/")[0] in herdr.IDENTITY_HOOK_AGENTS and shutil.which("agent-box") is None:
            del os.environ[herdr.RUN_ENV]
    os.environ[herdr.ROOT_PID_ENV] = str(os.getpid())
    host_k3s.register_provider(command)
    os.execvp(command[0], command)


def run(agent, command):
    status_only = command[:1] == ["--status-only"]
    if status_only:
        command = command[1:]
    if agent not in DESKTOP_PROGRAMS or not command:
        raise AgentBoxError("Herdr pane needs a provider command")
    pane = os.environ.get("TMUX_PANE", "")
    if not re.fullmatch(r"%\d+", pane):
        raise AgentBoxError("Herdr pane needs an agent-box tmux pane")
    from . import herdr, host_k3s, paths, runtime
    # Only the provider bootstrap may claim this reservation, never a tmux helper.
    reservation = os.environ.pop(host_k3s.CHILD_ENV, None)
    if status_only:
        env = dict(os.environ)
        launcher = paths.CONTAINER_LAUNCHER if runtime.inside_box() else paths.HOST_LAUNCHER
        tmux = env.pop(herdr.HELPERS_ENV, "tmux")
    elif runtime.inside_box():
        from .herdr_identity import pane_environment
        key, *command = command
        env = pane_environment(agent, key)
        tmux, launcher = "tmux", paths.CONTAINER_LAUNCHER
        env["TERM"] = os.environ.get("TERM", "xterm-256color")
    else:
        env = dict(os.environ)
        marker = os.environ.get(herdr.RUN_ENV, "")
        if not re.fullmatch(agent + "/[0-9a-f]{32}", marker):
            raise AgentBoxError("Herdr host pane needs its registered session")
        key = marker.split("/")[1]
        tmux, launcher = env.pop(herdr.HELPERS_ENV), paths.HOST_LAUNCHER
        # Detached admission lets stop serialize with creation. Delay provider
        # output until a client can see the first startup question. A lost
        # launcher must leave an exit record rather than a detached waiter.
        try:
            ready = subprocess.run([tmux, "wait-for", "agent-box-ready-" + key], timeout=15).returncode == 0
        except subprocess.TimeoutExpired:
            ready = False
        if not ready:
            raise AgentBoxError("Herdr host pane lost its tmux client before startup. Relaunch from the original workspace.")
        subprocess.run([tmux, "set-hook", "-u", "-t", "=" + agent + "-" + key + ":", "client-attached"])
    command = [sys.executable, "-I", "-S", str(launcher), "_herdr-provider", *command]
    if reservation is not None:
        env[host_k3s.CHILD_ENV] = reservation
    option = [tmux, "set-option", "-p", "-t", pane]
    passthrough = subprocess.run([*option, "allow-passthrough", "on"], capture_output=True)
    watcher = None
    if agent == "agy":
        from .notify import AgyStatusWatcher, BOT_KEYS, NOTIFY_OFF_ENV
        if not env.get(NOTIFY_OFF_ENV) and all(env.get(key) for key in BOT_KEYS):
            # The box pane receives its grant over the private admission stream.
            os.environ.pop(NOTIFY_OFF_ENV, None)
            os.environ.update({key: env[key] for key in BOT_KEYS})
            watcher = AgyStatusWatcher()
    reports = None
    if passthrough.returncode:
        print("agent-box: tmux cannot relay Herdr status; starting the provider in its ordinary tmux pane",
              file=sys.stderr, flush=True)
        if watcher is None:
            return os.execvpe(command[0], command, env)
        # Herdr already owns the provider PID, so Remote Control will not add a watcher.
        proxy = TerminalProxy("", output_filter=watcher.feed)
    else:
        reports = Reports(agent, watcher)
        # Newly attached clients receive the current state from the same ordered PTY
        # stream as native events, including events emitted while tmux was attaching.
        signal.signal(signal.SIGUSR1, reports.request_replay)
        hook = [tmux, "set-hook", "-t", pane, "client-attached", f"run-shell 'kill -USR1 {os.getpid()}'"]
        subprocess.run(hook, check=True)
        proxy = TerminalProxy("", output_filter=reports.feed, replay_output=reports.replay)
        env = {k: v for k, v in env.items() if k not in ("TMUX", "TMUX_PANE")}
    env["TERM_PROGRAM"] = "ghostty"
    try:
        proxy.start(command, env=env)
        rc = proxy.wait()
        return shell_status(rc)
    finally:
        proxy.close()
        if reports and (reports.root or reports.children):
            from contextlib import suppress
            with suppress(OSError):
                os.write(1, passthrough_frame(b"state=clear"))
