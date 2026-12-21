"""Consume one launch's private environment for a pane or a direct box process."""
import json
import os
from pathlib import Path
import socket
import struct
import subprocess
import sys
import threading


def check_peer(peer):
    credentials = peer.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("3i"))
    if struct.unpack("3i", credentials)[1] != os.getuid():
        raise PermissionError("unexpected pane owner")


def relay_key(name, channel, command):
    """A shared tmux server must neither inherit the key nor save it in the pane file."""
    value = os.environb.pop(os.fsencode(name))
    with socket.socket(socket.AF_UNIX, socket.SOCK_SEQPACKET) as listener:
        listener.bind("\0agent-box-" + channel)
        listener.listen(1)
        listener.settimeout(30)

        def deliver():
            try:
                with listener.accept()[0] as peer:
                    check_peer(peer)
                    peer.sendall(value)
            except OSError:
                # A failed or cancelled pane has no credential to consume.
                pass
            finally:
                listener.close()

        threading.Thread(target=deliver, daemon=True).start()
        return subprocess.call(command)


def receive_key(channel):
    with socket.socket(socket.AF_UNIX, socket.SOCK_SEQPACKET) as peer:
        peer.settimeout(30)
        peer.connect("\0agent-box-" + channel)
        check_peer(peer)
        value, _, flags, _ = peer.recvmsg(131072)
        if not value or flags & socket.MSG_TRUNC:
            raise OSError("missing pane credential")
        return os.fsdecode(value)


def main():
    if sys.argv[1] == "--relay-key":
        raise SystemExit(relay_key(sys.argv[2], sys.argv[3], sys.argv[4:]))
    key = None
    if sys.argv[1] == "--receive-key":
        key = sys.argv[2]
        try:
            value = receive_key(sys.argv[3])
        except OSError:
            raise SystemExit("agent-box: cannot receive connection key for this pane. Relaunch the session.") from None
        del sys.argv[1:4]
    if sys.argv[1] == "--gate":
        fd = int(sys.argv[2])
        try:
            admitted = os.read(fd, 1) == b"1"
        finally:
            os.close(fd)
        if admitted:
            try:
                os.execvpe(sys.argv[3], sys.argv[3:], os.environ)
            except OSError as exc:
                print(f"agent-box: cannot start {sys.argv[3]}: {exc.strerror}", file=sys.stderr)
                raise SystemExit(127 if isinstance(exc, FileNotFoundError) else 126) from None
        return
    overlay = sys.argv[1] in ("--overlay", "--overlay-git", "--overlay-direct")
    source, *command = sys.argv[2:] if overlay else sys.argv[1:]
    if source == "--direct":
        environment = dict(os.environ)
    else:
        path = Path(source)
        try:
            environment = json.loads(path.read_text())
        finally:
            path.unlink(missing_ok=True)
        if overlay:
            inherited = dict(os.environ)
            if sys.argv[1] == "--overlay-git":
                inherited = {key: value for key, value in inherited.items() if not key.startswith("GIT_")}
            environment = inherited | environment
    if key:
        environment[key] = value
    # These identify the new pane, not the caller's possibly nested tmux.
    if sys.argv[1] != "--overlay-direct":
        for name in ("TERM", "TMUX", "TMUX_PANE"):
            if name in os.environ:
                environment[name] = os.environ[name]
    if not overlay and "AGENT_BOX_HOST_CLUSTER" in environment:
        sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
        from agent_box import host_k3s
        raise SystemExit(host_k3s.run(command, environment))
    os.execvpe(command[0], command, environment)


if __name__ == "__main__":
    main()
