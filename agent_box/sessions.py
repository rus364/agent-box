"""Identify agent sessions and address private tmux servers without runtime imports.

Containers provide project separation; host servers use the project's state
path instead. Neither shares a server with the user's ordinary tmux sessions.
"""
from __future__ import annotations

from contextlib import ExitStack, contextmanager
import fcntl
import hashlib
import os
import re
import stat
import subprocess
import tempfile
from pathlib import Path

from . import browser, mcode, paths
from .errors import AgentBoxError
from .paths import CONTAINER_LAUNCHER_ROOT, HOST_TMUX_CONFIG

#: Mounted read-only into every box beside keeper.sh, so editing it does not
#: require rebuilding the image.
TMUX_CONFIG_PATH = CONTAINER_LAUNCHER_ROOT / "agent_box/tmux.conf"
#: A private server socket, so a tmux the user starts by hand inside the box
#: never shares a server with agent-box's own agent sessions.
TMUX_SOCKET = "agent-box"
# Live recovery needs a status relay. Cold recovery additionally needs a
# confirmed native conversation and account for the provider.
DESKTOP_PROGRAMS = {"claude": b"claude-code", "codex": b"codex", "mcode": b"mcode", "agy": b"antigravity"}
DESKTOP_RECOVERY_AGENTS = frozenset(DESKTOP_PROGRAMS)

# The native CLI sets these for its own session. A fresh process must not
# inherit them from a parent CLI or another checkout.
SESSION_MARKERS = {
    "claude": "CLAUDECODE",
    "codex": "CODEX_THREAD_ID",
    "mcode": mcode.BROKER,
    "agy": "ANTIGRAVITY_CONVERSATION_ID",
    "freehand": "FREEHAND_SESSION",
}
# The isolated browser socket grants access to just one Freehand session.
SESSION_ENV = frozenset((*SESSION_MARKERS.values(), mcode.SCOUT_PID, browser.FREEHAND_SOCKET))


def shell_status(returncode: int) -> int:
    """A negative subprocess status passed to SystemExit would wrap modulo 256."""
    return 128 - returncode if returncode < 0 else returncode


def request_pane_stop(directory, name) -> bool:
    # The recorder must see a new marker for this launch without following a box-supplied link.
    try:
        parent = os.open(directory, os.O_DIRECTORY | os.O_NOFOLLOW)
    except FileNotFoundError:
        return False
    try:
        try:
            fd = os.open(name + ".stop", os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_WRONLY, 0o600, dir_fd=parent)
        except FileExistsError:
            return True
        os.close(fd)
    finally:
        os.close(parent)
    return True


@contextmanager
def exit_status(path: Path, *, reserve=False):
    """Yield the recorder's code and pinned file, or (None, None) for a missing/empty record."""
    with ExitStack() as stack:
        try:
            parent = os.open(path.parent, os.O_DIRECTORY | os.O_NOFOLLOW)
        except FileNotFoundError:
            yield None, None
            return
        stack.callback(os.close, parent)
        if reserve:
            # Ordinary shell recorders write in place at exit. Pin that inode
            # before tmux evicts the previous client, even if it is still empty.
            try:
                os.close(os.open(path.name, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600, dir_fd=parent))
            except FileExistsError:
                pass
        # Pin even a device without opening its driver. Only reopen a verified
        # regular inode for I/O, regardless of subsequent changes to the name.
        try:
            entry = os.open(path.name, os.O_PATH | os.O_NOFOLLOW, dir_fd=parent)
        except FileNotFoundError:
            if not os.path.samestat(os.fstat(parent), path.parent.lstat()):
                raise ValueError("exit status directory changed")
            yield None, None
            return
        stack.callback(os.close, entry)
        info = os.fstat(entry)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_nlink != 1:
            raise ValueError("unsafe exit status file")
        fd = os.open(f"/proc/self/fd/{entry}", os.O_RDONLY | os.O_NONBLOCK)
        stack.callback(os.close, fd)
        fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
        data = os.read(fd, 5)
        if data and (not re.fullmatch(rb"(?:0|[1-9][0-9]{0,2})\n?", data) or int(data) > 255):
            raise ValueError("invalid exit status")
        current = os.fstat(fd)
        if not (os.path.samestat(info, os.stat(path.name, dir_fd=parent, follow_symlinks=False))
                and os.path.samestat(os.fstat(parent), path.parent.lstat())
                and current.st_nlink == 1 and current.st_size == len(data)):
            raise ValueError("exit status changed")
        # An unlocked empty file is left by a recorder lost before its final write.
        yield (int(data), (parent, info, fd)) if data else (None, None)


def recorder_active(path):
    """A pane recorder holds its exit status lock until it has stopped the child."""
    try:
        with exit_status(path):
            return False
    except BlockingIOError:
        return True
    except (OSError, ValueError) as exc:
        raise AgentBoxError(f"Could not verify pane {path.stem}: {exc}") from exc


def discard_status(path, opened, *, host):
    """Remove only the validated inode, even if the box replaces the directory entry."""
    parent, info, fd = opened
    if not desktop_session(path.stem):
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            # Another client has yet to read the result after attach-session -d.
            return
    try:
        if not os.path.samestat(info, os.stat(path.name, dir_fd=parent, follow_symlinks=False)):
            return
    except FileNotFoundError:
        return
    # Linux has no conditional unlink by inode. Move the reserved basename out
    # of the box's writable tree before deciding whether the displaced file is ours.
    staging_root = path.parent if host else path.parent.parent.parent
    directory = Path(tempfile.mkdtemp(prefix=".agent-box-status-", dir=staging_root))
    claimed = directory / path.name
    try:
        os.rename(path.name, claimed, src_dir_fd=parent)
    except FileNotFoundError:
        directory.rmdir()
        return
    except OSError:
        directory.rmdir()
        raise
    if not os.path.samestat(info, claimed.lstat()):
        try:
            os.link(claimed, path.name, dst_dir_fd=parent, follow_symlinks=False)
        except OSError:
            # Another writer may already own the name, or have moved a directory here.
            raise AgentBoxError(f"exit status changed during cleanup; displaced entry preserved at {claimed}") from None
    claimed.unlink()
    directory.rmdir()


#: The test runner points this at disposable state. tmux leaves a socket
#: file behind after its server exits; production keeps one per workspace
#: identity, which tmux reuses, but each fixture root would add a new one.
HOST_TMUX_TMPDIR: str | None = None


def host_tmux_env(environment: dict[str, str] | None = None) -> dict[str, str]:
    # All clients use tmux's default socket directory, even across different
    # shells. An outer user tmux must not prevent attaching to our server.
    source = os.environ if environment is None else environment
    env = {key: value for key, value in source.items() if key not in {"TMUX_TMPDIR", "TMUX"}}
    if HOST_TMUX_TMPDIR is not None:
        env["TMUX_TMPDIR"] = HOST_TMUX_TMPDIR
    return env


def desktop_session(name: str) -> bool:
    agent, _, key = name.partition("-")
    return agent in DESKTOP_RECOVERY_AGENTS and re.fullmatch(r"[0-9a-f]{32}", key) is not None


def tmux_argv(*args: str, host_root: Path | None = None, desktop: bool = False) -> list[str]:
    # Even after "--", tmux treats a final semicolon as a command separator
    # and consumes one escaping backslash. Append deliberate chains afterwards.
    args = tuple(arg[:-1] + r"\;" if arg.endswith(";") else arg for arg in args)
    if host_root is not None:
        if desktop:
            address = paths.private_host_tmux_socket(host_root)
            if address is None:
                raise AgentBoxError("Herdr Desktop private host tmux socket path is too long")
            socket = ["-S", str(address)]
        else:
            key = hashlib.sha256(os.fsencode(host_root.resolve())).hexdigest()[:24]
            socket = ["-L", "agent-box-host-" + key]
        return ["tmux", "-f", str(HOST_TMUX_CONFIG), *socket, *args]
    socket = ["-S", str(paths.CONTAINER_HERDR_TMUX)] if desktop else ["-L", TMUX_SOCKET]
    return ["tmux", "-f", str(TMUX_CONFIG_PATH), *socket, *args]


def tmux_sessions(container: str | None, *, host_root: Path | None = None, strict: bool = False,
                  desktop: bool | None = None, on_partial=None, executable=None, local=False) -> list[str]:
    """Every live session in a running box.

    Deliberately just names.  tmux still counts the client a closed terminal
    left behind as attached -- its pty is held open by conmon, so tmux never
    learns that nobody is there -- which makes "attached" exactly wrong for
    the sessions this is used to find.
    """
    if desktop is None and (container or host_root is not None):
        names, errors = [], []
        for server in (False, True):
            try:
                names.extend(tmux_sessions(container, host_root=host_root, strict=strict, desktop=server, executable=executable, local=local))
            except AgentBoxError as exc:
                errors.append(str(exc))
        if errors:
            problem = "; ".join(errors)
            if strict or on_partial is None or not names:
                raise AgentBoxError(problem)
            on_partial(problem)
        return names
    if desktop and host_root is not None and paths.private_host_tmux_socket(host_root) is None:
        return []
    command = tmux_argv("list-sessions", "-F", "#{session_name}", host_root=host_root, desktop=bool(desktop))
    server = "Desktop" if desktop else "ordinary"
    if host_root is not None:
        server += " host"
    failure = f"could not list {server} tmux sessions"
    if executable and container is None:
        command[0] = executable
    child_env = {}
    if host_root is not None:
        child_env["env"] = host_tmux_env()
    if container is not None:
        command = [executable or "podman", *(["--remote=false"] if local else []), "exec", container, *command]
        if local:
            from .host_podman import local_environment
            child_env["env"] = local_environment()
    try:
        result = subprocess.run(
            command, text=True, capture_output=True, timeout=5, **child_env,
        )
    except subprocess.TimeoutExpired as exc:
        raise AgentBoxError(f"{failure}: tmux did not answer in 5 seconds") from exc
    except UnicodeDecodeError as exc:
        raise AgentBoxError(f"{failure}: unreadable tmux output") from exc
    except OSError as exc:
        raise AgentBoxError(f"{failure}: {exc}") from exc
    if result.returncode:
        detail = (result.stderr or result.stdout or "").strip()
        # An empty box has no server yet; that is an answer, not a failure.
        # A server that exits while the client connects (just after
        # kill-server) leaves no sessions either.
        if ("no server running" in detail or
                ("error connecting" in detail and ("No such file or directory" in detail
                                                   or not strict and "Connection refused" in detail)) or
                ("server exited unexpectedly" in detail and not strict)):
            return []
        if "not found" in detail:
            if host_root is not None:
                raise AgentBoxError("tmux not found on the host")
            raise AgentBoxError(f"{failure}: this workspace image has no tmux; run 'agent-box build'")
        raise AgentBoxError(f"{failure}: {detail or 'no diagnostic from podman'}")
    names = [line.strip() for line in result.stdout.splitlines() if line.strip()]
    return [name for name in names if desktop_session(name)] if desktop else names


def tmux_session_exists(container: str | None, name: str, *, host_root: Path | None = None) -> bool:
    """Whether one named session is still running. Unknowable counts as gone.

    Callers use this to decide whether something an exited launcher started is
    still alive, so an unreachable box (removed, Podman unavailable) has to
    read as "gone" rather than propagate: the alternative is a session that
    can never be confirmed dead holding a resource forever.
    """
    try:
        return name in tmux_sessions(container, host_root=host_root, desktop=desktop_session(name))
    except AgentBoxError:
        return False
