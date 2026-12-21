"""Standalone browser stdio and MiniMax event client for host and workspace sessions."""
import contextlib
import json
import os
from pathlib import Path
import socket
import struct
import sys
import threading


MCODE_EVENT_LINE_LIMIT = 512 * 1024
MCODE_REPLY_LIMIT = 32768


def main():
    if sys.argv[1:] in (["--mcode-event"], ["--mcode-event", "--preserve-empty"]):
        return event()
    if len(sys.argv) == 3 and sys.argv[1] in {"--mcode-client", "--agy-client"}:
        return client(sys.argv[2], kind=sys.argv[1].removeprefix("--").removesuffix("-client"))
    return connect(Path(sys.argv[1]))


def connect(endpoint):
    # Relative connect avoids AF_UNIX's short pathname limit for state roots.
    os.chdir(endpoint.parent)
    with socket.socket(socket.AF_UNIX) as connection:
        try:
            connection.connect(endpoint.name)
        except OSError as exc:
            print(f"agent-box browser unavailable: {exc}; restart this agent session", file=sys.stderr)
            return 1

        relay(connection)
    return 0


def relay(connection):
    def send():
        try:
            while data := os.read(0, 65536):
                connection.sendall(data)
            connection.shutdown(socket.SHUT_WR)
        except OSError:
            pass

    threading.Thread(target=send, daemon=True).start()
    while data := connection.recv(65536):
        sys.stdout.buffer.write(data)
        sys.stdout.buffer.flush()


def parent_pid(pid):
    return int(Path(f"/proc/{pid}/stat").read_bytes().rsplit(b")", 1)[1].split()[1])


def address(pid, kind="mcode"):
    # Host networking shares abstract sockets across different PID namespaces.
    namespace = os.stat("/proc/self/ns/pid").st_ino
    return f"\0agent-box-{kind}-{namespace}-{os.getuid()}-{pid}"


def peer_pid(sock):
    pid, uid, _ = struct.unpack("3i", sock.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12))
    if uid != os.getuid():
        raise ValueError("unexpected agent peer")
    return pid


def empty_server():
    """A sibling with no grant can still see the shared entry during discovery."""
    for line in sys.stdin:
        request = json.loads(line)
        if "id" not in request:
            continue
        reply = {"jsonrpc": "2.0", "id": request["id"]}
        if request.get("method") == "initialize":
            reply["result"] = {"protocolVersion": request["params"]["protocolVersion"], "capabilities": {"tools": {}},
                               "serverInfo": {"name": "agent-box-disabled", "version": "1"}}
        elif request.get("method") == "tools/list":
            reply["result"] = {"tools": []}
        elif request.get("method") == "ping":
            reply["result"] = {}
        else:
            reply["error"] = {"code": -32601, "message": "Browser disabled for this session"}
        print(json.dumps(reply), flush=True)


def client(name, kind="mcode"):
    provider = os.getppid()
    with socket.socket(socket.AF_UNIX) as sock:
        try:
            sock.settimeout(3)
            sock.connect(address(provider, kind))
            if parent_pid(peer_pid(sock)) != provider:
                raise ValueError("unrelated session")
            sock.sendall(name.encode("ascii") + b"\n")
            reply = sock.recv(1)
            if reply == b"0":
                print("agent-box browser unavailable: cannot start the browser client", file=sys.stderr)
                return 1
            active = reply == b"1"
        except (ValueError, OSError, IndexError):
            active = False
        if active:
            sock.settimeout(None)
            relay(sock)
        else:
            empty_server()


def event():
    """MiniMax strips launch variables from hooks. Only the root provider can reach its observer."""
    with contextlib.suppress(OSError, ValueError, AttributeError):
        raw = sys.stdin.buffer.read(1024 * 1024 + 1)
        if len(raw) > 1024 * 1024:
            return
        payload = json.loads(raw)
        kind = payload.get("hook_event_name")
        session = payload.get("session_id")
        if (payload.get("agent_id") or not isinstance(kind, str) or not isinstance(session, str)
                or not kind.isalpha() or not session.startswith("mvs_") or not session[4:].isalnum()):
            return
        provider = os.getppid()
        with socket.socket(socket.AF_UNIX) as sock:
            sock.settimeout(2)
            sock.connect(address(provider))
            if parent_pid(peer_pid(sock)) == provider:
                cwd = payload.get("cwd")
                project = Path(cwd).name if isinstance(cwd, str) and os.path.isabs(cwd) else Path.cwd().name
                reply = payload.get("last_assistant_message") if kind == "Stop" else None
                if not isinstance(reply, str):
                    reply = ""
                elif len(reply) > MCODE_REPLY_LIMIT:
                    reply = "Assistant reply omitted because it was too large."
                data = json.dumps([project, reply])
                sock.sendall(f"{kind} {session} {data}\n".encode("ascii"))
                sock.recv(1)


if __name__ == "__main__":
    raise SystemExit(main())
