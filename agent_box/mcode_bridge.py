"""Tie MiniMax's profile-wide registrations to one live provider process."""
import contextlib
import fcntl
import json
import os
from pathlib import Path
import re
import select
import shlex
import socket
import stat
import struct
import subprocess
import sys

from . import atomicio, herdr, mcode_account, notify, paths, personal_browser
from .errors import AgentBoxError


def helper():
    from . import runtime
    if runtime.inside_box() and runtime.KEEPER_PATH.is_file():
        return ["/usr/bin/python3", "-I", "-S", str(paths.CONTAINER_LAUNCHER)]
    return [sys.executable, "-B", "-I", "-S", str(paths.HOST_LAUNCHER)]


NOTICE_EVENTS = ("Stop", "PermissionRequest")
HOOK_EVENTS = NOTICE_EVENTS + herdr.EVENTS
BOT_KEYS = (notify.NOTIFY_TOKEN_ENV, notify.NOTIFY_CHAT_ID_ENV)


def bot_environment(config):
    return {notify.NOTIFY_TOKEN_ENV: config.telegram_token, notify.NOTIFY_CHAT_ID_ENV: config.telegram_chat_id}


def command(argv, browsers, *, container=False, notifications=False, desktop=False):
    if not browsers and not notifications and not desktop:
        return argv
    launcher = ["/usr/bin/python3", "-I", "-S", str(paths.CONTAINER_LAUNCHER)] if container else helper()
    options = {"browsers": browsers, "notifications": notifications, "desktop": desktop}
    return [*launcher, "_mcode-start", json.dumps(options), *argv]


def reconcile(directory, names, events=()):
    report = []
    for filename, edit, wanted in (("mcp.json", reconcile_servers, names), ("hooks.json", reconcile_hooks, events)):
        if wanted is not None and not wanted:
            continue
        try:
            report.extend(edit(directory, wanted))
        except (ValueError, OSError, AgentBoxError) as exc:
            report.append(f"MiniMax: cannot update {directory / filename}: {exc}")
    return report


def hook_entry():
    command = "exec " + shlex.join([*helper(), "_mcode-event"])
    return {"hooks": [{"type": "command", "command": command}]}


def server_entry(name):
    executable, *args = helper()
    return {"type": "stdio", "command": executable, "args": [*args, "_mcode-client", name], "enabled": True}


def reconcile_hooks(directory, events):
    from .claude_settings import uses_command
    path = directory / "hooks.json"
    data, info = atomicio.read_shared_file(path)
    doc = atomicio.parse_shared_json(data) if data is not None else {"enabled": True, "hooks": {}}
    if not isinstance(doc, dict) or not isinstance(doc.get("hooks"), dict):
        raise ValueError("expected a hooks object")
    if events and doc.get("enabled", True) is not True:
        return [f"MiniMax: hooks disabled in {path}. Session events unavailable."]
    hooks = doc["hooks"]
    entry = hook_entry()
    command = entry["hooks"][0]["command"]
    changed = False
    report = []
    for event in HOOK_EVENTS:
        items = hooks.get(event, [])
        if not isinstance(items, list):
            raise ValueError(f"expected a list for {event}")
        if events is None:
            if entry in items:
                items.remove(entry)
                if not items:
                    del hooks[event]
                changed = True
        elif event in events and entry not in items:
            if any(uses_command(item, command) for item in items):
                report.append(f"MiniMax: preserved customized {event} hook in {path}")
            else:
                hooks[event] = [*items, entry]
                changed = True
    if changed:
        if len(json.dumps(doc, indent=2).encode()) + 1 > 256 * 1024:
            raise ValueError("hook settings would exceed 256 KiB")
        atomicio.write_shared_json(path, doc, data, info)
    return report


def reconcile_servers(directory, names):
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
        entry = server_entry(name)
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
def registrations(directory, names, events=()):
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
            report = runtime.apply_config(None, mcode_session=(directory, names, events))
            fcntl.flock(folder, fcntl.LOCK_UN)
            yield report
        finally:
            fcntl.flock(folder, fcntl.LOCK_EX)
            with contextlib.suppress(BlockingIOError):
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                if os.path.samestat(os.fstat(folder), directory.stat()):
                    runtime.apply_config(None, mcode_session=(directory, None, None))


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


def event():
    """MiniMax strips launch variables from hooks. Only the root provider can reach its observer."""
    from .herdr_identity import parent_pid
    with contextlib.suppress(OSError, ValueError, AttributeError):
        raw = sys.stdin.buffer.read(1024 * 1024 + 1)
        if len(raw) > 1024 * 1024:
            return
        payload = json.loads(raw)
        kind = payload.get("hook_event_name")
        session = payload.get("session_id")
        if (payload.get("agent_id") or kind not in HOOK_EVENTS or not herdr.conversation(session, "mcode")):
            return
        provider = os.getppid()
        with socket.socket(socket.AF_UNIX) as sock:
            sock.settimeout(2)
            sock.connect(address(provider))
            if parent_pid(peer_pid(sock)) == provider:
                sock.sendall(f"{kind} {session}\n".encode("ascii"))
                sock.recv(1)


def serve(pid, life, server, browsers, events):
    from .herdr_identity import parent_pid
    from concurrent.futures import ThreadPoolExecutor
    sender = ThreadPoolExecutor(max_workers=1)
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
                kind, _, session = name.partition(" ")
                if kind in events and herdr.conversation(session, "mcode"):
                    if kind in herdr.EVENTS:
                        herdr.save_conversation(os.environ[herdr.RUN_ENV].split("/"), session)
                    else:
                        sender.submit(notify.notify_mcode, kind, os.getcwd())
                    peer.sendall(b"1")
                elif name in browsers:
                    peer.sendall(b"1")
                    peer.settimeout(None)
                    children = [child for child in children if child.poll() is None]
                    env = {k: v for k, v in os.environ.items() if k not in BOT_KEYS}
                    children.append(subprocess.Popen(browsers[name], stdin=peer, stdout=peer, env=env))
    finally:
        sender.shutdown(wait=False)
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
        events = NOTICE_EVENTS if request["notifications"] and all(os.environ.get(k) for k in BOT_KEYS) else ()
        if (request.get("desktop") and re.fullmatch(r"mcode/[0-9a-f]{32}", os.environ.get(herdr.RUN_ENV, ""))
                and os.environ.get(herdr.ROOT_PID_ENV) == str(pid)):
            events += herdr.EVENTS
        report = stack.enter_context(registrations(Path(request["directory"]), browsers, events))
        print(json.dumps(report), flush=True)
        serve(pid, life, server, browsers, events)


def start(options, argv):
    from .runtime import warn
    try:
        directory = mcode_account.profile_directory(os.environ, argv[1:])
        observer = subprocess.Popen([*helper(), "_mcode-watch"], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                    stderr=subprocess.DEVNULL, start_new_session=True)
        with observer.stdin:
            observer.stdin.write(json.dumps({"pid": os.getpid(), "directory": str(directory),
                                             **json.loads(options)}).encode())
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
    for key in BOT_KEYS:
        os.environ.pop(key, None)
    os.execvp(argv[0], argv)
