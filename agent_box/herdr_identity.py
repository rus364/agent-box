"""Receive root conversation IDs from one admitted Linux tmux pane."""
import contextlib
import os
from pathlib import Path
import select
import socket
import struct
import subprocess
import sys
import time

from .errors import AgentBoxError
from .herdr import RUN_ENV, confirmed_identity, conversation, environment_frame, identity_path, process_stamp, read_environment, root_hook, route_identity
from .paths import CONTAINER_HERDR_IPC, CONTAINER_LAUNCHER
from .sessions import tmux_argv


def pidfd_open(pid):
    """Some standalone Python builds omit the wrapper even on a capable Linux host."""
    if hasattr(os, "pidfd_open"):
        return os.pidfd_open(pid)
    import ctypes
    libc = ctypes.CDLL(None, use_errno=True)
    if not hasattr(libc, "pidfd_open"):
        raise AgentBoxError("Observing a session requires pidfd_open in Python or libc")
    fd = libc.pidfd_open(pid, 0)
    if fd < 0:
        err = ctypes.get_errno()
        raise OSError(err, os.strerror(err))
    return fd


def endpoint(key):
    # Created inside the box. The host sees only stdout of its own podman exec.
    return str(CONTAINER_HERDR_IPC / (key + ".sock"))


@contextlib.contextmanager
def connection(key, *, startup=True):
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
        client.settimeout(15 if startup else 1)
        deadline = time.monotonic() + 15
        while True:
            try:
                client.connect(endpoint(key))
                break
            except (FileNotFoundError, ConnectionRefusedError):
                if not startup or time.monotonic() >= deadline:
                    raise
                time.sleep(0.05)
        yield client


def pane_environment(agent, key):
    identity_path(agent, key)
    with connection(key) as peer:
        peer.sendall(b"env\n")
        with peer.makefile("rb") as stream:
            environment = read_environment(stream)
            peer.sendall(b"1")
            if stream.read(1) != b"G":
                raise AgentBoxError("Herdr pane admission was interrupted")
            return environment


def start_provider(agent, key, command):
    """Keep this PID through exec so even a lost final grant leaves a verifiable owner."""
    identity_path(agent, key)
    with connection(key) as peer:
        peer.sendall(b"start\n")
        if peer.recv(1) != b"G":
            raise AgentBoxError("Herdr provider authorization was interrupted")
        peer.sendall(b"A")
        if peer.recv(1) != b"1":
            raise AgentBoxError("Herdr provider authorization was interrupted")
    os.execvp(command[0], command)


def report(key, session):
    with connection(key, startup=False) as peer:
        peer.sendall(session.encode("ascii") + b"\n")
        peer.recv(1)  # Keep the sender alive until its ancestry has been checked.


def parent_pid(pid):
    return int(Path(f"/proc/{pid}/stat").read_bytes().rsplit(b")", 1)[1].split()[1])


def owned_command(pid, args):
    process = Path(f"/proc/{pid}")
    argv = (process / "cmdline").read_bytes().split(b"\0")
    script_index = 3 if argv[1:3] == [b"-I", b"-S"] else 1
    arguments = script_index + 1
    if len(argv) <= script_index or argv[arguments:arguments + len(args)] != list(map(os.fsencode, args)):
        return False
    script = process / "cwd" / os.fsdecode(argv[script_index])
    return script.samefile(CONTAINER_LAUNCHER) and (process / "exe").samefile(sys.executable)


def provider_report(pid, pane, agent):
    # The proxy creates a new terminal session for its immediate child. On
    # older tmux it execs the provider in place. Both facts are kernel-owned.
    command = ["_mcode-watch", ""] if agent == "mcode" else ["_herdr-identity", ""]
    if not pane or not owned_command(pid, command):
        return False
    parent = parent_pid(pid)
    leader = os.getsid(parent)
    expected = leader if leader > 1 and parent_pid(leader) == pane else pane
    return root_hook(agent, expected, parent)


def collect(agent, key, initial, environment, route_names):
    """An unmounted stream and kernel peer identity bind each update to the named pane."""
    identity_path(agent, key)  # Validate before constructing a path or tmux target.
    if initial and not conversation(initial, agent):
        return
    bind_identity = environment.get(RUN_ENV) == f"{agent}/{key}"
    route = route_identity(environment, route_names).encode("ascii")
    CONTAINER_HERDR_IPC.mkdir(mode=0o700, exist_ok=True)
    address = endpoint(key)
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as server, contextlib.ExitStack() as cleanup:
        server.bind(address)
        cleanup.callback(Path(address).unlink, missing_ok=True)
        os.chmod(address, 0o600)
        server.listen()
        target = "=" + agent + "-" + key + ":"
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline:
            if select.select([sys.stdin.buffer], [], [], 0)[0]:
                return
            query = subprocess.run(tmux_argv("display-message", "-p", "-t", target, "#{session_name} #{pane_pid}", desktop=True),
                                   capture_output=True, timeout=2, env=os.environ | {"PATH": os.defpath})
            fields = query.stdout.split()
            if len(fields) == 2 and fields[0].decode() == agent + "-" + key and fields[1].isdigit():
                break
            time.sleep(0.05)
        else:
            return
        root = int(fields[1])
        life = pidfd_open(root)
        cleanup.callback(os.close, life)
        pane = None
        stamped = False
        verified = bool(initial)
        awaiting_start = True
        lifetimes = [life]
        while True:
            pending = [sys.stdin.buffer] if awaiting_start else []
            ready = select.select([server, *lifetimes, *pending], [], [])[0]
            if any(fd in ready for fd in (*lifetimes, *pending)):
                return
            peer, _ = server.accept()
            with peer, contextlib.suppress(OSError, ValueError, IndexError):
                peer.settimeout(1)
                pid, uid, _ = struct.unpack("3i", peer.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12))
                if uid != os.getuid():
                    continue
                with peer.makefile("rb") as stream:
                    value = stream.readline(64).rstrip(b"\n").decode("ascii")
                if (value == "env" and pane is None and parent_pid(pid) == root
                        and owned_command(pid, ["_herdr-pane", agent, key])):
                    pane_life = pidfd_open(pid)
                    cleanup.callback(os.close, pane_life)
                    lifetimes.append(pane_life)
                    peer.sendall(environment_frame(environment))
                    if peer.recv(1) != b"1":
                        return
                    peer.sendall(b"G")
                    pane = pid
                elif (value == "start" and awaiting_start and pane and (pid == pane or parent_pid(pid) == pane)
                      and owned_command(pid, ["_herdr-start", agent, key])):
                    stamp = process_stamp(pid)
                    if not stamp:
                        return
                    peer.sendall(b"G")
                    if peer.recv(1) != b"A":
                        return
                    os.write(2, b"ready " + stamp.removeprefix(b"\n@") + b" " + route + b"\n")
                    if sys.stdin.buffer.read(1) != b"1":
                        return
                    peer.sendall(b"1")
                    awaiting_start = False
                elif bind_identity and not awaiting_start and conversation(value, agent) and provider_report(pid, pane, agent):
                    if initial and value != initial:
                        os.write(1, b"!")
                        return
                    if not verified:
                        initial = value
                        binding = confirmed_identity(agent, value, Path.cwd(), environment)
                        if binding is None:
                            continue
                        os.write(1, binding)
                        verified = True
                    if not stamped:
                        stamp = process_stamp(parent_pid(pid))
                        os.write(1, stamp)
                        stamped = bool(stamp)
                    peer.sendall(b"1")
