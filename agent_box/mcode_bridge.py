"""Tie MiniMax's profile-wide registrations to one live provider process."""
import contextlib
import fcntl
import json
import os
from pathlib import Path
import select
import socket
import stat
import struct
import subprocess
import sys

from . import atomicio, mcode_account, paths, personal_browser
from .errors import AgentBoxError


def helper():
    from . import runtime
    if runtime.inside_box() and runtime.KEEPER_PATH.is_file():
        return ["/usr/bin/python3", "-I", "-S", str(paths.CONTAINER_LAUNCHER)]
    return [sys.executable, "-B", "-I", "-S", str(paths.HOST_LAUNCHER)]


def command(argv, browsers, *, container=False):
    if not browsers:
        return argv
    launcher = ["/usr/bin/python3", "-I", "-S", str(paths.CONTAINER_LAUNCHER)] if container else helper()
    return [*launcher, "_mcode-start", json.dumps(browsers), *argv]


def reconcile(directory, names):
    """Only the last launch removes exact registrations. Preserve edited entries."""
    from .runtime import BROWSER_MCP_SERVER_NAME
    path = directory / "mcp.json"
    data, info = atomicio.read_shared_file(path)
    doc = atomicio.parse_shared_json(data) if data is not None else {}
    if not isinstance(doc, dict) or not isinstance(doc.setdefault("mcpServers", {}), dict):
        raise ValueError("expected an mcpServers object")
    servers = doc["mcpServers"]
    report = []
    changed = False
    for name in (BROWSER_MCP_SERVER_NAME, personal_browser.SERVER):
        executable, *args = helper()
        entry = {"type": "stdio", "command": executable, "args": [*args, "_mcode-client", name], "enabled": True}
        if names is None:
            if servers.get(name) == entry:
                del servers[name]
                changed = True
        elif name in names:
            if name not in servers:
                servers[name] = entry
                changed = True
            elif servers[name] != entry:
                report.append(f"MiniMax: preserved existing {name} in {path}. Cannot register this browser.")
    if changed:
        atomicio.write_shared_json(path, doc, data, info)
    return report


@contextlib.contextmanager
def registrations(directory, names):
    """Serialize short edits separately from the shared lifetime of overlapping sessions."""
    from . import runtime
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    with contextlib.ExitStack() as stack:
        folder = os.open(directory, os.O_DIRECTORY | os.O_NOFOLLOW)
        stack.callback(os.close, folder)
        lock = os.open(".agent-box-mcode.lock", os.O_CREAT | os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK,
                       0o600, dir_fd=folder)
        stack.callback(os.close, lock)
        info = os.fstat(lock)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_uid != os.getuid():
            raise ValueError("invalid MiniMax session lock")
        if not os.path.samestat(os.fstat(folder), directory.stat()):
            raise ValueError("MiniMax directory changed")
        fcntl.flock(folder, fcntl.LOCK_EX)
        fcntl.flock(lock, fcntl.LOCK_SH | fcntl.LOCK_NB)
        try:
            report = runtime.apply_config(None, mcode_session=(directory, names))
            fcntl.flock(folder, fcntl.LOCK_UN)
            yield report
        finally:
            fcntl.flock(folder, fcntl.LOCK_EX)
            with contextlib.suppress(BlockingIOError):
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                if os.path.samestat(os.fstat(folder), directory.stat()):
                    runtime.apply_config(None, mcode_session=(directory, None))


def address(pid):
    # Host networking shares abstract sockets across different PID namespaces.
    namespace = os.stat("/proc/self/ns/pid").st_ino
    return f"\0agent-box-mcode-{namespace}-{os.getuid()}-{pid}"


def peer_pid(sock):
    pid, uid, _ = struct.unpack("3i", sock.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12))
    if uid != os.getuid():
        raise ValueError("unexpected MiniMax peer")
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


def client(name):
    from .herdr_identity import parent_pid
    from .browser_client import relay
    provider = os.getppid()
    with socket.socket(socket.AF_UNIX) as sock:
        try:
            sock.settimeout(3)
            sock.connect(address(provider))
            if parent_pid(peer_pid(sock)) != provider:
                raise ValueError("unrelated session")
            sock.sendall(name.encode("ascii") + b"\n")
            active = sock.recv(1) == b"1"
        except (ValueError, OSError):
            active = False
        if active:
            sock.settimeout(None)
            relay(sock)
        else:
            empty_server()


def serve(pid, life, server, browsers):
    from .herdr_identity import parent_pid
    children = []
    try:
        while life not in select.select([server, life], [], [])[0]:
            peer, _ = server.accept()
            with peer, contextlib.suppress(OSError, ValueError):
                peer.settimeout(2)
                if parent_pid(peer_pid(peer)) != pid:
                    continue
                with peer.makefile("rb") as stream:
                    name = stream.readline(64).rstrip(b"\n").decode("ascii")
                if name in browsers:
                    peer.sendall(b"1")
                    peer.settimeout(None)
                    children = [child for child in children if child.poll() is None]
                    children.append(subprocess.Popen(browsers[name], stdin=peer, stdout=peer))
    finally:
        for child in children:
            if child.poll() is None:
                child.terminate()


def watch():
    """A detached observer follows the provider through exec and tmux detach."""
    pid = os.getppid()
    with contextlib.ExitStack() as stack:
        life = os.pidfd_open(pid)
        stack.callback(os.close, life)
        request = json.load(sys.stdin)
        if request["pid"] != pid:
            return
        server = stack.enter_context(socket.socket(socket.AF_UNIX))
        server.bind(address(pid))
        server.listen()
        browsers = request["browsers"]
        report = stack.enter_context(registrations(Path(request["directory"]), browsers))
        print(json.dumps(report), flush=True)
        serve(pid, life, server, browsers)


def start(options, argv):
    from .runtime import warn
    try:
        directory = mcode_account.profile_directory(os.environ, argv[1:])
        observer = subprocess.Popen([*helper(), "_mcode-watch"], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                    stderr=subprocess.DEVNULL, start_new_session=True)
        with observer.stdin:
            observer.stdin.write(json.dumps({"pid": os.getpid(), "directory": str(directory),
                                             "browsers": json.loads(options)}).encode())
        with observer.stdout:
            if not select.select([observer.stdout], [], [], 10)[0]:
                observer.terminate()
                raise AgentBoxError("timed out waiting for the MiniMax profile")
            line = observer.stdout.readline()
        if not line:
            raise AgentBoxError(f"check MiniMax settings and access to {directory}")
        for notice in json.loads(line):
            warn(notice)
    except (OSError, ValueError, AgentBoxError) as exc:
        warn(f"MiniMax integrations unavailable: {exc}")
    os.execvp(argv[0], argv)
