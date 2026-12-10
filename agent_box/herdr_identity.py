"""Receive root conversation IDs from one admitted Linux tmux pane."""
import contextlib
import os
from pathlib import Path
import select
import socket
import struct
import subprocess
import time

from .herdr import conversation, identity_path
from .paths import CONTAINER_HERDR_IPC
from .sessions import tmux_argv


def endpoint(key):
    # Created inside the box. The host sees only stdout of its own podman exec.
    return str(CONTAINER_HERDR_IPC / (key + ".sock"))


def report(key, session):
    with socket.socket(socket.AF_UNIX, socket.SOCK_SEQPACKET) as client:
        client.settimeout(2)
        deadline = time.monotonic() + 2
        while True:
            try:
                client.connect(endpoint(key))
                break
            except (FileNotFoundError, ConnectionRefusedError):
                if time.monotonic() >= deadline:
                    return
                time.sleep(0.05)
        client.sendall(session.encode("ascii"))
        client.recv(1)  # Keep the sending PID alive through the ancestry check.


def descendant(pid, root):
    while pid > 1 and pid != root:
        status = Path(f"/proc/{pid}/stat").read_bytes().rsplit(b")", 1)[1].split()
        parent = int(status[1])
        if parent == pid:
            break
        pid = parent
    return pid == root


def collect(agent, key, initial):
    """An unmounted stream and kernel peer identity bind each update to the named pane."""
    identity_path(agent, key)  # Validate before constructing a path or tmux target.
    if initial and not conversation(initial):
        return
    CONTAINER_HERDR_IPC.mkdir(mode=0o700, exist_ok=True)
    address = endpoint(key)
    with socket.socket(socket.AF_UNIX, socket.SOCK_SEQPACKET) as server, contextlib.ExitStack() as cleanup:
        server.bind(address)
        cleanup.callback(Path(address).unlink, missing_ok=True)
        os.chmod(address, 0o600)
        server.listen()
        target = "=" + agent + "-" + key + ":"
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline:
            query = subprocess.run(tmux_argv("display-message", "-p", "-t", target, "#{session_name} #{pane_pid}"),
                                   capture_output=True, timeout=2)
            fields = query.stdout.split()
            if len(fields) == 2 and fields[0].decode() == agent + "-" + key and fields[1].isdigit():
                break
            time.sleep(0.05)
        else:
            return
        root = int(fields[1])
        life = os.pidfd_open(root)
        cleanup.callback(os.close, life)
        while True:
            ready = select.select([server, life], [], [])[0]
            if life in ready:
                return
            peer, _ = server.accept()
            with peer, contextlib.suppress(OSError, ValueError, IndexError):
                peer.settimeout(1)
                pid, uid, _ = struct.unpack("3i", peer.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12))
                value = peer.recv(64).decode("ascii")
                if uid == os.getuid() and descendant(pid, root) and conversation(value):
                    if not initial:
                        os.write(1, value.encode("ascii"))
                        initial = value
                    elif value != initial:
                        os.write(1, b"!")
                        return
                    peer.sendall(b"1")
