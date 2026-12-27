
"""Keep Antigravity's shared MCP registrations scoped to a provider PID."""
from contextlib import ExitStack, contextmanager, suppress
from functools import partial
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
import time

from . import agy, agy_settings, browser, browser_client, host_k3s, notify, paths, personal_browser, pidfd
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


def matches_server(entry, name):
    """Recognize recorded client format even when the client can no longer run."""
    return (name in server_names() and isinstance(entry, dict) and entry.keys() == {"command", "args", "disabled"}
            and entry["disabled"] is False and isinstance(entry["args"], list)
            and owned_client([entry["command"], *entry["args"]], "--agy-client", name))


def _usable_interpreter(path):
    try:
        return (os.path.isabs(path) and os.access(path, os.X_OK)
                and os.path.samefile(path, "/proc/self/exe"))
    except (OSError, ValueError):
        return False


def server_conflict(entry, name, path):
    preserved = f"Antigravity: preserved existing {name} in {path}. Cannot register this browser."
    if not matches_server(entry, name):
        return preserved
    if entry["args"][3].partition("\n")[2] != CLIENT:
        return f"{preserved} The embedded client differs from the current agent-box browser client."
    interpreter = entry["command"]
    # A process-specific alias can resolve to Python here and to agy at exec.
    if (interpreter not in (sys.executable, os.path.realpath(sys.executable))
            or not _usable_interpreter(interpreter)):
        return f"{preserved} The command does not resolve to the current agent-box Python interpreter."
    return None


def pending_registration(path):
    return path.with_name(f".agent-box-{path.name}.pending")


def _server_definitions(value, path, key):
    if not isinstance(value, dict) or any(not matches_server(entry, name) for name, entry in value.items()):
        raise AgentBoxError(f"Invalid {key} in {path}: expected recorded Antigravity browser entries")
    return value


def _read_registry(path, *, settle):
    data, original, info = agy_settings.read_mcp_registry(path)
    if not isinstance(data.get("mcpServers", {}), dict):
        raise ValueError(f"Invalid mcpServers in {path}: expected named objects")
    ownership = agy_settings._ownership(pending_registration(path), path, original,
                                        validate=_server_definitions, empty={}, settle=settle,
                                        unchanged=partial(_unchanged, data.get("mcpServers", {})))
    return data, original, info, ownership


def _unchanged(servers, recorded):
    # Python equates JSON false and zero. Require the native client types
    # before comparing against the exact recorded definition.
    return {name: entry for name, entry in recorded.items()
            if matches_server(servers.get(name), name) and servers[name] == entry}


def recovery_registry(root):
    """Keep user entries in the recovery policy, including matching browser clients."""
    path = paths.agy_mcp_path(root)
    with agy_settings._locked(root, path, create=False) as locked:
        if not locked:
            return {}
        data, _, _, (recorded, _, _) = _read_registry(path, settle=False)
        servers = data.pop("mcpServers", {})
        for name in _unchanged(servers, recorded):
            del servers[name]
        if servers:
            data["mcpServers"] = servers
        return data


def reconcile_servers(root, names, retiring, *, check=False):
    path = paths.agy_mcp_path(root)
    with agy_settings._locked(root, path, create=False) as locked:
        return _reconcile(path, names, retiring, check=check) if locked else []


def _reconcile(path, names, retiring, *, check=False):
    marker = pending_registration(path)
    if not names and not agy_settings._receipt_exists(marker):
        return []
    data, original, info, ownership = _read_registry(path, settle=not check)
    servers = data.get("mcpServers", {}).copy()
    added = _unchanged(servers, ownership[0])
    if retiring:
        for name in added:
            del servers[name]
        added.clear()
    report = []
    for name in server_names():
        if name in names:
            if name not in servers:
                servers[name] = added[name] = server_entry(name)
            elif problem := server_conflict(servers[name], name, path):
                report.append(problem)
    if check:
        return report
    changed = servers != data.get("mcpServers", {})
    if changed:
        data["mcpServers"] = servers
    agy_settings._publish(path, data, changed, original, info, marker, ownership, added,
                          validate=_server_definitions, temporary=True)
    if retiring and changed and not names:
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


def _finish_registration(folder):
    from .runtime import retry_shared_change, warn
    pinned = _registry(folder).parent
    try:
        # A sibling can join during the wait. Recheck idleness under the folder lock each time.
        retry_shared_change(_retire, folder, pinned=pinned)
    except (AgentBoxError, OSError, ValueError) as exc:
        warn(f"Antigravity browser cleanup pending: {_display(exc, folder, os.readlink(pinned))}")


def cleanup(root, *, report=None, retry=False):
    from .runtime import retry_shared_change

    directory = paths.agy_config_dir(root)
    path = paths.agy_mcp_path(root)
    marker = pending_registration(path)
    try:
        if not agy_settings._receipt_exists(marker):
            return []
        agy_settings._check_directory(root, path)
        folder = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    except FileNotFoundError:
        return []
    except AgentBoxError as exc:
        return [f"Antigravity browser cleanup pending at {marker}. {exc}"]
    except OSError as exc:
        return [f"Antigravity: preserved {path} ({exc})"]

    def retire():
        agy_settings._check_directory(root, path)
        if not os.path.samestat(os.fstat(folder), directory.lstat()):
            raise ValueError("the configuration directory changed")
        return _retire(folder)

    try:
        lines = retry_shared_change(retire, retry=retry, pinned=_registry(folder).parent)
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


def command(argv, browsers, *, container=False, settings=None, remote=False):
    if agy.invocation(argv[1:]).info:
        return argv
    options = {"browsers": browsers}
    if settings:
        if remote:
            # Remote Control preflight must still see only user-specified --settings.
            options["settings"] = settings
        else:
            argv = [argv[0], "--settings", settings, *argv[1:]]
    if not browsers and "settings" not in options:
        return argv
    from . import runtime
    return [*runtime.helper(container), "_agy-start", json.dumps(options), *argv]


def split_command(argv):
    from . import runtime
    for container in (True, False):
        args = runtime.helper_arguments(argv, container=container)
        if len(args) >= 3 and args[0] == "_agy-start":
            return argv[:len(argv) - len(args) + 2], args[2:]
    return [], argv


def _serve(pid, life, server, browsers):
    children = []
    env = {key: value for key, value in os.environ.items() if key not in notify.PRIVATE_KEYS}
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
        deadline = time.monotonic() + browser.SHUTDOWN_TIMEOUT
        for child in children:
            try:
                child.wait(timeout=max(0, deadline - time.monotonic()))
            except subprocess.TimeoutExpired:
                with suppress(ProcessLookupError):
                    child.kill()
        for child in children:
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
            _finish_registration(folder)
        finally:
            os.close(folder)


def _start_observer(folder, lock, browsers):
    from . import runtime
    from .external_launch import BASELINE_ENV, auth_name

    env = {key: value for key, value in os.environ.items()
           if key != BASELINE_ENV and not auth_name(key, include_agy=True)}
    observer = subprocess.Popen([*runtime.helper(), "_agy-watch"], stdin=subprocess.PIPE,
                                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                start_new_session=True, pass_fds=(folder, lock), env=env)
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
    if not browsers:
        yield []
        return
    from .agent_profiles import warn_preserved_edits
    from .runtime import retry_shared_change
    if not _usable_interpreter(sys.executable):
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
            warn_preserved_edits(folder, directory)
            retiring = idle(lock)
            fcntl.flock(lock, fcntl.LOCK_SH)
            try:
                try:
                    path = _registry(folder)
                    report = retry_shared_change(_reconcile, path, browsers, retiring, pinned=path.parent)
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
                _finish_registration(folder)
    finally:
        os.close(folder)


def start(options_json, argv):
    from .runtime import warn
    try:
        options = json.loads(options_json)
        browsers = options["browsers"]
        if settings := options.get("settings"):
            argv = [argv[0], "--settings", settings, *argv[1:]]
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
