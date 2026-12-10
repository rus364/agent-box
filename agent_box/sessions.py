"""Address private tmux servers and list their sessions without runtime imports.

Containers provide project separation; host servers use the project's state
path instead. Neither shares a server with the user's ordinary tmux sessions.
"""
from __future__ import annotations

import subprocess
import hashlib
import os
import re
from pathlib import Path

from . import paths
from .errors import AgentBoxError
from .paths import CONTAINER_LAUNCHER_ROOT, HOST_TMUX_CONFIG

#: Mounted read-only into every box beside keeper.sh, so editing it does not
#: require rebuilding the image.
TMUX_CONFIG_PATH = CONTAINER_LAUNCHER_ROOT / "agent_box/tmux.conf"
#: A private server socket, so a tmux the user starts by hand inside the box
#: never shares a server with agent-box's own agent sessions.
TMUX_SOCKET = "agent-box"


def host_tmux_env(environment: dict[str, str] | None = None) -> dict[str, str]:
    # All clients use tmux's default socket directory, even across different
    # shells. An outer user tmux must not prevent attaching to our server.
    source = os.environ if environment is None else environment
    return {key: value for key, value in source.items() if key not in {"TMUX_TMPDIR", "TMUX"}}


def desktop_session(name: str) -> bool:
    return re.fullmatch(r"(?:claude|codex)-[0-9a-f]{32}", name) is not None


def tmux_argv(*args: str, host_root: Path | None = None, desktop: bool = False) -> list[str]:
    if host_root is not None:
        socket = "agent-box-host-" + hashlib.sha256(os.fsencode(host_root.resolve())).hexdigest()[:24]
        return ["tmux", "-f", str(HOST_TMUX_CONFIG), "-L", socket, *args]
    socket = ["-S", str(paths.CONTAINER_HERDR_TMUX)] if desktop else ["-L", TMUX_SOCKET]
    return ["tmux", "-f", str(TMUX_CONFIG_PATH), *socket, *args]


def tmux_sessions(container: str | None, *, host_root: Path | None = None, strict: bool = False,
                  desktop: bool | None = None) -> list[str]:
    """Every live session in a running box.

    Deliberately just names.  tmux still counts the client a closed terminal
    left behind as attached -- its pty is held open by conmon, so tmux never
    learns that nobody is there -- which makes "attached" exactly wrong for
    the sessions this is used to find.
    """
    if desktop is None and container and paths.herdr_state_root().is_dir():
        return (tmux_sessions(container, strict=strict, desktop=False)
                + tmux_sessions(container, strict=strict, desktop=True))
    command = tmux_argv("list-sessions", "-F", "#{session_name}", host_root=host_root, desktop=bool(desktop))
    try:
        result = subprocess.run(
            ["podman", "exec", container, *command] if container is not None else command,
            text=True, capture_output=True, timeout=5,
            **({"env": host_tmux_env()} if host_root is not None else {}),
        )
    except subprocess.TimeoutExpired as exc:
        raise AgentBoxError("could not list workspace sessions: tmux did not answer in 5 seconds") from exc
    except OSError as exc:
        raise AgentBoxError(f"could not list workspace sessions: {exc}") from exc
    if result.returncode:
        detail = (result.stderr or result.stdout or "").strip()
        # An empty box has no server yet; that is an answer, not a failure.
        # A server that exits while the client connects (just after
        # kill-server) leaves no sessions either.
        if ("no server running" in detail or
                ("error connecting" in detail and ("No such file or directory" in detail or not strict)) or
                ("server exited unexpectedly" in detail and not strict)):
            return []
        if "not found" in detail:
            if host_root is not None:
                raise AgentBoxError("tmux not found on the host")
            raise AgentBoxError("this workspace image has no tmux; run 'agent-box build'")
        raise AgentBoxError(f"could not list workspace sessions: {detail or 'no diagnostic from podman'}")
    return [line.strip() for line in result.stdout.splitlines() if line.strip()]


def tmux_session_exists(container: str | None, name: str, *, host_root: Path | None = None) -> bool:
    """Whether one named session is still running. Unknowable counts as gone.

    Callers use this to decide whether something an exited launcher started is
    still alive, so an unreachable box (removed, Podman unavailable) has to
    read as "gone" rather than propagate: the alternative is a session that
    can never be confirmed dead holding a resource forever.
    """
    try:
        return name in (tmux_sessions(container, desktop=desktop_session(name)) if host_root is None else
                        tmux_sessions(container, host_root=host_root))
    except AgentBoxError:
        return False
