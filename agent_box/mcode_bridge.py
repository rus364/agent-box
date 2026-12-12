"""Tie MiniMax's profile-wide registrations to one live provider process."""
import contextlib
import fcntl
import hashlib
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
from .errors import AgentBoxError, SharedFileConflict


BOX_HELPER = ["/usr/bin/python3", "-I", "-S", str(paths.CONTAINER_LAUNCHER)]
LOCK = ".agent-box-mcode.lock"


def helper():
    from . import runtime
    if runtime.inside_box() and runtime.KEEPER_PATH.is_file():
        return BOX_HELPER
    return [sys.executable, "-B", "-I", "-S", str(paths.HOST_LAUNCHER)]


def protected_command(entry):
    python = Path(getattr(sys, "_base_executable", sys.executable)).resolve()
    return [str(python), "-B", "-I", "-S", str(entry)]


def desktop_helper():
    """Use the same protected entry before and after Core replaces the launcher."""
    from . import runtime_bundle
    root = paths.host_private_state() / "launcher"
    if not root.is_dir():
        return None
    entry = root / runtime_bundle.identity(paths.PACKAGE_ROOT) / "agent_box/__main__.py"
    if entry.is_file():
        return protected_command(entry)
    return None


def registration_helper():
    current = helper()
    marker = os.environ.get(herdr.RUN_ENV, "")
    if current != BOX_HELPER and re.fullmatch("mcode/[0-9a-f]{32}", marker):
        with contextlib.suppress(OSError, ValueError):
            record = herdr.read_receipt(herdr.private_root() / marker.split("/")[1])
            protected = desktop_helper()
            launch = record.get("resume_launcher")
            if protected and isinstance(launch, list) and launch[-len(protected):] == protected:
                return protected
    return current


NOTICE_EVENTS = ("Stop", "PermissionRequest")
HOOK_EVENTS = NOTICE_EVENTS + herdr.EVENTS
BOT_KEYS = (notify.NOTIFY_TOKEN_ENV, notify.NOTIFY_CHAT_ID_ENV)


def bot_environment(config):
    return {notify.NOTIFY_TOKEN_ENV: config.telegram_token, notify.NOTIFY_CHAT_ID_ENV: config.telegram_chat_id}


def shared_skills():
    source = paths.AGENT_SKILLS_DIR
    if source.parent != paths.DEFAULT_AGENTS_DIR and source.is_dir():
        return str(source.absolute())


def command(argv, browsers, *, container=False, notifications=False, desktop=False, skills=None):
    if not browsers and not notifications and not desktop and not skills:
        return argv
    launcher = BOX_HELPER if container else helper()
    options = {"browsers": browsers, "notifications": notifications, "desktop": desktop}
    if skills:
        options["skills"] = skills
    return [*launcher, "_mcode-start", json.dumps(options), *argv]


def skill_link_name(source):
    return "agent-box-shared-" + hashlib.sha256(os.fsencode(source)).hexdigest()


def reconcile_skills(directory, source, retiring, check):
    """MiniMax only follows immediate skill links. Bind ownership to the exact target."""
    target = directory / "skills"
    if target.is_symlink() or (target.exists() and not target.is_dir()):
        return [f"MiniMax: preserved non-directory or linked skills path {target}"] if source else []
    if retiring and target.is_dir() and not check:
        for link in target.glob("agent-box-shared-*"):
            if link.is_symlink() and link.name == skill_link_name(os.readlink(link)):
                link.unlink()
    if not source or (target.exists() and target.samefile(source)):
        return []
    report = []
    for skill in sorted(Path(source).iterdir()):
        if not (skill / "SKILL.md").is_file():
            continue
        link = target / skill_link_name(skill)
        if link.is_symlink() and os.readlink(link) == str(skill):
            continue
        existing = target / skill.name
        if existing.exists() or existing.is_symlink() or link.exists() or link.is_symlink():
            report.append(f"MiniMax: preserved existing skill entry for {skill.name} in {target}")
        elif not check:
            target.mkdir(mode=0o700, exist_ok=True)
            link.symlink_to(skill)
    return report


def reconcile(directory, names, events=(), retiring=(), skills=None, *, check=False):
    report = []
    added = []
    launcher = registration_helper()
    for filename, wanted in (("mcp.json", names), ("hooks.json", events)):
        if not wanted and not retiring:
            continue
        try:
            if filename == "mcp.json":
                report.extend(reconcile_servers(directory, names, retiring, check, launcher, added=added))
            else:
                report.extend(reconcile_hooks(directory, events, retiring, check, launcher))
        except SharedFileConflict:
            if added:
                # A sibling can still need other registrations, even when
                # this launch failed before acquiring its observer.
                reconcile_servers(directory, (), [launcher], False, launcher, scope=added)
            raise
        except (ValueError, OSError, AgentBoxError) as exc:
            report.append(f"MiniMax: cannot update {directory / filename}: {exc}")
    if skills or retiring:
        try:
            report.extend(reconcile_skills(directory, skills, retiring, check))
        except (ValueError, OSError) as exc:
            report.append(f"MiniMax: cannot update shared skills in {directory}: {exc}")
    return report


def hook_entry(launcher=None):
    launcher = launcher or helper()
    # A whole-box kill can take the observer with it. A dangling hook must
    # not abort a turn outside that installation, including standalone mcode.
    command = f"if [ -x {shlex.quote(launcher[0])} ] && [ -f {shlex.quote(launcher[-1])} ]; then exec " + shlex.join(
        [*launcher, "_mcode-event"]) + "; fi"
    return {"hooks": [{"type": "command", "command": command}]}


def server_entry(name, launcher=None):
    executable, *args = launcher or helper()
    return {"type": "stdio", "command": executable, "args": [*args, "_mcode-client", name], "enabled": True}


def reconcile_hooks(directory, events, retiring, check, launcher):
    from .claude_settings import uses_command
    path = directory / "hooks.json"
    data, info = atomicio.read_shared_file(path)
    doc = atomicio.parse_shared_json(data) if data is not None else {"enabled": True, "hooks": {}}
    if not isinstance(doc, dict) or not isinstance(doc.get("hooks"), dict):
        raise ValueError("expected a hooks object")
    hooks = doc["hooks"]
    entry = hook_entry(launcher)
    local = [hook_entry(command) for command in local_launchers()] if events else []
    changed = False
    report = []
    if events and doc.get("enabled", True) is not True:
        report.append(f"MiniMax: hooks disabled in {path}. Session events unavailable.")
        events = ()
    for event in HOOK_EVENTS:
        items = hooks.get(event, [])
        if not isinstance(items, list):
            raise ValueError(f"expected a list for {event}")
        for retired in retiring:
            old = hook_entry(retired)
            if old in items:
                items.remove(old)
                if not items:
                    del hooks[event]
                changed = True
        if event in events and not any(candidate in items for candidate in local):
            if any(uses_command(item, candidate["hooks"][0]["command"]) for item in items for candidate in local):
                report.append(f"MiniMax: preserved customized {event} hook in {path}")
            else:
                hooks[event] = [*items, entry]
                changed = True
    if changed:
        if len(json.dumps(doc, indent=2).encode()) + 1 > 256 * 1024:
            raise ValueError("hook settings would exceed 256 KiB")
        if not check:
            atomicio.write_shared_json(path, doc, data, info)
    return report


def reconcile_servers(directory, names, retiring, check, launcher, *, added=None, scope=None):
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
    installing = []
    if scope is None:
        scope = (BROWSER_MCP_SERVER_NAME, personal_browser.SERVER)
    local = local_launchers() if names else ()
    for name in scope:
        entry = server_entry(name, launcher)
        if any(servers.get(name) == server_entry(name, retired) for retired in retiring):
            del servers[name]
            changed = True
        if name in names:
            if name not in servers:
                servers[name] = entry
                installing.append(name)
                changed = True
            elif not any(servers[name] == server_entry(name, command) for command in local):
                report.append(f"MiniMax: preserved existing {name} in {path}. Cannot register this browser.")
    if changed and not check:
        atomicio.write_shared_json(path, doc, data, info)
        if added is not None:
            added.extend(installing)
    return report


@contextlib.contextmanager
def profile_lock(directory, *, create):
    with contextlib.ExitStack() as stack:
        folder = os.open(directory, os.O_DIRECTORY | os.O_NOFOLLOW)
        stack.callback(os.close, folder)
        lock = os.open(LOCK, (os.O_CREAT if create else 0) | os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK,
                       0o600, dir_fd=folder)
        stack.callback(os.close, lock)
        info = os.fstat(lock)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_uid != os.getuid():
            raise ValueError("invalid MiniMax session lock")
        if not os.path.samestat(os.fstat(folder), directory.stat()):
            raise ValueError("MiniMax directory changed")
        fcntl.flock(folder, fcntl.LOCK_EX | (0 if create else fcntl.LOCK_NB))
        yield folder, lock


def local_launchers():
    # A Desktop pane may overlap an ordinary host session. Both helpers
    # reach the observer identified by the provider PID, so register once.
    current = helper()
    if current == BOX_HELPER:
        return [current]
    from . import runtime_bundle
    result = [current]
    # The last observer may belong to a different installed package. Match
    # only complete, retained copies under this account's private bundle root.
    root = paths.host_private_state() / "launcher"
    for bundle in root.glob("*"):
        if not re.fullmatch(r"[0-9a-f]{64}", bundle.name) or bundle.is_symlink():
            continue
        marker = bundle / runtime_bundle.RETENTION_MARKER
        package = bundle / "agent_box"
        entry = package / "__main__.py"
        with contextlib.suppress(OSError):
            if (not marker.is_symlink() and marker.is_file() and marker.read_bytes() == b"1\n"
                    and not package.is_symlink() and not entry.is_symlink() and entry.is_file()
                    and runtime_bundle.identity(package) == bundle.name):
                protected = protected_command(entry)
                if protected != current:
                    result.append(protected)
    return result


def known_launchers():
    local = local_launchers()
    return local if BOX_HELPER in local else [*local, BOX_HELPER]


def idle(lock):
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return True
    except BlockingIOError:
        return False


def check_profile():
    """Exercise both planners without creating files, starting tools or reading credentials."""
    from .runtime import BROWSER_MCP_SERVER_NAME
    directory = mcode_account.profile_directory(os.environ)
    if directory.is_symlink() or (directory.exists() and not directory.is_dir()):
        raise AgentBoxError(f"MiniMax: expected a regular profile directory at {directory}")
    return directory, reconcile(directory, (BROWSER_MCP_SERVER_NAME, personal_browser.SERVER), HOOK_EVENTS,
                                skills=shared_skills(), check=True)


def cleanup_profile(directory):
    """A stopped box can leave a registration. Never create state during maintenance."""
    try:
        if not (directory / LOCK).exists():
            return []
        with profile_lock(directory, create=False) as (_, lock):
            return reconcile(directory, (), (), known_launchers()) if idle(lock) else []
    except (FileNotFoundError, BlockingIOError):
        return []
    except SharedFileConflict:
        raise
    except (OSError, ValueError) as exc:
        return [f"MiniMax: preserved {directory}: {exc}"]


def cleanup_profiles(state_root):
    """Only visit the selected host profile and this installation's private box state."""
    report = []
    try:
        selected = mcode_account.profile_directory(os.environ)
    except AgentBoxError:
        selected = None
    if selected is not None:
        report.extend(cleanup_profile(selected))
    try:
        root = paths.mcode_state_root(state_root, "")
        if root.is_dir():
            for workspace in root.iterdir():
                if (re.fullmatch("[0-9a-f]{16}", workspace.name) and not workspace.is_symlink()
                        and workspace.is_dir()):
                    for profile in workspace.iterdir():
                        if not profile.is_symlink() and profile.is_dir():
                            report.extend(cleanup_profile(profile))
    except SharedFileConflict:
        raise
    except (OSError, AgentBoxError) as exc:
        report.append(f"MiniMax: preserved workspace profiles: {exc}")
    return report


@contextlib.contextmanager
def registrations(directory, names, events=(), skills=None):
    """Serialize short edits separately from the shared lifetime of overlapping sessions."""
    from . import runtime
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    with profile_lock(directory, create=True) as (folder, lock):
        retiring = known_launchers() if idle(lock) else ()
        fcntl.flock(lock, fcntl.LOCK_SH | fcntl.LOCK_NB)
        installed = False
        try:
            report = runtime.apply_config(None, mcode_session=(directory, names, events, retiring, skills))
            installed = True
            fcntl.flock(folder, fcntl.LOCK_UN)
            yield report
        finally:
            fcntl.flock(folder, fcntl.LOCK_EX)
            if installed and idle(lock) and os.path.samestat(os.fstat(folder), directory.stat()):
                runtime.apply_config(None, mcode_session=(directory, (), (), known_launchers()))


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
        report = stack.enter_context(registrations(Path(request["directory"]), browsers, events, request.get("skills")))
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
