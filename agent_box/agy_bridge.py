
"""Keep Antigravity's shared MCP registrations scoped to a provider PID."""
from contextlib import ExitStack, contextmanager, suppress
import errno
import fcntl
import hashlib
import json
import os
from pathlib import Path
import select
import socket
import stat
import subprocess
import sys

from . import agy, atomicio, browser_client, host_k3s, notify, paths, personal_browser, pidfd
from .errors import AgentBoxError

LOCK = ".agent-box-agy.lock"
CLIENT = Path(browser_client.__file__).read_text(encoding="utf-8")


def client_command(*args, interpreter=None, source=None):
    python = sys.executable if interpreter is None else interpreter
    source = CLIENT if source is None else source
    digest = hashlib.sha256(json.dumps([python, source, *args]).encode()).hexdigest()
    return [python, "-I", "-S", "-c", f"# agent-box agy {digest}\n{source}", *args]


def owned_client(command, *args):
    if (not isinstance(command, list) or len(command) != 5 + len(args)
            or not all(isinstance(item, str) for item in command)):
        return False
    _, _, source = command[4].partition("\n")
    return command == client_command(*args, interpreter=command[0], source=source)


def server_names():
    from .runtime import BROWSER_MCP_SERVER_NAME
    return BROWSER_MCP_SERVER_NAME, personal_browser.SERVER


def server_entry(name):
    python, *args = client_command("--agy-client", name)
    return {"command": python, "args": args, "disabled": False}


def owned_server(entry, name):
    return (name in server_names() and isinstance(entry, dict) and entry.keys() == {"command", "args", "disabled"}
            and entry["disabled"] is False and isinstance(entry["args"], list)
            and owned_client([entry["command"], *entry["args"]], "--agy-client", name))


def pending_registration(path):
    return path.with_name(f".agent-box-{path.name}.pending")


def _pending(path):
    try:
        return os.readlink(pending_registration(path)) == path.name
    except FileNotFoundError:
        return False
    except OSError as exc:
        if exc.errno != errno.EINVAL:
            raise
        return False


def reconcile_servers(root, names, retiring, *, check=False):
    return _reconcile(paths.agy_mcp_path(root), names, retiring, check=check)


def _reconcile(path, names, retiring, *, check=False):
    from .agy_settings import _style, read_mcp_registry

    pending = _pending(path)
    if not names and not pending:
        return []
    data, original, info = read_mcp_registry(path)
    if not isinstance(data.get("mcpServers", {}), dict):
        raise ValueError(f"Invalid mcpServers in {path}: expected named objects")
    servers = data.get("mcpServers", {}).copy()
    report = []
    for name in server_names():
        if retiring and pending and owned_server(servers.get(name), name):
            del servers[name]
        if name in names:
            if name not in servers:
                servers[name] = server_entry(name)
            elif not owned_server(servers[name], name):
                report.append(f"Antigravity: preserved existing {name} in {path}. Cannot register this browser.")
    if check:
        return report
    if servers != data.get("mcpServers", {}):
        if names and not pending:
            # Publish the cleanup receipt first so a killed box can be repaired.
            pending_registration(path).symlink_to(path.name)
        data["mcpServers"] = servers
        atomicio.write_shared_text(path, _style(data, original), original, info, temporary=True)
    if retiring and pending and not names:
        atomicio.retire_shared_symlink(pending_registration(path), lambda target: target == path.name)
        report.append(f"retired temporary Antigravity browser registrations in {path}")
    return report


@contextmanager
def _session_lock(folder, *, create=False):
    lock = os.open(LOCK, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | (os.O_CREAT if create else 0),
                   0o600, dir_fd=folder)
    try:
        info = os.fstat(lock)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_uid != os.getuid():
            raise ValueError("invalid Antigravity session lock")
        yield lock
    finally:
        os.close(lock)


def idle(lock):
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        return False
    return True


def _retire(folder):
    fcntl.flock(folder, fcntl.LOCK_EX)
    try:
        with _session_lock(folder) as lock:
            if idle(lock):
                return _reconcile(_registry(folder), (), True)
        return []
    finally:
        fcntl.flock(folder, fcntl.LOCK_UN)


def _registry(folder):
    return Path(f"/proc/self/fd/{folder}") / paths.agy_mcp_path().name


def _display(message, folder, directory):
    return str(message).replace(str(_registry(folder).parent), str(directory))


def cleanup(root, *, report=None):
    directory = paths.agy_config_dir(root)
    path = paths.agy_mcp_path(root)
    try:
        if root.is_symlink() or directory.is_symlink() or not _pending(path):
            return []
        folder = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    except FileNotFoundError:
        return []
    except OSError as exc:
        return [f"Antigravity: preserved {path} ({exc})"]
    try:
        if not os.path.samestat(os.fstat(folder), directory.lstat()):
            raise ValueError("the configuration directory changed")
        lines = _retire(folder)
        if report is not None:
            report.extend(_display(line, folder, directory) for line in lines)
    except (AgentBoxError, OSError, ValueError) as exc:
        return [f"Antigravity: preserved {path} ({_display(exc, folder, directory)})"]
    finally:
        os.close(folder)
    return []


def cleanup_workspace_states(state_root, *, report=None):
    from .agy_settings import workspace_states
    return [error for root in workspace_states(state_root) for error in cleanup(root, report=report)]


def command(argv, browsers, *, container=False):
    if not browsers or agy.invocation(argv[1:]).info:
        return argv
    from . import runtime
    return [*runtime.helper(container), "_agy-start", json.dumps({"browsers": browsers}), *argv]


def split_command(argv):
    from . import runtime
    for container in (True, False):
        args = runtime.helper_arguments(argv, container=container)
        if len(args) >= 3 and args[0] == "_agy-start":
            return argv[:len(argv) - len(args) + 2], args[2:]
    return [], argv


def _serve(pid, life, server, browsers):
    children = []
    env = {key: value for key, value in os.environ.items() if key not in notify.BOT_KEYS}
    try:
        readers = [server] if life is None else [server, life]
        while os.getppid() == pid:
            ready = select.select(readers, [], [], 1 if life is None else None)[0]
            if life in ready or os.getppid() != pid:
                break
            if server not in ready:
                continue
            peer, _ = server.accept()
            with peer, suppress(OSError, ValueError, IndexError):
                peer.settimeout(2)
                if browser_client.parent_pid(browser_client.peer_pid(peer)) != pid or os.getppid() != pid:
                    continue
                with peer.makefile("rb") as stream:
                    line = stream.readline(128)
                if not line.endswith(b"\n") or (name := line[:-1].decode("ascii")) not in browsers:
                    continue
                peer.settimeout(None)
                children = [child for child in children if child.poll() is None]
                try:
                    # The stdio bridge sends nothing until it receives MCP input.
                    children.append(subprocess.Popen(browsers[name], stdin=peer, stdout=peer, env=env))
                except (OSError, ValueError):
                    peer.sendall(b"0")
                else:
                    peer.sendall(b"1")
    finally:
        for child in children:
            if child.poll() is None:
                with suppress(ProcessLookupError):
                    child.terminate()
        for child in children:
            try:
                child.wait(timeout=1)
            except subprocess.TimeoutExpired:
                child.kill()
                child.wait()


def watch():
    request = json.load(sys.stdin)
    pid = request["pid"]
    if os.getppid() != pid:
        return
    folder, lock = request["folder"], request["lock"]
    os.set_inheritable(folder, False)
    os.set_inheritable(lock, False)
    try:
        with ExitStack() as stack:
            try:
                life = pidfd.open_process(pid)
            except OSError:
                life = None
            else:
                stack.callback(os.close, life)
            server = stack.enter_context(socket.socket(socket.AF_UNIX))
            server.bind(browser_client.address(pid, "agy"))
            server.listen()
            print("ready", flush=True)
            _serve(pid, life, server, request["browsers"])
    finally:
        os.close(lock)
        try:
            _retire(folder)
        finally:
            os.close(folder)


def _start_observer(folder, lock, browsers):
    from . import runtime
    observer = subprocess.Popen([*runtime.helper(), "_agy-watch"], stdin=subprocess.PIPE,
                                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                start_new_session=True, pass_fds=(folder, lock))
    try:
        with observer.stdin:
            observer.stdin.write(json.dumps({"pid": os.getpid(), "folder": folder, "lock": lock,
                                             "browsers": browsers}).encode())
        with observer.stdout:
            if not select.select([observer.stdout], [], [], 5)[0] or observer.stdout.readline() != b"ready\n":
                raise AgentBoxError("Antigravity browser observer did not start")
    except BaseException:
        observer.kill()
        observer.wait()
        raise
    return observer


@contextmanager
def _registration(root, browsers):
    if not os.path.isabs(sys.executable) or not os.path.samefile(sys.executable, "/proc/self/exe"):
        raise ValueError("cannot relaunch the agent-box Python interpreter")
    directory = paths.agy_config_dir(root)
    if root.is_symlink():
        raise ValueError(f"redirected Antigravity profile {root}")
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    folder = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    def verify(lock):
        if (not os.path.samestat(os.fstat(folder), directory.lstat())
                or not os.path.samestat(os.fstat(lock), (directory / LOCK).lstat())):
            raise ValueError(f"Antigravity configuration changed during launch: {directory}")

    observer = None
    try:
        with _session_lock(folder, create=True) as lock:
            fcntl.flock(folder, fcntl.LOCK_EX)
            verify(lock)
            retiring = idle(lock)
            fcntl.flock(lock, fcntl.LOCK_SH)
            try:
                try:
                    report = _reconcile(_registry(folder), browsers, retiring)
                except (AgentBoxError, OSError, ValueError) as exc:
                    raise AgentBoxError(_display(exc, folder, directory)) from exc
                observer = _start_observer(folder, lock, browsers)
                verify(lock)
                # Even if the observer dies, maintenance must wait for this
                # provider before removing its published registry entries.
                os.set_inheritable(lock, True)
                fcntl.flock(folder, fcntl.LOCK_UN)
                yield [_display(line, folder, directory) for line in report]
            finally:
                if observer is not None:
                    observer.kill()
                    observer.wait()
                fcntl.flock(lock, fcntl.LOCK_UN)
                with suppress(AgentBoxError, OSError, ValueError):
                    _retire(folder)
    finally:
        os.close(folder)


def start(options_json, argv):
    from .runtime import warn
    try:
        browsers = json.loads(options_json)["browsers"]
        with ExitStack() as stack:
            try:
                report = stack.enter_context(_registration(paths.CONTAINER_AGY_ROOT, browsers))
            except (AgentBoxError, OSError, ValueError) as exc:
                warn(f"Antigravity browser unavailable: {exc}")
            else:
                for notice in report:
                    warn(notice)
            host_k3s.register_provider(argv)
            os.execvp(argv[0], argv)
    except (OSError, ValueError, KeyError, TypeError, AgentBoxError) as exc:
        raise SystemExit(f"agent-box: cannot start Antigravity: {exc}") from None
