"""Host-owned Herdr Desktop program entries and per-terminal launch policy."""
from __future__ import annotations

from contextlib import ExitStack, chdir, contextmanager, nullcontext, suppress
from contextvars import ContextVar
import base64
import copy
from functools import wraps
import fcntl
import hashlib
import json
import os
import re
import stat
import shlex
import shutil
import socket
import subprocess
import sys
import time
import unicodedata
from pathlib import Path

from .atomicio import atomic_write_json, parse_shared_json, read_shared_file, write_shared_json
from .errors import AgentBoxError, HerdrApplyError, HerdrStateUnavailable, SharedFileConflict, WorkspaceAppeared
from . import agy, mcode, paths
from .mounts import shielded_read_only
from .sessions import DESKTOP_RECOVERY_AGENTS, SESSION_MARKERS, desktop_session, discard_status, exit_status, recorder_active, request_pane_stop


CORE_ENV = frozenset({"OSC7577_TOKEN", "HC_TERMINAL_ID", "HC_TERMINAL_SOCKET", "HC_SOCKET", "HC_SESSION", "HC_SCOPE"})


_publisher = ContextVar("herdr_publisher", default=None)
_registration_deferred = ContextVar("herdr_registration_deferred", default=False)


def core_env():
    private = _publisher.get()
    return os.environ if private is None else private


@contextmanager
def publisher_environment():
    """Only the host publisher keeps Core coordinates and its per-PTY signing token."""
    saved = {key: os.environ.pop(key) for key in CORE_ENV if key in os.environ}
    token = _publisher.set(saved)
    deferred = _registration_deferred.set(False)
    try:
        yield
    finally:
        _registration_deferred.reset(deferred)
        _publisher.reset(token)
        os.environ.update(saved)


def host_publisher(function):
    @wraps(function)
    def run():
        if not CORE_ENV.isdisjoint(os.environ):
            with publisher_environment():
                return function()
        return function()
    return run


def registration_deferred():
    return _registration_deferred.get()


def defer_registration():
    if _publisher.get() is not None:
        _registration_deferred.set(True)


def user_processes(executables, proc):
    with suppress(OSError):
        for process in proc.iterdir():
            if not process.name.isdecimal():
                continue
            with suppress(OSError):
                if (process.stat().st_uid == os.getuid()
                        and (process / "exe").readlink().name.removesuffix(" (deleted)") in executables):
                    yield process


def running_core_sockets(proc=Path("/proc")):
    """Find pathname listeners from cores started with a separate environment."""
    for process in user_processes({"hc", "herdr-core"}, proc):
        with suppress(OSError):
            sockets = set()
            for fd in (process / "fd").iterdir():
                with suppress(OSError):
                    if match := re.fullmatch(r"socket:\[(\d+)\]", os.readlink(fd)):
                        sockets.add(match[1])
            for line in os.fsdecode((process / "net/unix").read_bytes()).splitlines():
                fields = line.split(maxsplit=7)
                if len(fields) == 8 and fields[3] == "00010000" and fields[6] in sockets:
                    endpoint = Path(fields[7])
                    if not fields[7].startswith("@"):
                        yield endpoint if endpoint.is_absolute() else (process / "cwd").readlink() / endpoint


def running_app_directories(proc=Path("/proc"), *, host_only=False):
    """A separate desktop login can select a registry the current shell cannot see."""
    for process in user_processes({"herdr-app"}, proc):
        with suppress(OSError):
            if host_only and not os.path.samestat((proc / "self/ns/mnt").stat(), (process / "ns/mnt").stat()):
                continue
            environ = {}
            for entry in (process / "environ").read_bytes().split(b"\0"):
                key, _, value = entry.partition(b"=")
                if key in {b"HERDR_APP_HOME", b"XDG_CONFIG_HOME"} and value:
                    environ[os.fsdecode(key)] = os.fsdecode(value)
            directory = paths.herdr_app_dir(environ)
            yield directory if directory.is_absolute() else (process / "cwd").readlink() / directory


def core_sockets():
    import tomllib
    environment = core_env()
    sockets = {path for name in ("HC_TERMINAL_SOCKET", "HC_SOCKET")
               if (path := Path(environment.get(name, ""))).is_absolute()}
    for directory in paths.herdr_core_config_dirs():
        with suppress(AgentBoxError, OSError, ValueError):
            contents, _ = read_shared_file(directory / "config.toml", allow_link=True)
            if contents:
                socket = tomllib.loads(contents.decode("utf-8")).get("socket")
                if isinstance(socket, str) and (endpoint := Path(socket)).is_absolute():
                    sockets.add(endpoint)
    return sockets.union(running_core_sockets())


def host_mount_boundaries():
    from glob import escape
    endpoints = core_sockets()
    for endpoint in tuple(endpoints):
        with suppress(OSError, RuntimeError):
            endpoints.add(endpoint.resolve())
    directories = {*running_app_directories(), paths.herdr_app_dir(),
                   paths.default_herdr_app_dir(), paths.HOST_HOME / ".config/herdr-app"}
    # A bind of a parent would otherwise give a running box newly created sockets.
    protected = paths.herdr_core_dirs()
    for directory in directories:
        if directory.is_absolute():
            try:
                directory.lstat()
            except FileNotFoundError:
                continue
            except OSError:
                pass
            protected.add(directory)
    for endpoint in endpoints:
        if endpoint.name:
            protected.update((endpoint, endpoint.with_suffix(".holder.sock")))
            protected.update(endpoint.parent.glob(escape(endpoint.stem) + ".holder.*.sock"))
    return protected, (paths.CONTAINER_HERDR_IPC, paths.CONTAINER_HERDR_TMUX)


def _programs():
    from .config import AGENT_LABELS
    icons = {"claude": "claude", "codex": "codex", "agy": "antigravity"}
    for provider, label in AGENT_LABELS.items():
        if provider not in DESKTOP_RECOVERY_AGENTS:
            continue
        for mode in ("host", "box"):
            yield f"agent-box-{provider}-{mode}", {
                "agent-box-owned": True,
                "name": f"{label} · agent-box ({mode})",
                "icon": f"icons/{icons.get(provider, 'agent')}.svg",
                "run": ["agent-box", *(["--host"] if mode == "host" else []), provider],
            }


def reconcile(enabled: bool, *, app_dir=None, removing=False, cleanup_errors=None) -> list[str]:
    try:
        path = paths.herdr_programs(app_dir)
    except AgentBoxError as exc:
        if enabled:
            raise
        if cleanup_errors is not None:
            cleanup_errors.append(str(exc))
        elif removing:
            return [str(exc)]
        return []
    original = b""
    try:
        original, original_stat = read_shared_file(path)
        if original is None and not enabled:
            return []
        data = {} if original is None else parse_shared_json(original)
        if not isinstance(data, dict) or not isinstance(data.get("programs", {}), dict):
            raise ValueError("expected a JSON object with a programs object")
    except SharedFileConflict:
        raise
    except (AgentBoxError, OSError, ValueError) as exc:
        message = f"Herdr Desktop: preserved {path} ({exc})"
        if enabled:
            raise AgentBoxError(message) from exc
        if cleanup_errors is not None:
            cleanup_errors.append(message)
        elif removing or b"agent-box-" in original:
            return [message + "; repair the file and run agent-box config apply to finish cleanup"]
        return []
    programs = data.setdefault("programs", {})
    changed = False
    report = []
    for base, entry in _programs():
        # A user may own any key or customize the icon of a working launch.
        keys = [key for key in programs if key == base or re.fullmatch(re.escape(base) + r"-[1-9][0-9]*", key)]
        available = False
        for key in keys:
            value = programs[key]
            if isinstance(value, dict) and value.get("agent-box-owned") is True and value == entry:
                available = True
                if not enabled:
                    del programs[key]
                    changed = True
            else:
                if isinstance(value, dict) and value.get("run") == entry["run"]:
                    available = True
                if enabled or isinstance(value, dict) and value.get("agent-box-owned") is True:
                    report.append(f"Herdr Desktop: preserved customized or conflicting entry {key} in {path}")
        if enabled and not available:
            key = base
            suffix = 1
            while key in programs:
                suffix += 1
                key = f"{base}-{suffix}"
            programs[key] = entry
            changed = True
    if changed:
        try:
            write_shared_json(path, data, original, original_stat)
        except SharedFileConflict:
            raise
        except (AgentBoxError, OSError) as exc:
            if cleanup_errors is None:
                raise
            cleanup_errors.append(f"Herdr Desktop: preserved {path} ({exc})")
        else:
            report.append(f"updated Herdr Desktop launch entries in {path}")
    return report


def terminal(enabled, *, on_unavailable=None):
    """Identify a top-level Core terminal without connecting to its control plane."""
    if not enabled or any(os.environ.get(name) for name in (
            "AGENT_BOX_RUNTIME_CONFIG", *SESSION_MARKERS.values(), "TMUX")):
        return False
    if not re.fullmatch(r"t[1-9][0-9bcdfghjkmnpqrstvwxyz]*", core_env().get("HC_TERMINAL_ID", "")):
        return False
    socket = Path(core_env().get("HC_TERMINAL_SOCKET", ""))
    if not socket.is_absolute():
        return False
    with suppress(OSError):
        if socket.is_socket():
            return True
    if on_unavailable is not None and owns_terminal(os.getpid()):
        on_unavailable()
    return False


def launcher_arguments(host, workspace, args):
    return [*(["--host"] if host else []), *(["--workspace", workspace] if workspace else []), *args]


def launcher_command(host, workspace, *args):
    return shlex.join(["agent-box", *launcher_arguments(host, workspace, args)])


def launcher_hint(host, workspace, *args):
    try:
        paths.public_launcher()
    except AgentBoxError:
        return "the same launcher followed by " + shlex.join(launcher_arguments(host, workspace, args))
    return launcher_command(host, workspace, *args)


def startup_diagnostic(host, workspace, agent, api_provider):
    if api_provider is None:
        external = launcher_hint(host, workspace, "--no-tmux", "ext", "NAME", agent)
        return ("To see the failure directly, add --no-tmux before the provider in the original command. "
                f"For an external launch, use {external} with the original API name in place of NAME.")
    selector = ("ext", api_provider, agent) if api_provider else (agent,)
    command = launcher_hint(host, workspace, "--no-tmux", *selector)
    return f"Run {command} with the original launch options to see the failure directly."


RESUME_SELECTOR = {"codex": "resume", "claude": "--resume", "mcode": "--session", "agy": "--conversation"}


MCODE_ACCOUNT_ENV = (mcode.DATA_ENV, "MAVIS_DATA_DIR", "MINIMAX_PROFILE")


def mcode_picker(environment, mounts=(), options=None):
    """Manual recovery carries the account and explicit restrictions, never new grants."""
    from . import notify
    record = mcode_selection(environment, mounts)
    if options:
        overrides = dict(options.env)
        cleared = [name for name in MCODE_ACCOUNT_ENV if overrides.get(name) == ""
                   and not (name == mcode.DATA_ENV and "mcode_directory" in record)]
        if cleared:
            record["mcode_cleared"] = cleared
        withdrawn = [name for name, value in options.overrides.items() if value is False]
        if not options.kvm:
            withdrawn.append("kvm")
        if options.publish == []:
            withdrawn.append("publish")
        if options.host_ports == []:
            withdrawn.append("host-ports")
        if options.network == "default":
            record["mcode_default_network"] = True
        off = notify.NOTIFY_OFF_ENV
        if environment.get(off, os.environ.get(off)) and "notify" not in withdrawn:
            withdrawn.append("notify")
        if withdrawn:
            record["mcode_withdrawals"] = withdrawn
    return record


def mcode_selection(environment, mounts):
    """Keep only the selected account path and its explicit bind for manual instructions."""
    directory = environment.get(mcode.DATA_ENV)
    private = environment.get(mcode.PROFILE_DIR_ENV)
    if directory and directory != private:
        selected = {"mcode_directory": directory}
        # The CLI keys login by the alias. Both the alias and its target
        # may live on explicit mounts outside the worktree.
        if mounts:
            accounts = {Path(os.path.abspath(directory))}
            with suppress(OSError, RuntimeError):
                accounts.add(Path(directory).resolve())
            binds = [str(mount.path) + (":ro" if mount.read_only else "")
                     for mount in mounts if any(path.is_relative_to(mount.path) for path in accounts)]
            if binds:
                selected["mcode_mounts"] = binds
        return selected
    profile = Path(private).name if private else environment.get("MINIMAX_PROFILE")
    return {"mcode_picker_profile": profile} if profile and profile != "default" else {}


def resume_hint(host, workspace, agent, record):
    if agent == "agy":
        return launcher_hint(host, workspace, agent, "conversations", "list")
    flags, selection = [], []
    if agent == "mcode":
        from .launch_options import FLAGS
        cleared = record.get("mcode_cleared", [])
        if not isinstance(cleared, list) or any(name not in MCODE_ACCOUNT_ENV for name in cleared):
            raise AgentBoxError("Invalid MiniMax account overrides")
        for name in cleared:
            flags.extend(["--env", name + "="])
        if not host and record.get("mcode_default_network"):
            flags.extend(["--network", "default"])
        withdrawals = record.get("mcode_withdrawals", [])
        if not isinstance(withdrawals, list):
            raise AgentBoxError("Invalid MiniMax access restrictions")
        for name in withdrawals:
            flag = f"--no-{name}"
            if flag not in FLAGS or (host and FLAGS[flag][0].container):
                raise AgentBoxError("Invalid MiniMax access restriction")
            flags.append(flag)
        profile = record.get("mcode_profile") or record.get("mcode_picker_profile")
        if profile:
            mcode.check_profile(profile)
            selection = ["--profile", profile]
        if "mcode_directory" in record:
            directory = record["mcode_directory"]
            mounts = record.get("mcode_mounts", [])
            if not isinstance(mounts, list) or any(
                    not isinstance(value, str) or not os.path.isabs(value)
                    or any(unicodedata.category(c) in {"Cc", "Cs"} for c in value)
                    for value in [directory, *mounts]):
                raise AgentBoxError("Invalid MiniMax account path")
            for mount in mounts:
                flags.extend(["--mount", mount])
            flags.extend(["--env", f"{mcode.DATA_ENV}={directory}"])
    return launcher_hint(host, workspace, *flags, agent, *selection, RESUME_SELECTOR[agent])


def manual_recovery_action(host, workspace, agent, api_provider="", *, record=None):
    if api_provider:
        command = launcher_hint(host, workspace, "ext", api_provider, agent)
        return f"start a new session with {command}"
    try:
        hint = resume_hint(host, workspace, agent, record or {})
    except AgentBoxError:
        return "repeat the original MiniMax account, mount and access restrictions with mcode --session"
    if agent == "agy":
        resume = launcher_hint(host, workspace, agent, RESUME_SELECTOR[agent], "ID")
        return f"run {hint} in the original account, then use {resume} with the original conversation ID"
    return f"use {hint} and select the original conversation"


def manual_recovery_error(host, workspace, agent, reason, *, record=None):
    action = manual_recovery_action(host, workspace, agent, record=_replacing.get() or record)
    return AgentBoxError(f"Herdr recovery: {reason}. In the original worktree and provider environment, "
                         f"{action}.")


def direct_notice(agent, host, api_provider="", workspace="", args=(), *, environment=None, mounts=(), options=None):
    record = {}
    if agent == "mcode":
        record = mcode_picker(environment or {}, mounts, options)
        record["mcode_profile"] = mcode.invocation(args).profile
    action = manual_recovery_action(host, workspace, agent, api_provider, record=record)
    if api_provider:
        return ("Herdr direct terminal: this external provider does not support cold recovery. "
                f"After process loss, {action}.")
    return f"Herdr direct terminal: after process loss, {action}"


def codex_args(command, *, env=None, cwd=None, probe_prefix=()):
    """Probe the actual executable; a running box may have different tools from the host."""
    from .host_k3s import probe_environment
    from .remote_control import options
    flags, _ = options(command)
    if "--no-daemon" in flags or any(arg.partition("=")[0] == "--remote" for arg in flags):
        return command
    try:
        result = subprocess.run([*probe_prefix, command[0], "--help"], env=probe_environment(env), cwd=cwd,
                                stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                stderr=subprocess.DEVNULL, timeout=5)
    except (OSError, subprocess.TimeoutExpired):
        return command
    if result.returncode == 0 and re.search(rb"(?m)^\s+--no-daemon(?:\s|$)", result.stdout):
        return [command[0], "--no-daemon", *command[1:]]
    return command


_replacing = ContextVar("herdr_replacing", default=None)

RUN_ENV = "AGENT_BOX_HERDR_RUN"
AGY_EXECUTABLE_ENV = "AGENT_BOX_HERDR_AGY_EXECUTABLE"
BOX_HOOK_ENV = "AGENT_BOX_HERDR_BOX_HOOK"
ROOT_PID_ENV = "AGENT_BOX_HERDR_PROVIDER_PID"
HELPERS_ENV = "AGENT_BOX_HERDR_HELPERS"
HOST_ADMISSION_ENV = "AGENT_BOX_HERDR_HOST_ADMISSION"
IDENTITY_ENV = {RUN_ENV, BOX_HOOK_ENV, ROOT_PID_ENV}
PRIVATE_ENV = CORE_ENV | IDENTITY_ENV | {HELPERS_ENV, HOST_ADMISSION_ENV, AGY_EXECUTABLE_ENV}
TOKEN = "OSC7577_TOKEN"
IDENTITY_HOOK_AGENTS = frozenset({"claude", "codex", "agy"})
IDENTITY_COMMAND = (
    'if test "${AGENT_BOX_HERDR_BOX_HOOK:-}" = 1; then '
    f'exec /usr/bin/python3 -I -S {shlex.quote(str(paths.CONTAINER_LAUNCHER))} _herdr-identity; '
    'else exec agent-box _herdr-identity; fi'
)
HOOK = 'test -z "${AGENT_BOX_HERDR_RUN:-}" || ' + IDENTITY_COMMAND
EVENTS = ("SessionStart", "UserPromptSubmit")
AGY_EVENTS = ("SessionStart", "PreInvocation")


def reconcile_identity_hooks(settings, enabled, path, report):
    from .claude_settings import uses_command, _install_hook_entries
    hooks = settings.get("hooks", {})
    if not isinstance(hooks, dict):
        raise ValueError("hooks must be a JSON object")
    original = {"type": "command", "command": HOOK}
    changed = False
    for event in EVENTS:
        groups = hooks.get(event, [])
        if not isinstance(groups, list):
            raise ValueError(f"hooks.{event} must be a list")
        if any(not isinstance(group, dict) or not isinstance(group.get("hooks"), list)
               or any(not isinstance(handler, dict) for handler in group["hooks"]) for group in groups):
            raise ValueError(f"hooks.{event} must contain groups with lists of hook objects")
        present = False
        kept = []
        for group in groups:
            if not uses_command(group, HOOK):
                kept.append(group)
                continue
            present = True
            handlers = group["hooks"]
            owned_group = group.keys() == {"hooks"}
            if not owned_group or any(h != original and uses_command({"hooks": [h]}, HOOK) for h in handlers):
                if report is not None:
                    report.append(f"Herdr Desktop: preserved customized {event} hook in {path}")
            if enabled or not owned_group:
                kept.append(group)
            else:
                remaining = [h for h in handlers if h != original]
                if remaining:
                    kept.append({"hooks": remaining})
        if enabled and not present:
            changed |= _install_hook_entries(settings, [(event, {"hooks": [original.copy()]})])
        elif groups != kept:
            changed = True
            if kept:
                hooks[event] = kept
            else:
                del hooks[event]
    if not enabled and changed and not hooks:
        settings.pop("hooks")
    return changed


def blocked_hook_entry(entry):
    if entry is None or stat.S_ISREG(entry.st_mode):
        return None
    return [entry.st_dev, entry.st_ino, entry.st_mode, entry.st_mtime_ns, entry.st_ctime_ns]


def reconcile_codex_hooks(enabled, codex_home, *, cleanup_errors=None):
    from .claude_settings import reconcile_hook_entries
    path = codex_home / "hooks.json"
    report = []
    try:
        snapshot = read_shared_file(path, preserve_special=True)
        blocked = blocked_hook_entry(snapshot[1])
        if blocked is not None:
            message = f"Herdr Desktop: preserved non-regular hook file {path}"
            if cleanup_errors is not None:
                cleanup_errors.append(message)
            return ([message] if enabled else []), blocked
        if reconcile_hook_entries(path, {}, [], shared=True, herdr_desktop=enabled, report=report, snapshot=snapshot):
            report.append(f"updated Herdr session identity hooks in {path}")
    except SharedFileConflict:
        raise
    except (AgentBoxError, OSError, ValueError) as exc:
        if enabled:
            raise AgentBoxError(f"Herdr Desktop: preserved {path} ({exc})") from exc
        message = f"Herdr Desktop: preserved {path} ({exc})"
        if cleanup_errors is None:
            report.append(message + "; repair the file and retry to finish cleanup")
        else:
            cleanup_errors.append(message)
    return report, None


def reconcile_agy_hooks(enabled, root, *, cleanup_errors=None):
    from . import agy_settings
    path = paths.agy_hooks_path(root)
    report = []
    try:
        if agy_settings.reconcile_hooks(root, herdr_desktop=enabled, report=report):
            report.append(f"updated Herdr session identity hooks in {path}")
    except (AgentBoxError, OSError, ValueError) as exc:
        message = f"Herdr Desktop: preserved {path} ({exc})"
        if cleanup_errors is None and isinstance(exc, SharedFileConflict):
            raise
        if cleanup_errors is not None and (enabled or isinstance(exc, SharedFileConflict)
                                           or os.path.lexists(paths.agy_hooks_marker_path(root))):
            cleanup_errors.append(message)
        else:
            report.append(message)
    return report


def identity_path(agent, key, *, directory=None):
    if agent not in DESKTOP_RECOVERY_AGENTS or not re.fullmatch(r"[0-9a-f]{32}", key):
        raise AgentBoxError("Invalid Herdr session reference")
    return (directory or private_root()) / (key + ".identity")


def conversation(value, agent):
    if agent == "mcode":
        return isinstance(value, str) and re.fullmatch(r"mvs_[a-f0-9]{32}", value) is not None
    return isinstance(value, str) and re.fullmatch(
        r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", value) is not None


def mcode_selector(args):
    # A confirmed root ID replaces the original selector. Replaying
    # --continue could open a newer sibling in the same profile.
    if len(args) == 2 and args[0] == "--resume":
        return conversation(args[1], "mcode")
    if len(args) != 1:
        return False
    if args[0] in {"--session", "--continue", "-c"}:
        return True
    option, _, value = args[0].partition("=")
    return option in {"--session", "--resume"} and conversation(value, "mcode")


def agy_selector(args):
    selectors = {"--conversation", "--resume", "-r"}
    if len(args) == 2:
        return args[0] in selectors and conversation(args[1], "agy")
    if len(args) != 1:
        return False
    if args[0] in {"-c", "--continue"}:
        return True
    option, _, value = args[0].partition("=")
    return option in selectors and conversation(value, "agy")


def identity_bytes(session, policy):
    return (session + ("\n" + policy if policy else "")).encode("ascii")


def process_stamp(pid):
    from .channel import _pid_start_ticks
    start = _pid_start_ticks(pid)
    return f"\n@{pid}/{start}".encode("ascii") if start else b""


def process_gone(stamp):
    # A missing or inaccessible procfs cannot establish that a provider exited.
    match = re.fullmatch(r"([1-9][0-9]*)/([0-9]+)", stamp)
    if not match or not Path("/proc/self/stat").is_file():
        return False
    try:
        fields = Path(f"/proc/{match[1]}/stat").read_bytes().rsplit(b")", 1)[1].split()
        return fields[0] == b"Z" or fields[19] != match[2].encode()
    except (FileNotFoundError, ProcessLookupError):
        return True
    except (OSError, IndexError):
        return False


def original_exited(stamp, container=None):
    if not stamp:
        return False
    if not container:
        return process_gone(stamp)
    result = subprocess.run(["podman", "exec", container, "/usr/bin/python3", "-I", "-S", str(paths.CONTAINER_LAUNCHER),
                             "_herdr-process", stamp], capture_output=True, timeout=5)
    return result.returncode == 0 and result.stdout == b"gone\n"


def confirmed_identity(agent, session, cwd, environment=None):
    if agent == "claude":
        return identity_bytes(session, None)
    environment = os.environ if environment is None else environment
    if agent == "mcode":
        from .mcode_account import recovery_policy
        try:
            policy = recovery_policy(cwd, environment, session, report_contention=True)
        except (SharedFileConflict, BlockingIOError):
            # Only a known concurrent edit or database lock permits another
            # root event to complete verification. A mismatch is permanent.
            return None
    else:
        policy = provider_settings(agent, cwd, environment, confirmed=True)
    return identity_bytes(session, policy) if policy else b"!"


def root_hook(agent, expected, parent):
    # Native hooks exec our command directly. In the npm distribution the
    # Codex JS launcher waits for a native child that owns the actual hooks.
    if expected <= 1:
        return False
    if parent == expected:
        return True
    if agent != "codex" or not sys.platform.startswith("linux"):
        return False
    native = Path(f"/proc/{parent}")
    if ((native / "comm").read_text().strip() != "codex"
            or int((native / "stat").read_bytes().rsplit(b")", 1)[1].split()[1]) != expected):
        return False
    launcher = Path(f"/proc/{expected}")
    argv = (launcher / "cmdline").read_bytes().split(b"\0")
    return ((launcher / "exe").resolve().name == "node" and len(argv) > 1
            and Path(os.fsdecode(argv[1])).resolve().name == "codex.js")


def identity_hook():
    marker = os.environ.get(RUN_ENV, "").split("/")
    if marker[0] == "agy":
        print("{}", flush=True)
    if len(marker) != 2:
        return
    try:
        if (marker[0] not in IDENTITY_HOOK_AGENTS
                or not root_hook(marker[0], int(os.environ.get(ROOT_PID_ENV, "0")), os.getppid())):
            return
        raw = sys.stdin.buffer.read(1024 * 1024 + 1)
        if len(raw) > 1024 * 1024:
            return
        event = json.loads(raw)
        if marker[0] == "agy":
            session = event.get("conversationId")
            if (event.get("hookEventName") not in AGY_EVENTS
                    or event.get("rootConversationId", session) != session):
                return
        else:
            session = event.get("session_id")
            if event.get("hook_event_name") not in EVENTS or event.get("agent_id"):
                return
        if not conversation(session, marker[0]):
            return
        save_conversation(marker, session)
    except (OSError, ValueError, AttributeError, AgentBoxError):
        return


def save_conversation(marker, session):
    from . import runtime
    try:
        path = identity_path(*marker)
        if runtime.inside_box():
            from .herdr_identity import report
            report(marker[1], session)
            return
        fd = os.open(path, os.O_RDWR | os.O_NONBLOCK | os.O_NOFOLLOW)
        with os.fdopen(fd, "rb+", buffering=0) as stream:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_nlink != 1:
                return
            fcntl.flock(fd, fcntl.LOCK_EX)
            previous = stream.read(256)
            if previous.partition(b"\n")[0] == session.encode():
                stamp = process_stamp(os.getppid())
                if not stamp or previous.endswith(stamp) or previous.count(b"\n@") >= 2:
                    return
                value = previous + stamp
            elif previous and previous != b"?" + session.encode():
                value = b"!"
            else:
                record = json.loads((private_root() / marker[1]).read_bytes())
                binding = confirmed_identity(marker[0], session, Path(record["cwd"]))
                value = b"?" + session.encode() if binding is None else binding + process_stamp(os.getppid())
            if value != previous:
                stream.seek(0)
                stream.write(value)
                stream.truncate()
    except (OSError, ValueError, AttributeError, AgentBoxError):
        return


def admitted_access(config):
    # Inherited creation flags decide what a new box will expose, including
    # snapshots whose paths are identical whether credentials are present or not.
    values = [config.credentials.to_dict(), config.box.k3s.to_dict(), config.box.network.to_dict(), config.box.podman.to_dict()]
    return hashlib.sha256(json.dumps(values, sort_keys=True).encode()).hexdigest()


def allows_telegram_claim():
    previous = _replacing.get()
    return previous is None or bool(previous["telegram"])


def telegram_binding(enabled, environment):
    """Pin the effective bot for a box that actually obtained the channel."""
    from . import channel
    if not enabled:
        return None
    if "TELEGRAM_BOT_TOKEN" in environment:
        token = environment["TELEGRAM_BOT_TOKEN"]
        return hashlib.sha256(token.encode()).hexdigest() if token else "unverified"
    home = paths.env_path("CLAUDE_CONFIG_DIR", channel.CLAUDE_HOME, environment)
    if home != channel.CLAUDE_HOME:
        return "unverified"
    try:
        return hashlib.sha256((home / channel.CHANNEL_STATE / ".env").read_bytes()).hexdigest()
    except OSError:
        return "unverified"


def check_admitted_access(config):
    previous = _replacing.get()
    if previous and admitted_access(config) != previous["admitted_access"]:
        raise manual_recovery_error(previous["host"], previous["root"], previous["agent"],
                                    "workspace credential access or sidecar settings changed")


def box_creation_policy(spec):
    from . import runtime
    policy = spec.creation_config._box_policy if spec.admitted_id else runtime.workspace_box_policy(spec)
    # The publication ID binds a join to a keeper but changes on every cold replacement.
    return {key: value for key, value in policy.items() if key != "policy_id"}


def shared_policy(spec):
    return policy_digest(box_creation_policy(spec))


def validate_shape(spec):
    previous = _replacing.get()
    if not previous:
        return
    original = spec.admitted_id == previous["container"]
    expected = previous["box_shape"][0] if original else previous["recovery_config_hash"]
    proposed = spec.base_config_hash if original else spec.recovery_config_hash
    if (not proposed or proposed != expected or previous["box_shape"][1] != spec.extra_mounts_hash
            or previous["shared_policy"] != shared_policy(spec)):
        raise manual_recovery_error(False, previous["root"], previous["agent"], "original box settings differ")


private_root = paths.herdr_state_root


def policy(config):
    return policy_digest(config.to_dict())


def policy_digest(document):
    return hashlib.sha256(json.dumps(document, sort_keys=True).encode()).hexdigest()


def terminal_info(endpoint, address):
    """Use the running host socket. Starting a new Core during shutdown would undo a stop."""
    request = {"jsonrpc": "2.0", "id": 1, "method": "terminal.get", "params": {"terminal": address}}
    try:
        with socket.socket(socket.AF_UNIX) as client:
            client.settimeout(1)
            client.connect(endpoint)
            client.sendall(json.dumps(request).encode() + b"\n")
            with client.makefile("rb") as stream:
                reply = json.loads(stream.readline(256 * 1024))
        result = reply.get("result")
        return result if isinstance(result, dict) else {}
    except (OSError, ValueError, AttributeError):
        return {}


def owns_terminal(pid):
    """One POSIX session owns a controlling terminal; inherited Core variables can cross PTYs."""
    if type(pid) is not int or pid <= 0:
        return False
    try:
        source, target = sys.stdin.fileno(), sys.stdout.fileno()
        return (os.getsid(pid) == os.getsid(0) and os.tcgetpgrp(source) == os.getpgrp()
                and os.fstat(source).st_rdev == os.fstat(target).st_rdev)
    except (OSError, ValueError, OverflowError):
        return False


def isolated_box_launcher(container, package=None, *, search=None, dependencies=None, agent=None, bootstrap=None):
    """Use an isolated host package entry only when the admitted box cannot write it."""
    python_flags = ["-I", "-S"] if package is None else ["-B", "-I", "-S"]
    try:
        from . import runtime_bundle
        interpreter, prefix, exec_prefix = bootstrap or runtime_bundle.current_python()
        interpreter = interpreter.resolve()
        env_program = Path("/usr/bin/env").resolve()
        state_dir = paths.STATE_ROOT.resolve()
        config_dir = paths.CONFIG_ROOT.resolve()
        entry = (paths.HOST_LAUNCHER if package is None else package / "__main__.py").resolve()
        package = (paths.PACKAGE_ROOT if package is None else package).resolve()
        if not env_program.is_file() or not interpreter.is_file() or not entry.is_file() or not entry.is_relative_to(package):
            return None
        if search is None:
            search = os.environ.get("PATH", os.defpath)
        directories = [Path(item) for item in search.split(os.pathsep)]
        if any(not path.is_absolute() for path in directories):
            return None
        if any(os.environ.get(name) for name in ("LD_PRELOAD", "LD_AUDIT", "LD_LIBRARY_PATH")):
            return None
        writable = []
        read_only_binds = []
        for mount in container["Mounts"]:
            if mount["Type"] == "tmpfs":
                continue
            source = Path(mount["Source"])
            if not source.is_absolute():
                if mount["RW"] is False:
                    continue
                return None
            resolved_source = source.resolve()
            dest = mount.get("Destination")
            target = Path(dest) if isinstance(dest, str) and dest else None
            if mount["RW"] is False:
                if target is not None:
                    read_only_binds.append((target, resolved_source))
                continue
            writable.append((target, resolved_source))

        def exposed(path):
            return any((source.is_relative_to(path) or path.is_relative_to(source))
                       and not shielded_read_only(target, source, path, read_only_binds)
                       for target, source in writable)

        from .config import LAUNCH_AGENTS
        recovery_commands = {
            "agent-box", "podman", "tmux", "git", "sh", "bash", "env", "timeout",
            "python", "python3", "node", "npm", "ssh", "xdg-open", "xclip", "xsel", "wl-paste", "wl-copy",
        }
        if agent is None:
            recovery_commands.update(LAUNCH_AGENTS)
            recovery_commands.add("mcode-tools")
        else:
            recovery_commands.add(agent)
            if agent == "mcode":
                recovery_commands.add("mcode-tools")

        command_dirs = {path.resolve() for path in directories}
        code = {interpreter, env_program, prefix.resolve(), exec_prefix.resolve(),
                Path("/lib").resolve(), Path("/lib64").resolve(), Path("/etc"), *directories, *command_dirs}
        if any(path.is_symlink() and exposed(path.resolve()) for path in package.rglob("*")):
            return None
        for directory in command_dirs:
            if directory.is_dir():
                code.update(path.resolve() for path in directory.iterdir()
                            if path.name in recovery_commands and path.is_symlink())
        if exposed(package) or any(exposed(path) for path in code):
            return None
    except (KeyError, OSError, TypeError, ValueError, RuntimeError):
        return None
    if dependencies is not None:
        dependencies.update(path for path in code if not any(parent in code for parent in path.parents))
    # Core can restore from its startup environment after a shell selected
    # different agent-box and provider homes. Preserve explicit unset values too.
    homes = ("CODEX_HOME", "CLAUDE_CONFIG_DIR")
    if agent == "mcode":
        homes += ("MINIMAX_DATA_DIR", "MAVIS_DATA_DIR", "MINIMAX_PROFILE", "AGENT_BOX_AGENTS_DIR")
    unset = [f"--unset={name}" for name in homes if name not in os.environ]
    selected = [f"{name}={os.environ[name]}" for name in homes if name in os.environ]
    if agent == "mcode":
        # Core may have started outside the parent MiniMax session, or vice versa.
        if os.environ.get("__MAVIS_RUNTIME_MANAGED") == "1":
            selected.append("__MAVIS_RUNTIME_MANAGED=1")
        else:
            unset.append("--unset=__MAVIS_RUNTIME_MANAGED")
    return [str(env_program), *unset, "PATH=" + search, "AGENT_BOX_STATE_DIR=" + str(state_dir),
            "AGENT_BOX_CONFIG_DIR=" + str(config_dir), *selected,
            str(interpreter), *python_flags, str(entry)]


def box_runtime_package(container):
    """Accept identity only from the admitted, immutable copy of the current runtime."""
    from . import runtime
    package_target = paths.CONTAINER_LAUNCHER_ROOT / "agent_box"
    launcher_target = paths.CONTAINER_LAUNCHER
    required = {package_target, launcher_target}
    root = (paths.STATE_ROOT / "runtime/launcher").resolve()
    try:
        mounted = {}
        writable = []
        for mount in container["Mounts"]:
            target = Path(mount["Destination"])
            if target in required:
                if target in mounted or mount["Type"] != "bind" or mount["RW"] is not False:
                    return None
                mounted[target] = Path(mount["Source"]).resolve(strict=True)
            elif any(target.is_relative_to(path) or path.is_relative_to(target)
                     for path in (paths.CONTAINER_LAUNCHER_ROOT, launcher_target)):
                return None
            if mount["Type"] != "tmpfs" and mount["RW"] is not False:
                source = Path(mount["Source"])
                if not source.is_absolute():
                    return None
                writable.append(source.resolve())
        package = mounted[package_target]
        digest = package.parent.name
        if (package.parent.parent != root or package.name != "agent_box" or not re.fullmatch(r"[0-9a-f]{64}", digest)
                or mounted[launcher_target] != package / "container-launcher"
                or container["Config"]["Labels"][runtime.WORKSPACE_RUNTIME_LABEL] != digest):
            return None
        if any(source.is_relative_to(package.parent) or package.parent.is_relative_to(source) for source in writable):
            return None
        # The source digest does not include Python caches. A bundle is never
        # a valid source of cached bytecode or code reached through symlinks.
        if any(path.is_symlink() or path.suffix in {".pyc", ".pyo"} for path in package.rglob("*")):
            return None
        if runtime.runtime_bundle.identity(package) == digest:
            return package
    except (KeyError, OSError, TypeError, ValueError, AttributeError, RuntimeError):
        pass
    return None


def box_observer_launcher(container, package, *, dependencies=None, bootstrap=None):
    # Use the verified copy for watching when the host entry cannot be signed.
    podman = shutil.which("podman")
    if podman is None:
        return None
    search = str(Path(podman).parent) + os.pathsep + os.defpath
    return isolated_box_launcher(container, package, search=search, dependencies=dependencies, bootstrap=bootstrap)


def protected_launchers(mounts, box_package, *, previous_launcher=None, agent=None):
    """Copy verified code and reserve the external dependencies of any saved command."""
    from . import runtime_bundle
    bootstrap = runtime_bundle.recovery_python()
    if bootstrap is None:
        return None, None, []
    inventory = {"Mounts": mounts}
    dependencies = set()
    destination = paths.host_private_state() / "launcher"
    previous = None
    if previous_launcher:
        entry = Path(previous_launcher[-1]).resolve()
        if entry.name == "__main__.py" and entry.is_relative_to(destination.resolve()):
            previous = entry.parent
    for source in dict.fromkeys((previous, paths.PACKAGE_ROOT, box_package)):
        if source is None:
            continue
        launcher = isolated_box_launcher(inventory, source, dependencies=dependencies, agent=agent, bootstrap=bootstrap)
        observer = None if launcher or box_package is None else box_observer_launcher(
            inventory, source, dependencies=dependencies, bootstrap=bootstrap)
        if launcher or observer:
            bundle = runtime_bundle.prepare(source, destination)
            entry = str(bundle / "__main__.py")
            return ([*launcher[:-1], entry] if launcher else None,
                    [*observer[:-1], entry] if observer else None, sorted(map(str, dependencies)))
    return None, None, []


def terminal_created(*, on_unavailable=None):
    environment = core_env()
    unrelated = False
    for _ in range(2):
        info = terminal_info(environment["HC_TERMINAL_SOCKET"], environment["HC_TERMINAL_ID"])
        pid, created = info.get("pid"), info.get("created_ms")
        if type(pid) is int and pid > 0 and info.get("state") == "live":
            if not owns_terminal(pid):
                unrelated = True
            elif type(created) is int and created > 0:
                return created
        if info.get("reason"):
            unrelated = True
    if not unrelated and on_unavailable is not None:
        on_unavailable()
    return None


def activation_marker(codex_home, claude_home, *, app_dir=None):
    from . import runtime
    # Switching App profiles or provider homes needs a fresh set of registrations.
    profile = json.dumps(list(map(str, (app_dir or paths.herdr_app_dir(), codex_home, claude_home))))
    return runtime.CONFIG_ROOT / "herdr" / ("registration-" + hashlib.sha256(profile.encode()).hexdigest())


def registration_app_dir(codex_home, claude_home, *, discover_running=False):
    configured = paths.herdr_app_dir()
    if os.environ.get("HERDR_APP_HOME", "").strip():
        return configured
    if discover_running:
        running = set()
        for path in running_app_directories(host_only=True):
            with suppress(OSError, RuntimeError):
                running.add(path.resolve())
        if running:
            return next(iter(running)) if len(running) == 1 else configured
    known = remembered_registrations(codex_home, claude_home)
    return next(iter(known)) if len(known) == 1 else configured


def remembered_registrations(codex_home, claude_home, *, errors=None, require_provider_homes=False):
    root = activation_marker(codex_home, claude_home).parent
    known = {}
    try:
        markers = sorted(marker for marker in root.iterdir() if marker.name.startswith("registration-"))
    except FileNotFoundError:
        return known
    except OSError as exc:
        if errors is not None:
            errors.append(str(registration_problem(root, exc)))
        return known
    for marker in markers:
        try:
            state = registration_state(marker)
            if not isinstance(state, dict) or not isinstance(state.get("app_dir"), str):
                raise registration_problem(marker, "missing App profile directory")
            directory = Path(state["app_dir"])
            if not directory.is_absolute():
                raise registration_problem(marker, "expected an absolute App profile directory")
            if marker != activation_marker(codex_home, claude_home, app_dir=directory):
                if require_provider_homes:
                    raise HerdrApplyError(f"Herdr Desktop: cannot verify registration {marker} for the current "
                                          "provider homes. Rerun with the Codex and Claude homes used to register it.")
                continue
        except (HerdrApplyError, OSError, ValueError) as exc:
            if errors is not None:
                errors.append(str(exc))
        else:
            known[directory] = (marker, state)
    return known


def refresh_registrations(profiles, package, blocked_hooks, *, errors):
    """Advance each registration only after its own menu refresh succeeds."""
    report = []
    for directory, (marker, previous) in profiles.items():
        try:
            report.extend(reconcile(True, app_dir=directory))
            state = {"package": package, "codex_hooks": blocked_hooks, "app_dir": str(directory)}
            if previous != state:
                atomic_write_json(marker, state, 0o600)
        except SharedFileConflict:
            raise
        except (AgentBoxError, OSError, ValueError) as exc:
            errors.append(str(exc))
    return report


def remove_registrations(codex_home, claude_home, app_dir, *, cleanup_errors):
    """Forget menu locations only after the menus and shared provider hooks are clean."""
    try:
        paths.herdr_programs(app_dir)
    except AgentBoxError as exc:
        cleanup_errors.append(str(exc))
        return []
    shared_hooks_clean = not cleanup_errors
    profiles = remembered_registrations(codex_home, claude_home, errors=cleanup_errors, require_provider_homes=True)
    profiles.setdefault(app_dir, (None, None))
    report = []
    for directory, (marker, _) in profiles.items():
        menu_errors = []
        report.extend(reconcile(False, app_dir=directory, removing=True, cleanup_errors=menu_errors))
        cleanup_errors.extend(menu_errors)
        if marker is not None and shared_hooks_clean and not menu_errors:
            try:
                marker.unlink(missing_ok=True)
            except OSError as exc:
                cleanup_errors.append(f"could not remove {marker} ({exc})")
    return report


def registration_problem(marker, detail):
    return HerdrApplyError(f"Herdr Desktop: cannot read registration {marker} ({detail}); "
                           "repair it and run agent-box config apply")


def registration_exists(marker):
    try:
        marker.lstat()
    except FileNotFoundError:
        return False
    except OSError as exc:
        raise registration_problem(marker, exc.strerror or str(exc)) from exc
    return True


def registration_state(marker):
    try:
        fd = os.open(marker, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
        with os.fdopen(fd, "rb") as stream:
            if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
                raise registration_problem(marker, "expected a regular file")
            return json.load(stream)
    except (FileNotFoundError, ValueError, RecursionError):
        return None
    except OSError as exc:
        raise registration_problem(marker, exc.strerror or str(exc)) from exc


def identity_hooks_ready(contents, path):
    data = parse_shared_json(contents)
    if not isinstance(data, dict):
        raise ValueError("expected a JSON object")
    return not reconcile_identity_hooks(data, True, path, None)


def linked_claude_hooks_missing(path):
    from .claude_settings import read_hook_file
    try:
        if not path.is_symlink():
            return False
        contents, file_stat = read_hook_file(path)
        return file_stat is not None and stat.S_ISLNK(file_stat.st_mode) and not identity_hooks_ready(contents, path)
    except (AgentBoxError, OSError, ValueError):
        return True


def profile_ready(marker, codex_home, claude_home, *, agent=None):
    from . import runtime_bundle
    from .claude_settings import read_hook_file
    state = registration_state(marker)
    codex_file = codex_home / "hooks.json"
    files = (codex_file, claude_home / "settings.json")
    if not isinstance(state, dict) or state.get("pending"):
        return False
    if state.get("package") != runtime_bundle.identity(paths.PACKAGE_ROOT):
        return False
    if agent == "agy":
        from . import agy_settings
        try:
            contents, _, _ = agy_settings._read(paths.agy_hooks_path())
        except (AgentBoxError, OSError, ValueError):
            return False
        if agy_settings.HERDR_KEY not in contents:
            return False
    if state.get("codex_hooks") is not None:
        try:
            blocked = blocked_hook_entry(codex_file.lstat())
        except OSError:
            return False
        if blocked is None or state["codex_hooks"] != blocked:
            return False
        files = (claude_home / "settings.json",)
    for path in files:
        try:
            contents, file_stat = read_hook_file(path)
            if file_stat is None or (path == codex_file and not stat.S_ISREG(file_stat.st_mode)):
                return False
            # The App and Codex can finish registration while a valid linked
            # Claude file stays read-only. Recheck if it becomes a regular file.
            if not identity_hooks_ready(contents, path) and not stat.S_ISLNK(file_stat.st_mode):
                return False
        except SharedFileConflict:
            raise
        except (OSError, TypeError, ValueError, AttributeError, AgentBoxError):
            return False
    return True


def attachment_owner(key, record, *, scope=None):
    names = ("socket", "terminal", "created_ms")
    try:
        owner = read_receipt((scope or recovery_scope(record, key)).with_suffix(".terminal"))
    except FileNotFoundError:
        owner = record
    except RecursionError:
        raise ValueError("Herdr terminal owner is invalid") from None
    if (not all(isinstance(owner.get(name), str) and owner[name] for name in ("socket", "terminal"))
            or type(owner.get("created_ms")) is not int or owner["created_ms"] <= 0):
        raise ValueError("Herdr terminal owner is invalid")
    return {name: owner[name] for name in names}


@contextmanager
def recovery_owner_lock(scope):
    """Serialize ownership transfer and close independently of a running restore."""
    fd = os.open(scope, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield
    finally:
        os.close(fd)


def start_attachment(start, command, name, workspace_id, *, host, container=None, **kwargs):
    from . import runtime
    from .sessions import host_tmux_env, tmux_argv
    if runtime.inside_box() or not terminal(True):
        return start(command, **kwargs)
    created = terminal_created()
    if not created:
        return start(command, **kwargs)

    def without_transfer(exc):
        runtime.warn(f"Herdr ownership transfer is unavailable ({exc})")
        return start(command, **kwargs)

    config_problem = None
    try:
        enabled = runtime.load_config().host.herdr_desktop
    except AgentBoxError as exc:
        config_problem = exc
        enabled = True
    if not enabled:
        return start(command, **kwargs)
    if not host:
        current = runtime.inspect_workspace_container(container)
        if not current or current.get("Id") != container:
            raise AgentBoxError("Herdr attachment does not match the admitted box")
        runtime.protect_container_mounts(current)
    if config_problem:
        return without_transfer(config_problem)
    agent, key = name.split("-", 1)
    path = private_root() / key
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        return start(command, **kwargs)
    except OSError as exc:
        return without_transfer(exc)
    with os.fdopen(fd, "rb") as receipt, ExitStack() as locks:
        try:
            fcntl.flock(receipt, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise AgentBoxError("Herdr recovery is using this session; detach from its current terminal and retry") from None
        except OSError as exc:
            return without_transfer(exc)
        try:
            stat_info = os.fstat(fd)
            if (not stat.S_ISREG(stat_info.st_mode) or stat_info.st_uid != os.getuid() or stat_info.st_nlink != 1
                    or stat_info.st_mode & 0o077 or not os.path.samestat(stat_info, path.lstat())):
                raise ValueError("Herdr attachment record is unavailable")
            record = json.load(receipt)
            if (not isinstance(record, dict) or not {"host", "workspace", "agent"} <= record.keys()
                    or not isinstance(record.get("cwd"), str) or not record["cwd"]
                    or not host and not isinstance(record.get("container"), str)):
                raise ValueError("Herdr attachment record is invalid")
        except (OSError, ValueError, RecursionError) as exc:
            return without_transfer(exc)
        if (record["host"] is not host or record["workspace"] != workspace_id or record["agent"] != agent):
            raise AgentBoxError("Herdr attachment does not match the recorded workspace")
        if not host and container != record["container"]:
            raise AgentBoxError("Herdr attachment does not match the recorded box")
        scope = recovery_scope(record, key)
        try:
            locks.enter_context(keep_recovery_dependencies((scope,)))
            locks.enter_context(recovery_owner_lock(scope))
            previous_owner = attachment_owner(key, record)
        except FileNotFoundError:
            return start(command, **kwargs)
        except (AgentBoxError, OSError, ValueError) as exc:
            return without_transfer(exc)
        owner = {"socket": core_env()["HC_TERMINAL_SOCKET"], "terminal": core_env()["HC_TERMINAL_ID"], "created_ms": created}
        transfer = owner != previous_owner
        if transfer:
            # tmux executes the next command only after the client has attached.
            channel = "agent-box-attached-" + os.urandom(16).hex()
            root = runtime.HOST_SESSIONS_ROOT / workspace_id if host else None
            wait = tmux_argv("wait-for", channel, host_root=root, desktop=True)
            if not host:
                wait = ["podman", "exec", container, "/usr/bin/timeout", "8", *wait]
            process = start([*command, ";", "wait-for", "-S", channel], **kwargs)
            try:
                subprocess.run(wait, env=host_tmux_env(), check=True, capture_output=True, timeout=9)
            except (OSError, subprocess.SubprocessError):
                print("agent-box: Herdr could not confirm the attachment; the previous terminal still owns the session",
                      file=sys.stderr)
                return process
        else:
            process = start(command, **kwargs)
        try:
            observe(key, record)
            if transfer:
                atomic_write_json(scope.with_suffix(".terminal"), owner, 0o600)
        except OSError as exc:
            runtime.warn(f"Herdr could not update recovery for the attachment ({exc}); "
                         "the previous terminal still owns the session")
            return process
        if transfer:
            try:
                if not scope.is_file():
                    scope.with_suffix(".terminal").unlink(missing_ok=True)
                    return process
            except OSError as exc:
                runtime.warn(f"Herdr could not verify recovery after attachment ({exc})")
                return process
        if not publish(key, Path(record["cwd"])):
            print("agent-box: Herdr could not register recovery in this terminal", file=sys.stderr)
        return process


def request_host_recorder_stops(directory, reservations):
    """Revoke recovery before signaling any named pane."""
    reservations.enter_context(keep_workspace_dependencies(directory.name, host=True))
    retire_records(directory.name, host=True)
    names = sorted(path.stem for path in directory.glob("*.status")
                   if desktop_session(path.stem) and recorder_active(path))
    for name in names:
        request_pane_stop(directory, name)
    return names


def wait_host_recorder_stops(directory, names, *, deadline=None):
    # The recorders supervise host runners that acquire the workspace lock to
    # release their reservations on exit. Wait with that lock available.
    deadline = time.monotonic() + 8 if deadline is None else deadline
    pending = {directory / (name + ".status") for name in names}
    while pending:
        pending = {path for path in pending if recorder_active(path)}
        if not pending:
            break
        if time.monotonic() >= deadline:
            raise AgentBoxError("Herdr host panes did not acknowledge stop; retry before removing workspace state")
        time.sleep(0.05)
    for name in names:
        (directory / (name + ".stop")).unlink(missing_ok=True)


@contextmanager
def host_recorders_stopped(lock, directory, reservations, *, preflight=None):
    """Give the caller its workspace lock after recorders have acknowledged stop."""
    stopped = []
    deadline = time.monotonic() + 8
    while True:
        with lock():
            if preflight is not None and not preflight():
                yield None
                return
            pending = request_host_recorder_stops(directory, reservations)
            if not pending:
                yield stopped
                return
        wait_host_recorder_stops(directory, pending, deadline=deadline)
        stopped.extend(pending)


def watch_exit(key):
    """An explicit Core kill also ends its private tmux pane. A lost client leaves it alive."""
    import select
    from . import runtime
    if not re.fullmatch(r"[0-9a-f]{32}", key) or runtime.inside_box():
        return
    receipt = private_root() / key
    try:
        handle = receipt.open("r+b")
    except FileNotFoundError:
        return
    with handle:
        # One observer survives repeated detach/attach. Restore serializes the
        # receipt with flock, independent of this local POSIX record lock.
        try:
            fcntl.lockf(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return
        record = json.load(handle)
        poller = select.poll()
        poller.register(0, select.POLLIN | select.POLLHUP)
        workspace, agent = record["workspace"], record["agent"]
        if not re.fullmatch(r"[0-9a-f]{16}", workspace):
            return
        identity_path(agent, key)
        scope = recovery_scope(record, key)
        container = None if record["host"] else record["container"]
        root = (runtime.HOST_SESSIONS_ROOT / workspace if record["host"] else runtime.workspace_state_root(workspace) / "sessions")
        name = f"{agent}-{key}"
        status = root / (name + ".status")
        delay = 0
        launcher_exited = False
        while True:
            if not launcher_exited:
                launcher_exited = bool(poller.poll(int(delay * 1000)))
            elif delay:
                time.sleep(delay)
            delay = min(max(delay * 2, 0.1), 2)
            try:
                if not stat.S_ISREG(scope.lstat().st_mode):
                    return
            except FileNotFoundError:
                return
            except OSError:
                continue
            if launcher_exited:
                # Retain crash recovery until its identity can be checked.
                rc = recorded_exit(status)
                with suppress(OSError):
                    if (rc == 0 or (rc is not None and receipt.is_file())) and retire_after_exit(agent, key, rc, scope=scope):
                        return
            owner = None
            with suppress(OSError, ValueError):
                owner = attachment_owner(key, record)
            info = terminal_info(owner["socket"], owner["terminal"]) if owner else None
            if info and (info.get("created_ms") != owner["created_ms"] or info.get("reason")):
                killed = info.get("created_ms") == owner["created_ms"] and info.get("reason") == "killed"
                if not killed and not launcher_exited:
                    continue
                try:
                    with keep_recovery_dependencies((scope,)) if killed else nullcontext():
                        with recovery_owner_lock(scope):
                            # Manual attachment may have transferred the pane to another terminal.
                            owner_unchanged = False
                            with suppress(OSError, ValueError):
                                owner_unchanged = scope.is_file() and attachment_owner(key, record) == owner
                            if not owner_unchanged:
                                continue
                            if killed:
                                retire(agent, key, scope=scope)
                        if killed:
                            runtime.stop_detachable_session(name, root, container=container)
                except FileNotFoundError:
                    return
                except OSError:
                    continue
                return


def observe(key, record):
    if not record.get("created_ms"):
        return
    launcher = record.get("resume_launcher") or record.get("box_observer_launcher")
    if not launcher:
        return
    # The launch owns the write end until its process exits, even on SIGHUP or SIGKILL.
    reader, writer = os.pipe()
    try:
        subprocess.Popen([*launcher, "_herdr-watch", key],
                         stdin=reader, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                         cwd=private_root(), start_new_session=True,
                         env={k: v for k, v in os.environ.items() if k not in CORE_ENV})
    except BaseException:
        os.close(writer)
        raise
    finally:
        os.close(reader)


def publish(key, cwd):
    token = core_env().get(TOKEN, "")
    if not re.fullmatch(r"[0-9a-f]{32}", token):
        return False
    def encode(arg):
        # Core's OSC command only accepts UTF-8 and rejects control characters.
        arg = os.fspath(arg)
        if any(unicodedata.category(character) == "Cc" for character in arg):
            raise ValueError("Core resume argument contains a control character")
        return base64.b64encode(arg.encode("utf-8")).decode("ascii")
    try:
        paths.public_launcher()
        record = read_receipt(private_root() / key)
        if not recovery_scope(record, key).is_file():
            return False
        launch = record.get("resume_launcher")
        if not launch:
            return False
        argv = ",".join(map(encode, (*launch, "_herdr-restore", key)))
        directory = encode(cwd)
    except (AgentBoxError, OSError, TypeError, ValueError):
        return False
    body = f"pid={os.getpid()}:time={int(time.time())}:argv={argv}:cwd={directory}"
    mac = hashlib.sha256((body + ":" + token).encode()).hexdigest()
    frame = f"\x1b]7577;{body}:mac={mac}\x1b\\".encode()
    try:
        return os.write(sys.stdout.fileno(), frame) == len(frame)
    except (OSError, ValueError):
        return False


def recovering():
    return _replacing.get() is not None


def mcode_replacement():
    """Carry only the confirmed identity across the delay before the pane starts."""
    previous = _replacing.get()
    if previous:
        return [previous["session"], previous["binding_policy"]]


def require_recovery_terminal():
    if recovering():
        raise AgentBoxError("Herdr recovery requires its original Desktop terminal and tmux; retry the original recovery")


def check_recovery_admission():
    previous = _replacing.get()
    if previous and not replacement_available(previous):
        raise AgentBoxError("Herdr recovery was stopped before the launch")


def replacement_available(previous):
    return previous["scope"].is_file() and (private_root() / previous["key"]).is_file()


def codex_storage_args(args):
    """Recompute existing checkout grants for a verified recovery of a fresh session."""
    previous = _replacing.get()
    return [] if previous and previous["workflow_dirs"] else args


def route_identity(environment, configured_names):
    """Compare effective endpoint, account and transport choices without persisting their values."""
    from . import runtime
    from .external_launch import auth_name
    names = set(configured_names) | set(runtime.PROVIDER_TRANSPORT_ENV)
    names.update(("PATH", "KUBECONFIG", "SSL_CERT_DIR", "REQUESTS_CA_BUNDLE", "CURL_CA_BUNDLE"))
    prefixes = ("OPENAI_", "AZURE_", "GOOGLE_", "AWS_", "CLOUD_ML_", "CLAUDE_CODE_USE_", "VERTEX_")
    selected = {k: v for k, v in environment.items()
                if k in names or auth_name(k, include_agy=True) or k.startswith(prefixes)}
    return hashlib.sha256(json.dumps(selected, sort_keys=True).encode()).hexdigest()


def box_running(container):
    """A paused or transitioning box may still own the original processes."""
    from . import runtime
    if runtime.workspace_box_recreatable(container):
        return False
    state = container.get("State", {}).get("Status")
    if state != "running":
        raise AgentBoxError(f"Herdr: workspace box state is {state or 'unknown'}; return to the original box when running")
    return True


def native_account(agent, home, environment, *, settings=None):
    if agent == "agy":
        return agy_native_account(home, environment, settings or {})
    codex = agent == "codex"
    # Codex supplies an account ID in the current credential entry. Claude's
    # cached profile cannot establish which account owns a changed token.
    name, filename = ("CODEX_AUTH_PATH", "auth.json") if codex else ("CLAUDE_CREDENTIALS_PATH", ".credentials.json")
    try:
        fd = os.open(paths.env_path(name, home / filename, environment), os.O_RDONLY | os.O_NONBLOCK)
        with os.fdopen(fd, "rb") as stream:
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                raise ValueError("Invalid native credential store")
            credentials = json.load(stream)
    except FileNotFoundError:
        return None
    if not isinstance(credentials, dict):
        raise ValueError("Invalid native credential store")
    if codex:
        tokens = credentials.get("tokens")
        if isinstance(tokens, dict) and tokens.get("account_id"):
            return [credentials.get("auth_mode"), tokens["account_id"], credentials.get("OPENAI_API_KEY")]
    return credentials


def agy_native_account(home, environment, settings):
    if environment.get("HOME", str(paths.HOST_HOME)) != str(paths.HOST_HOME):
        return None
    key = environment.get("GEMINI_API_KEY")
    if settings.get("modelProvider") == "gemini" and key:
        return ["gemini", hashlib.sha256(key.encode()).hexdigest()]
    tokens = agy.oauth_file_fingerprints(home)
    if tokens:
        return ["oauth-files", tokens]
    if agy.in_managed_workspace():
        executable = agy.BINARY
    else:
        # The root hook inherits the pane's PATH after the launch overlay.
        executable = environment.get(AGY_EXECUTABLE_ENV, "")
        if not os.path.isabs(executable):
            executable = agy.executable(bundled=False)
    status = agy.oauth_status_fingerprint(executable, environment) if executable else None
    return ["oauth-status", status] if status else None


def agy_settings_policy(cwd, environment, *, confirmed):
    from . import agy_bridge, agy_settings
    home = paths.CONTAINER_AGY_ROOT
    settings = paths.agy_settings_path(home)
    config = paths.agy_config_dir(home)
    registry = paths.agy_mcp_path(home)
    files = [settings, paths.agy_hooks_path(home), registry,
             paths.agy_skills_config_path(home), config / "config.json"]
    files.extend(directory / ".agents" / name for directory in [*reversed(cwd.parents), cwd]
                 for name in ("hooks.json", "skills.json"))
    selection = [str(home.resolve())]
    account = None
    try:
        for path in files:
            if path.is_relative_to(home):
                agy_settings._check_directory(home, path)
            if path == registry:
                data = agy_bridge.recovery_registry(home)
            else:
                original, _ = read_shared_file(path)
                data = {} if original is None else parse_shared_json(original)
            if not isinstance(data, dict):
                return None
            if path == settings:
                account = native_account("agy", home, environment, settings=data)
                if account is None:
                    return None
            if path in (settings, config / "config.json"):
                trusted = data.pop("trustedWorkspaces", None)
                if confirmed and trusted is not None:
                    def relevant(key):
                        return isinstance(key, str) and Path(key).is_absolute() and cwd.is_relative_to(Path(key))
                    if isinstance(trusted, dict):
                        current = {key: value for key, value in trusted.items() if relevant(key)}
                    elif isinstance(trusted, list) and all(isinstance(key, str) for key in trusted):
                        current = [key for key in trusted if relevant(key)]
                    else:
                        return None
                    if current:
                        data["trustedWorkspaces"] = current
            if data:
                selection.append([str(path), data])
    except (AgentBoxError, OSError, ValueError):
        return None
    return hashlib.sha256(json.dumps([account, *selection], sort_keys=True).encode()).hexdigest()


def claude_unverified_auth(environment):
    # The account may be selected by external credentials even when the
    # profile name, launch environment and Claude's own files are unchanged.
    return any(environment.get(name) is not None and str(environment[name]).casefold() not in ("", "0", "false")
               for name in ("CLAUDE_CODE_USE_BEDROCK", "CLAUDE_CODE_USE_VERTEX", "CLAUDE_CODE_USE_FOUNDRY",
                            "CLAUDE_CODE_API_KEY_FILE_DESCRIPTOR", "CLAUDE_CODE_OAUTH_TOKEN_FILE_DESCRIPTOR"))


def provider_settings(agent, cwd, environment, *, confirmed=False):
    """The root hook confirms first-use trust after Codex has admitted the worktree."""
    import tomllib
    from . import runtime
    if agent == "mcode":
        from .mcode_account import recovery_policy
        return recovery_policy(cwd, environment)
    if agent == "agy":
        return agy_settings_policy(cwd, environment, confirmed=confirmed)
    if agent not in {"codex", "claude"}:
        return None
    codex = agent == "codex"
    if not codex and claude_unverified_auth(environment):
        return None
    home = paths.env_path("CODEX_HOME" if codex else "CLAUDE_CONFIG_DIR",
                          runtime.CODEX_HOME if codex else runtime.CLAUDE_HOME, environment)
    name = ".codex" if codex else ".claude"
    layers = [paths.CODEX_MANAGED_DIR if codex else paths.CLAUDE_MANAGED_DIR, home,
              *(directory / name for directory in [*reversed(cwd.parents), cwd])]
    files = [directory / filename for directory in layers for filename in
             (("config.toml", "hooks.json") if codex else ("settings.json", "settings.local.json", "managed-settings.json"))]
    if codex:
        files.append(layers[0] / "requirements.toml")
    else:
        files.extend(sorted((layers[0] / "managed-settings.d").glob("*.json")))
    selection = [str(home.resolve()), native_account(agent, home, environment)]
    for path in dict.fromkeys(files):
        try:
            fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK)
        except FileNotFoundError:
            continue
        with os.fdopen(fd, "rb") as stream:
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                return None
            data = tomllib.load(stream) if path.suffix == ".toml" else parse_shared_json(stream.read())
        if not isinstance(data, dict):
            return None
        if not codex:
            variables = data.get("env", {})
            if (not isinstance(variables, dict) or claude_unverified_auth(variables)
                    or any(data.get(name) for name in ("apiKeyHelper", "awsAuthRefresh", "awsCredentialExport"))):
                return None
        if path.name == "hooks.json":
            data.pop("description", None)
        if codex and path.name == "config.toml":
            providers = data.get("model_providers", {})
            if not isinstance(providers, dict):
                return None
            for provider in providers.values():
                if not isinstance(provider, dict):
                    return None
                headers = provider.get("env_http_headers", {})
                if not isinstance(headers, dict):
                    return None
                names = [*headers.values()]
                if "env_key" in provider:
                    names.append(provider["env_key"])
                if not all(isinstance(key, str) and key for key in names):
                    return None
                selection.append({key: environment.get(key) for key in names})
            if data.get("cli_auth_credentials_store", "file") != "file":
                return None  # A keyring or transient store has no verified local account identity.
            # Native project trust is written on first use, after the original launch.
            projects = data.pop("projects", {})
            if not isinstance(projects, dict) or not all(isinstance(v, dict) for v in projects.values()):
                return None
            if confirmed:
                current = {k: v for k, v in projects.items() if Path(k).is_absolute() and cwd.is_relative_to(Path(k))}
                if current:
                    data["projects"] = current
            elif isinstance(data.get("hooks"), dict):
                data["hooks"].pop("state", None)
                if not data["hooks"]:
                    data.pop("hooks")
            data.pop("notice", None)
            data.pop("tui", None)
        # Claude applies native permissions, sandboxing, hooks and provider settings
        # from these same files. Preserve their complete policy for cold recovery.
        if data:
            selection.append([str(path), data])
    return hashlib.sha256(json.dumps(selection, sort_keys=True, default=str).encode()).hexdigest()


def environment_frame(environment):
    return json.dumps(environment, ensure_ascii=True).encode("ascii") + b"\n"


def read_environment(stream):
    frame = stream.readline()
    if not frame.endswith(b"\n"):
        raise AgentBoxError("Herdr provider environment was interrupted")
    environment = json.loads(frame)
    if not isinstance(environment, dict) or not all(isinstance(k, str) and isinstance(v, str) for k, v in environment.items()):
        raise AgentBoxError("Invalid Herdr provider environment")
    return environment


def native_policy(agent, workspace, environment, container, *, confirmed=False, session=None):
    if agent not in DESKTOP_RECOVERY_AGENTS:
        return None
    try:
        if not container:
            if agent == "mcode" and session:
                from .mcode_account import recovery_policy
                return recovery_policy(workspace.cwd, environment, session)
            return provider_settings(agent, workspace.cwd, environment, confirmed=confirmed)
        cmd = ["podman", "exec", "--interactive", f"--workdir={workspace.container_cwd}",
               container, "/usr/bin/python3", "-I", "-S", str(paths.CONTAINER_LAUNCHER), "_herdr-policy",
               agent, *(["confirmed"] if confirmed else []), *([session] if session else [])]
        result = subprocess.run(cmd, input=environment_frame(environment),
                                capture_output=True, timeout=10)
        value = result.stdout.strip().decode("ascii")
        return value if not result.returncode and re.fullmatch(r"[0-9a-f]{64}", value) else None
    except (OSError, ValueError, subprocess.SubprocessError):
        return None


def state_unavailable(directory, exc):
    reason = f"Herdr recovery state is unavailable at {directory} ({exc.strerror or exc})"
    if previous := _replacing.get():
        action = manual_recovery_action(previous["host"], previous["root"], previous["agent"],
                                        record=previous)
        return HerdrStateUnavailable(f"{reason}. Restore access or {action}.")
    return HerdrStateUnavailable(f"{reason}. Restore access or use agent-box to resume from the original worktree.")


def recovery_scope(record, key):
    if not isinstance(record, dict) or type(record.get("host")) is not bool:
        raise AgentBoxError("Invalid Herdr recovery scope")
    return workspace_recovery_scope(record.get("workspace"), record["host"], f"{record.get('agent')}-{key}")


def workspace_recovery_scope(workspace_id, host, name):
    if not isinstance(workspace_id, str) or not re.fullmatch(r"[0-9a-f]{16}", workspace_id) or not desktop_session(name):
        raise AgentBoxError("Invalid Herdr recovery scope")
    # The ordinary box state is mounted. Both authorization scopes must stay on the host.
    mode = "host" if host else "box"
    return paths.herdr_scope_root() / workspace_id / mode / name


def start_record(key, agent, workspace, config, options, args, api_provider, *, created_ms,
                 spec=None, workflow_dirs=(), route_env=None, telegram=False, allow_cold=True):
    from . import runtime
    previous = _replacing.get()
    profile = None
    if agent == "mcode":
        args, profile = mcode.recovery_arguments(args)
        picker = mcode_picker(route_env or {}, spec.browser_mounts if spec else (), options)

    def manual(reason):
        record = dict(picker, mcode_profile=profile) if agent == "mcode" else {}
        return manual_recovery_error(options.host, str(workspace.host_root), agent, reason, record=record)

    check_recovery_admission()
    check_admitted_access(config)
    creation_policy = box_creation_policy(spec) if spec else None
    effective = runtime.apply_box_policy(copy.deepcopy(config), creation_policy) if spec else config
    effective_policy = policy(effective)
    if previous and effective_policy != previous["effective_policy"]:
        raise manual("effective launch settings changed")
    container = None
    package = None
    admitted = {}
    home_var, registered_home, native_default = {
        "codex": ("CODEX_HOME", runtime.CODEX_HOME, paths.DEFAULT_CODEX_HOME),
        "claude": ("CLAUDE_CONFIG_DIR", runtime.CLAUDE_HOME, paths.DEFAULT_CLAUDE_HOME),
    }.get(agent, (None, None, None))
    inherited_home = registered_home
    if spec:
        admitted = runtime.inspect_workspace_container(spec.name) or {}
        runtime.protect_container_mounts(admitted)
        if home_var:
            inherited_home = paths.env_path(home_var, native_default, dict(
                item.split("=", 1) for item in admitted.get("Config", {}).get("Env", []) if item.startswith(home_var + "=")))
        container = admitted.get("Id")
        if not container:
            raise AgentBoxError("Herdr launch: workspace container disappeared")
        if admitted.get("HostConfig", {}).get("IpcMode") not in {"private", "shareable"}:
            raise AgentBoxError("Herdr Desktop requires a private container IPC namespace")
        package = box_runtime_package(admitted)
        if package is None:
            raise AgentBoxError("Herdr Desktop requires an unchanged, read-only workspace launcher. Remove the "
                                "conflicting mount or use --no-tmux as the first option and resume manually.")
    directory = private_root()
    identity = identity_path(agent, key)
    created_identity = created_receipt = False
    helper_paths = (package.parent,) if package else ()
    try:
        with runtime.private_host_state(protected_writable_sources=helper_paths) as mounts:
            # No container can widen its mounts between checking the executable,
            # using it for policy evidence and reserving it for the recovery scope.
            if package and box_runtime_package(admitted) != package:
                raise AgentBoxError("Herdr workspace launcher changed before admission")
            native = None if api_provider else native_policy(agent, workspace, route_env or {}, container)
            if previous and (not native or native != previous["native_policy"]):
                raise manual("native provider settings changed or the original account could not be verified")
            if previous and agent == "mcode":
                confirmed = native_policy(agent, workspace, route_env or {}, container, session=previous["session"])
                if not confirmed or confirmed != previous["binding_policy"]:
                    raise manual("MiniMax conversation, account or settings changed")
            if previous and agent in {"codex", "agy"}:
                actual = native_policy(agent, workspace, route_env or {}, container, confirmed=True)
                if not actual or actual != previous["binding_policy"]:
                    label = "Codex" if agent == "codex" else "Antigravity"
                    raise manual(f"confirmed {label} project trust or settings changed")
            bot = telegram_binding(telegram, route_env or {})
            if previous and bot != previous["telegram"]:
                raise manual("the original Telegram channel is unavailable or changed")
            route_names = set(config.box.env.forward) | set(config.box.env.set)
            if agent == "agy" and config.agents.agy.workflow_permissions:
                route_names.add("AGENT_BOX_WORKFLOW_STATE")
            # Only the collector knows the box defaults that Podman adds to the provider environment.
            route = None if container else route_identity(route_env or {}, route_names)
            if previous and not container and route != previous["route"]:
                raise manual("provider routing changed")
            workflow_dirs = [str(directory) for directory in workflow_dirs]
            if previous and previous["workflow_dirs"] != workflow_dirs:
                raise manual("checkout workflow permissions changed")
            socket_path, terminal_id = core_env()["HC_TERMINAL_SOCKET"], core_env()["HC_TERMINAL_ID"]
            # Fresh launches retain the accepted terminal even if Core restarts. A
            # cold replacement must still belong to that same terminal at admission.
            if previous and (created_ms != previous["created_ms"] or terminal_created() != created_ms):
                raise manual("terminal changed during recovery")
            # MiniMax uses --continue. The bare word is an ordinary prompt.
            commands = {"mcode": mcode.COMMANDS, "agy": agy.COMMANDS}.get(agent, {"resume", "fork", "continue"})
            plain = not args or (len(args) == 1 and not args[0].startswith("-") and args[0] not in commands)
            if len(args) == 2 and args[0] == "--":
                plain = True
            exact = (len(args) == 2 and args[0] == RESUME_SELECTOR[agent]
                     and conversation(args[1], agent))
            selector = (agent == "mcode" and mcode_selector(args)) or (agent == "agy" and agy_selector(args))
            same_home = not home_var or paths.env_path(home_var, inherited_home, route_env or {}) == registered_home
            if not same_home and not api_provider:
                if previous:
                    raise manual(f"{home_var} differs from the registered provider home")
                print(f"agent-box: Herdr live reattachment only: {home_var} differs from the registered provider home. "
                      f"Set {home_var} in the host shell before starting agent-box to register recovery hooks there.", file=sys.stderr)
            # A plain launch may have joined a box that already shared its profiles.
            def private_provider_state(destination, state_root):
                return any(mount.get("Type") == "bind" and mount.get("RW") is True
                           and mount.get("Destination") == str(destination)
                           and mount.get("Source") == str(state_root(runtime.STATE_ROOT,
                                                                     runtime.workspace_identity(workspace)))
                           for mount in admitted.get("Mounts", []))

            mcode_state = bool(spec) and private_provider_state(paths.CONTAINER_MCODE_ROOT, paths.mcode_state_root)
            agy_state = bool(spec) and private_provider_state(paths.CONTAINER_AGY_ROOT, paths.agy_state_root)
            # Cold recovery uses the ordinary launcher, which enables integrations skipped by guided setup.
            cold = (allow_cold and same_home and native is not None
                    and not api_provider and bot != "unverified" and (plain or exact or selector)
                    and not getattr(getattr(config.agents, agent, None), "remote_control", False)
                    and (agent != "agy" or options.host or agy_state)
                    and all(option.name in {"host", "workspace"}
                            or (mcode_state and option.name == "mcode-state")
                            or (agy_state and option.name == "agy-state") for option in options.given()))
            if cold and agent == "claude" and linked_claude_hooks_missing(registered_home / "settings.json"):
                cold = False
                print("agent-box: Herdr live reattachment only: linked Claude settings lack recovery hooks; "
                      "use a regular settings.json and run agent-box config apply", file=sys.stderr)
            if same_home and native is None and not api_provider:
                print("agent-box: Herdr live reattachment only: the native provider settings or account could not be verified",
                      file=sys.stderr)
            location = workspace.cwd.stat()
            record = {"terminal": terminal_id, "socket": socket_path, "created_ms": created_ms,
                      "api_provider": api_provider, "host": options.host, "agent": agent, "cwd": str(workspace.cwd),
                      "workspace": runtime.workspace_identity(workspace),
                      "root": str(workspace.host_root), "location": [location.st_dev, location.st_ino],
                      "policy": policy(runtime.launch_config(options)),
                      "effective_policy": effective_policy, "container": container,
                      "admitted_access": admitted_access(config), "shared_policy": policy_digest(creation_policy) if spec else None,
                      "box_shape": [spec.base_config_hash, spec.extra_mounts_hash] if spec else None,
                      "mcode_state": mcode_state, "agy_state": agy_state,
                      "recovery_config_hash": spec.recovery_config_hash if spec else None,
                      "extra_mounts": bool(spec and spec.extra_mounts_hash != runtime.explicit_mounts_hash([])),
                      "native_policy": native, "route": route, "telegram": bot, "workflow_dirs": workflow_dirs, "cold": cold, "workspace_arg": options.workspace != ""}
            if agent == "mcode":
                record.update(picker)
            if profile is not None:
                record["mcode_profile"] = profile
            scope = recovery_scope(record, key)
            paths.HOST_PRIVATE_STATE_ROOT.mkdir(mode=0o700, parents=True, exist_ok=True)
            launcher, observer_launcher, dependencies = protected_launchers(
                [*mounts, *admitted.get("Mounts", [])], package, agent=agent,
                previous_launcher=previous.get("resume_launcher") if previous else None)
            record["cold"] = bool(cold and launcher)
            if launcher:
                record["resume_launcher"] = launcher
            if observer_launcher:
                record["box_observer_launcher"] = observer_launcher
            directory.mkdir(parents=True, exist_ok=True, mode=0o700)
            with identity.open("xb") as handle:
                created_identity = True
                os.fchmod(handle.fileno(), 0o600)
                # Codex can restore a transcript before firing its next prompt hook.
                if previous and exact:
                    handle.write(identity_bytes(args[1], previous["binding_policy"]))
            # Mount checks and recovery both require the scope. Publish it
            # last, so even a killed launcher cannot strand a partial or
            # irrevocable reservation. Never replace another session's files.
            scope.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            if os.path.lexists(scope):
                raise FileExistsError("Herdr recovery scope already exists")
            atomic_write_json(directory / key, record, 0o600, exclusive=True)
            created_receipt = True
            atomic_write_json(scope, [*dependencies, *map(str, helper_paths)], 0o600, exclusive=True)
            created_identity = created_receipt = False
    except (AgentBoxError, OSError) as exc:
        if created_receipt:
            with suppress(OSError):
                (directory / key).unlink(missing_ok=True)
        if created_identity:
            with suppress(OSError):
                identity.unlink(missing_ok=True)
        if isinstance(exc, AgentBoxError):
            raise HerdrStateUnavailable(str(exc)) from exc
        raise state_unavailable(directory, exc) from exc
    gate = None
    try:
        if container:
            initial = args[1] if previous and exact else ""
            try:
                output = identity.open("ab")
            except OSError as exc:
                raise state_unavailable(directory, exc) from exc
            with output:
                command = ["podman", "exec", "--interactive", f"--workdir={workspace.container_cwd}",
                           container, "/usr/bin/python3", "-I", "-S", str(paths.CONTAINER_LAUNCHER), "_herdr-collect",
                           agent, key, initial]
                gate = subprocess.Popen(command, stdin=subprocess.PIPE,
                                        stdout=output, stderr=subprocess.PIPE, start_new_session=True)
                try:
                    gate.stdin.write(environment_frame(route_env or {}))
                    gate.stdin.write(environment_frame(dict.fromkeys(sorted(route_names), "")))
                    gate.stdin.flush()
                except BrokenPipeError as exc:
                    raise box_admission_error(previous) from exc
        else:
            observe(key, record)
            if not previous:
                publish_initial(key, agent, workspace, options)
    except BaseException:
        if gate is not None:
            close_gate(gate)
        with suppress(OSError):
            retire(agent, key)
        raise
    return gate


def publish_initial(key, agent, workspace, options):
    if publish(key, workspace.cwd):
        return
    notice = "Herdr cold recovery unavailable."
    if not options.host:
        with suppress(OSError, ValueError):
            record = read_receipt(private_root() / key)
            if not record.get("resume_launcher"):
                notice = "Herdr could not isolate the host recovery launcher from the workspace box."
                if not record.get("box_observer_launcher"):
                    retire(agent, key)
    root = str(workspace.host_root) if options.workspace else ""
    attach = launcher_hint(options.host, root, "attach", f"{agent}-{key}")
    print(f"agent-box: {notice} Return to the live session using {attach}.", file=sys.stderr)


def close_gate(collector):
    try:
        collector.stdin.close()
    except BrokenPipeError:
        pass
    finally:
        collector.stderr.close()


def cancel_box_start(collector):
    close_gate(collector)
    with suppress(OSError, subprocess.TimeoutExpired):
        collector.wait(timeout=5)


def box_admission_error(previous):
    if previous:
        return AgentBoxError("Herdr replacement pane did not start. Retry the original recovery.")
    return AgentBoxError("Herdr workspace pane did not start. For a direct launch, rerun the original command "
                         "with --no-tmux as its first option.")


def admit_box_provider(collector, key, cwd):
    # The process that will exec the provider must acknowledge admission from inside the pane.
    import select
    previous = _replacing.get()
    try:
        deadline = time.monotonic() + 15
        message = b""
        admission = None
        # Podman can emit its own diagnostics before starting the collector.
        # A bounded read still requires a complete readiness line from the exec.
        while len(message) < 8192 and admission is None:
            ready, _, _ = select.select([collector.stderr], [], [], max(0, deadline - time.monotonic()))
            if not ready or not (chunk := collector.stderr.read1(8192 - len(message))):
                break
            message += chunk
            admission = re.search(rb"^ready ([1-9][0-9]*/[0-9]+) ([0-9a-f]{64})\n", message, re.MULTILINE)
        if not admission:
            raise box_admission_error(previous)
        receipt = private_root() / key
        try:
            record = read_receipt(receipt)
        except FileNotFoundError:
            raise AgentBoxError("Herdr workspace launch was stopped before the provider started")
        route = admission[2].decode("ascii")
        if previous and route != previous["route"]:
            raise manual_recovery_error(False, record["root"], record["agent"], "provider routing changed",
                                        record=record)
        record["route"] = route
        atomic_write_json(receipt, record, 0o600)
        observe(key, record)
        if previous:
            check_recovery_admission()
            # A lost final grant can still leave a replacement running. Bind
            # it to the verified exec PID before making its plan visible.
            with identity_path(previous["agent"], key).open("ab") as identity:
                identity.write(b"\n@" + admission[1])
            if not publish(key, cwd):
                raise AgentBoxError("Herdr could not register the replacement pane; retry the original recovery")
        collector.stdin.write(b"1")
        collector.stdin.flush()
    except BaseException as exc:
        if previous and replacement_available(previous):
            publish(previous["key"], cwd)
        if isinstance(exc, BrokenPipeError):
            raise box_admission_error(previous) from exc
        raise
    finally:
        close_gate(collector)


def prepare_host_provider(marker):
    agent, key = marker.split("/", 1)
    identity = identity_path(agent, key)
    stamp = process_stamp(os.getpid())
    if not stamp:
        raise AgentBoxError("Herdr could not verify the host replacement process")
    fd = os.open(identity, os.O_WRONLY | os.O_APPEND | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "ab") as stream:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise AgentBoxError("Herdr replacement identity is unavailable")
        stream.write(stamp)
    grant = identity.with_suffix(".grant")
    deadline = time.monotonic() + 15
    while identity.is_file() and time.monotonic() < deadline:
        try:
            grant.unlink()
        except FileNotFoundError:
            time.sleep(0.05)
        else:
            return
    raise AgentBoxError("Herdr replacement authorization was interrupted")


def admit_host_replacement(process, agent, key, workspace):
    from . import runtime
    identity = identity_path(agent, key)
    deadline = time.monotonic() + 12
    while process.poll() is None and time.monotonic() < deadline:
        try:
            _, _, stamp = read_binding(agent, key)
        except FileNotFoundError:
            raise AgentBoxError("Herdr replacement identity was removed before the provider started") from None
        if stamp:
            break
        time.sleep(0.05)
    else:
        stamp = None
    if not stamp:
        raise AgentBoxError("Herdr replacement pane did not start; retry the original recovery")
    previous = _replacing.get()
    with runtime.host_k3s.admission_lock(), runtime.workspace_transition_lock(workspace):
        try:
            check_recovery_admission()
            if not previous["scope"].with_name(f"{agent}-{key}").is_file() or not (private_root() / key).is_file():
                raise AgentBoxError("Herdr replacement was stopped before the provider started")
            if not publish(key, workspace.cwd):
                raise AgentBoxError("Herdr could not register the replacement pane; retry the original recovery")
            identity.with_suffix(".grant").touch(mode=0o600, exist_ok=False)
        except BaseException:
            if replacement_available(previous):
                publish(previous["key"], workspace.cwd)
            raise


def confirmed_start(agent, rollback):
    rollback.pop_all()
    if previous := _replacing.get():
        retire(agent, previous["key"], scope=previous["scope"])
        previous["release_status"]()


def retire(agent, key, *, scope=None, directory=None):
    receipt = (directory or private_root()) / key
    if scope is None:
        with suppress(OSError, ValueError, AgentBoxError, RecursionError):
            scope = recovery_scope(read_receipt(receipt), key)
    if scope is not None:
        try:
            scope.unlink()
        except FileNotFoundError:
            # A pane name from an untrusted workspace can match another receipt.
            return
        except OSError as exc:
            raise AgentBoxError(f"Could not revoke Herdr recovery {reservation_id(scope)}: "
                                f"{exc.strerror or type(exc).__name__}") from exc
    identity = identity_path(agent, key, directory=directory)
    failures = []
    paths = [receipt, identity, identity.with_suffix(".grant")]
    if scope is not None:
        paths.insert(0, scope.with_suffix(".terminal"))
    for path in paths:
        try:
            path.unlink(missing_ok=True)
        except OSError as exc:
            if scope is None:
                raise
            failures.append(f"{path.suffix.lstrip('.') or 'receipt'} ({exc.strerror or type(exc).__name__})")
    if failures:
        print(f"agent-box: Herdr recovery {reservation_id(scope)} revoked. Could not remove {', '.join(failures)}",
              file=sys.stderr)


def read_receipt(path):
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as stream:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            return {}
        record = json.load(stream)
    return record if isinstance(record, dict) else {}


def retire_after_exit(agent, key, status, *, host=None, scope=None, workspace="", api_provider=None):
    """A known exit can only be recovered if we have a conversation to resume."""
    if status:
        revoked = False
        if scope is not None:
            try:
                scope.lstat()
            except FileNotFoundError:
                revoked = True
            except OSError as exc:
                raise AgentBoxError(f"Could not verify Herdr recovery scope {scope}: {exc}") from exc
        try:
            record = {} if revoked else read_receipt(private_root() / key)
        except (OSError, ValueError, RecursionError):
            record = {}
        try:
            identity, _, _ = read_binding(agent, key) if record else (None, None, None)
        except (OSError, ValueError):
            identity = None
        if identity and record.get("cold") is True:
            return False
        if host is not None and not identity:
            from .external_config import valid_name

            saved_provider = record.get("api_provider")
            if api_provider is None and (saved_provider == "" or valid_name(saved_provider)):
                api_provider = saved_provider
            diagnostic = startup_diagnostic(host, workspace or record.get("root", ""), agent, api_provider)
            print(f"agent-box: Herdr recovery has no confirmed conversation for exit status {status}. {diagnostic}",
                  file=sys.stderr)
        elif host is not None:
            workspace = workspace or record.get("root", "")
            if isinstance(saved_provider := record.get("api_provider"), str):
                action = manual_recovery_action(host, workspace, agent, saved_provider, record=record)
                print(f"agent-box: Herdr could not recover the conversation automatically. In the original worktree, {action}.",
                      file=sys.stderr)
            else:
                native = manual_recovery_action(host, workspace, agent, record=record)
                external = manual_recovery_action(host, workspace, agent, "NAME")
                print(f"agent-box: Herdr recovery route is unavailable. In the original worktree, {native} for a native launch. "
                      f"For an external launch, {external}, substituting the original API provider for NAME.", file=sys.stderr)
        if revoked:
            return True
    retire(agent, key, scope=scope)
    return True


def recovery_entries(base, workspace_id=None, *, host=None):
    if workspace_id is not None and not re.fullmatch(r"[0-9a-f]{16}", workspace_id):
        raise AgentBoxError("Invalid Herdr workspace scope")
    workspaces = (base / workspace_id,) if workspace_id is not None else base.glob("*")
    modes = ("host", "box") if host is None else ("host" if host else "box",)
    for workspace in workspaces:
        if not re.fullmatch(r"[0-9a-f]{16}", workspace.name):
            continue
        for mode in modes:
            directory = workspace / mode
            try:
                entries = tuple(directory.iterdir())
            except FileNotFoundError:
                continue
            except OSError as exc:
                raise AgentBoxError(f"Could not list this workspace's Herdr recovery scopes: {exc}") from exc
            for entry in entries:
                if desktop_session(entry.name):
                    yield entry


def retire_records(workspace_id=None, *, host=None):
    """Revoke parked and live plans for a workspace, or every plan during uninstall."""
    for entry in recovery_entries(paths.herdr_scope_root(), workspace_id, host=host):
        agent, key = entry.name.split("-", 1)
        retire(agent, key, scope=entry)


def other_recovery_profiles():
    local = paths.host_private_state()
    for profile in local.parent.glob("[0-9a-f]*"):
        if profile != local and re.fullmatch(r"[0-9a-f]{64}", profile.name):
            yield profile / "herdr-scopes"


def has_foreign_recovery(workspace_id=None, *, host=None):
    """A parked terminal can retain a recovery scope after its container is gone."""
    return any(any(recovery_entries(base, workspace_id, host=host)) for base in other_recovery_profiles())


def require_no_foreign_recovery(workspace_id=None):
    if has_foreign_recovery(workspace_id):
        if workspace_id:
            raise AgentBoxError("this workspace has Desktop recovery in another state profile. "
                                "Stop it with the original AGENT_BOX_STATE_DIR before removing the workspace")
        raise AgentBoxError("another agent-box state profile has Desktop sessions that can still recover; "
                            "stop them from their original profiles before uninstalling")


def all_recovery_scopes(*, host=None):
    for base in (paths.herdr_scope_root(), *other_recovery_profiles()):
        yield from recovery_entries(base, host=host)


def recovery_reservations():
    for scope in all_recovery_scopes():
        for dependency in recovery_dependencies((scope,)):
            yield dependency, scope


def reservation_id(scope):
    # The session key also authorizes recovery. Only show an opaque selector.
    return hashlib.sha256(os.fsencode(scope)).hexdigest()[:16]


def reservation_hint(reservations, dependency):
    for source, scope in reservations.items():
        with suppress(OSError, RuntimeError):
            if source == dependency or source.resolve() == dependency:
                if scope.parent.name == "host":
                    return ("Stop the original host session or inspect abandoned recovery with "
                            f"agent-box workspaces revoke-recovery {reservation_id(scope)}")
                return "Stop the original box from its state profile before retrying"
    return "A launch or recovery operation is still using this path. Retry after it finishes"


@contextmanager
def pin_recovery_file(path, *, pane=False):
    # Attach and restore pin the receipt, ownership transfer pins the
    # scope, and the host pane holds an independent POSIX lock on it.
    fd = os.open(path, (os.O_RDWR if pane else os.O_RDONLY) | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as handle:
        info = os.fstat(fd)
        if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_uid != os.getuid()
                or info.st_mode & 0o077):
            raise AgentBoxError("Unsafe Herdr recovery state")
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        if pane:
            fcntl.lockf(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        if not os.path.samestat(info, path.lstat()):
            raise AgentBoxError("Herdr recovery changed. Retry the original launch")
        yield handle


def revoke_abandoned_host(selector, *, confirm):
    """Explicitly give up one parked authorization even after its original profile was removed."""
    from . import runtime
    if runtime.inside_box():
        raise AgentBoxError("Revoke Herdr host recovery on the host")
    matches = [s for s in all_recovery_scopes(host=True) if reservation_id(s) == selector]
    if len(matches) != 1:
        raise AgentBoxError("No unique host recovery matches this ID. Retry the original launch")
    scope, = matches
    workspace = scope.parent.parent.name
    agent, key = scope.name.split("-", 1)
    try:
        receipt = paths.herdr_receipt_for_scope(scope)
        with (runtime.host_k3s.admission_lock(),
              runtime.host_coordination_lock(paths.shared_workspace_lock_path(workspace), timeout=5),
              runtime.mount_admission_lock(shared=False, timeout=5),
              pin_recovery_file(scope, pane=True), pin_recovery_file(receipt) as handle):
            record = json.load(handle)
            if (not isinstance(record, dict) or record.get("host") is not True or record.get("agent") != agent
                    or record.get("workspace") != workspace or not isinstance(record.get("root"), str)):
                raise AgentBoxError("Mismatched Herdr host recovery record")
            owner = attachment_owner(key, record, scope=scope)
            for item in (record["root"], owner["socket"]):
                if not Path(item).is_absolute():
                    raise AgentBoxError("Invalid Herdr host recovery path")
                try:
                    os.lstat(item)
                except FileNotFoundError:
                    continue
                raise AgentBoxError("Original workspace or terminal socket still exists. Use agent-box --host stop "
                                    "in the original workspace and state profile")
            if not confirm:
                return (f"Host {agent} recovery {selector} for missing workspace {json.dumps(record['root'])}. "
                        "If permanently abandoned, repeat with --yes to revoke only this recovery")
            retire(agent, key, scope=scope, directory=receipt.parent)
            return f"Revoked Herdr host recovery {selector}"
    except AgentBoxError:
        raise
    except BlockingIOError:
        raise AgentBoxError("Herdr pane or recovery is busy. Retry after it exits") from None
    except (OSError, ValueError, RecursionError, RuntimeError) as exc:
        raise AgentBoxError(f"Cannot verify Herdr host recovery {selector} ({type(exc).__name__})") from None


def recovery_dependencies(scopes):
    from .runtime import read_mount_reservation
    for scope in scopes:
        try:
            with scope.open("rb") as stream:
                yield from read_mount_reservation(stream)
        except FileNotFoundError:
            continue
        except (OSError, ValueError) as exc:
            raise AgentBoxError(f"could not verify protected recovery dependencies for {reservation_id(scope)} "
                                f"({type(exc).__name__})") from exc


def keep_recovery_dependencies(scopes):
    from .runtime import keep_mount_reservations
    return keep_mount_reservations(lambda: recovery_dependencies(scopes))


def keep_workspace_dependencies(workspace_id, *, host):
    scopes = tuple(recovery_entries(paths.herdr_scope_root(), workspace_id, host=host))
    return keep_recovery_dependencies(scopes) if scopes else nullcontext()


def recorded_exit(status_file, *, strict=False):
    try:
        with exit_status(status_file) as (rc, _):
            return rc
    except (OSError, ValueError):
        if strict:
            raise
        return None


def clear_status():
    """Clear the departing Core terminal without changing the pane's replay state."""
    if sys.stdout.isatty():
        from .herdr_pane import OPEN, END
        with suppress(OSError):
            os.write(1, OPEN + b"state=clear" + END)


def recover_crash(key, rc, *, attachment=None):
    """Core considers a returning launcher final. Recover once while its original PTY is attached."""
    try:
        (private_root() / key).lstat()
    except FileNotFoundError:
        return rc
    except OSError as exc:
        print(f"agent-box: {recovery_record_error(f'could not read the recovery record ({exc})')}", file=sys.stderr)
        return rc
    try:
        return restore(key, allow_cold=_replacing.get() is None, attachment=attachment)
    except (AgentBoxError, OSError, ValueError) as exc:
        print(f"agent-box: {exc}", file=sys.stderr)
    return rc


def recover_attachment(name, rc, *, workspace_id, host, container=None):
    """Only the verified terminal that owns a manual attachment can restart it."""
    if not terminal(True):
        return rc
    _, key = name.split("-", 1)
    scope = workspace_recovery_scope(workspace_id, host, name)
    try:
        if not stat.S_ISREG(scope.lstat().st_mode):
            return rc
        record = read_receipt(private_root() / key)
        if recovery_scope(record, key) != scope or record.get("container") != container or not isinstance(record.get("cwd"), str):
            return rc
        owner = attachment_owner(key, record)
    except FileNotFoundError:
        return rc
    except (AgentBoxError, OSError, ValueError, RecursionError) as exc:
        print(f"agent-box: {recovery_record_error(f'could not verify the attached session ({exc})')}", file=sys.stderr)
        return rc
    if owner["socket"] == core_env()["HC_TERMINAL_SOCKET"] and owner["terminal"] == core_env()["HC_TERMINAL_ID"]:
        # A manual client may be in a different folder of the same worktree.
        try:
            with chdir(record["cwd"]):
                return recover_crash(key, rc, attachment=(scope, container))
        except OSError as exc:
            print(f"agent-box: {recovery_record_error(f'original launch folder unavailable ({exc})')}", file=sys.stderr)
    return rc


def read_binding(agent, key):
    fd = os.open(identity_path(agent, key), os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(fd)
        if stat.S_ISREG(info.st_mode) and info.st_uid == os.getuid() and info.st_nlink == 1:
            binding, *stamps = stream.read(256).decode("ascii", errors="replace").split("\n@")
            if len(stamps) > 2 or any(not re.fullmatch(r"[1-9][0-9]*/[0-9]+", stamp) for stamp in stamps):
                return None, None, None
            value, _, policy = binding.partition("\n")
            if conversation(value, agent) and (agent == "claude" and not policy or re.fullmatch(r"[0-9a-f]{64}", policy)):
                return value, policy, stamps[-1] if stamps else None
    return None, None, None


def restore(key, *, allow_cold=True, attachment=None):
    from . import runtime

    if (not re.fullmatch(r"[0-9a-f]{32}", key) or not sys.stdin.isatty() or not sys.stdout.isatty()
            or runtime.inside_box() or not terminal(True)):
        raise AgentBoxError("Herdr recovery needs the original host Desktop terminal")
    try:
        return _restore_record(key, allow_cold, attachment)
    except (OSError, ValueError, KeyError, IndexError, TypeError, RecursionError) as exc:
        raise recovery_record_error(f"could not verify the recovery record ({exc})") from None


def recovery_record_error(reason):
    box_attach = launcher_hint(False, "", "attach")
    host_attach = launcher_hint(True, "", "attach")
    box_external = launcher_hint(False, "", "--no-tmux", "ext", "NAME", "PROVIDER")
    host_external = launcher_hint(True, "", "--no-tmux", "ext", "NAME", "PROVIDER")
    return AgentBoxError(f"Herdr: {reason}. In the original workspace run {box_attach} for a box "
                         f"or {host_attach} for a host launch. After confirming the original process exited, "
                         "use the provider's picker if you had a native conversation. To diagnose a startup failure, "
                         "add --no-tmux before the provider in the original command. "
                         f"For an external launch, use {box_external} in a box or {host_external} on the host. "
                         "Use the original API name and provider for NAME and PROVIDER.")


def _restore_record(key, allow_cold, attachment):
    from . import runtime
    from .launch_options import LaunchOptions
    from .sessions import tmux_sessions

    path = private_root() / key
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        raise recovery_record_error("recovery record expired") from None
    with os.fdopen(fd, "rb") as handle, ExitStack() as reservations, ExitStack() as recorder:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise AgentBoxError("another client is already restoring this Herdr session") from None
        info = os.fstat(fd)
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_nlink != 1
                or info.st_mode & 0o077 or not os.path.samestat(info, path.lstat())):
            raise recovery_record_error("recovery record is unavailable or unsafe")
        record = json.load(handle)
        try:
            scope = recovery_scope(record, key)
        except AgentBoxError as exc:
            raise recovery_record_error(str(exc)) from None
        if attachment is not None and attachment != (scope, record.get("container")):
            raise recovery_record_error("the recovery record changed after attachment")
        reservations.enter_context(keep_recovery_dependencies((scope,)))
        if not scope.is_file():
            raise recovery_record_error("recovery scope is unavailable")
        record.update(attachment_owner(key, record))
        if (record["terminal"] != core_env()["HC_TERMINAL_ID"] or record["socket"] != core_env()["HC_TERMINAL_SOCKET"]
                or type(record.get("created_ms")) is not int or record["created_ms"] <= 0
                or record["created_ms"] != terminal_created()):
            raise AgentBoxError("Herdr recovery belongs to a different terminal")
        agent = record["agent"]
        identity_path(agent, key)
        options = LaunchOptions(host=record["host"], workspace=record["root"] if record["workspace_arg"] else "",
                                mcode_state=not record["host"] and record.get("mcode_state") is True,
                                agy_state=not record["host"] and record.get("agy_state") is True)
        workspace = runtime.resolved_workspace(options.workspace)
        location = workspace.cwd.stat()
        if (record["cwd"] != str(workspace.cwd) or record["root"] != str(workspace.host_root)
                or record["location"] != [location.st_dev, location.st_ino]):
            raise AgentBoxError("Herdr recovery: original worktree unavailable; select the correct folder manually")
        with runtime.host_k3s.admission_lock():
            if not scope.is_file() or not path.exists():
                raise AgentBoxError("Herdr recovery was stopped")
        name = f"{agent}-{key}"
        original_root = str(workspace.host_root)
        attach = launcher_hint(options.host, original_root, "attach")
        manual_attach = launcher_hint(options.host, original_root, "attach", name)
        manual_action = manual_recovery_action(options.host, original_root, agent, record["api_provider"],
                                               record=record)
        after_exit = f"After confirming that the original process exited, {manual_action}."
        # Recovery verifies the saved policies without applying shared files.
        try:
            config = runtime.launch_config(options)
        except (AgentBoxError, OSError, ValueError) as exc:
            raise AgentBoxError(f"Herdr recovery could not read launch settings ({exc}). Attach with {manual_attach}. "
                                f"After repairing the settings and confirming the process exited, {manual_action}.") from exc
        if not config.host.herdr_desktop:
            raise AgentBoxError(f"Herdr Desktop integration is disabled. Attach with {manual_attach}. {after_exit}")
        host_root = runtime.HOST_SESSIONS_ROOT / runtime.workspace_identity(workspace) if options.host else None
        status_dir = host_root if options.host else runtime.workspace_runtime_state(workspace).root / "sessions"
        status_file = status_dir / f"{name}.status"
        invalid_status = False

        def checked_exit(*, cold=False, finish=False):
            nonlocal invalid_status
            try:
                if cold:
                    status, opened = recorder.enter_context(exit_status(status_file))
                    if opened:
                        recorder.callback(discard_retired_status, opened)
                elif finish:
                    session = runtime.TmuxSession(name, status_file, record["workspace"])
                    status = session.recorded_status(host=options.host, strict=True, workspace_root=original_root,
                                                     api_provider=record["api_provider"])
                else:
                    status = recorded_exit(status_file, strict=True)
            except BlockingIOError:
                if cold:
                    raise AgentBoxError(f"Herdr is waiting for the original exit status. Inspect {manual_attach} before retrying") from None
                return None
            except (OSError, ValueError):
                invalid_status = True
                status = None
            if cold and invalid_status and status != 0:
                raise AgentBoxError(f"Herdr could not verify the original exit status. Inspect {manual_attach}. {after_exit}")
            return status

        def discard_retired_status(opened):
            # Keep the exact inode pinned through admission. A refused launch keeps its evidence.
            if not scope.is_file() or not path.exists():
                try:
                    discard_status(status_file, opened, host=options.host)
                except (AgentBoxError, OSError) as exc:
                    print(f"agent-box: could not clean up replaced session exit status: {exc}", file=sys.stderr)

        if checked_exit() == 0:
            retire(agent, key, scope=scope)
            raise AgentBoxError("Herdr: this agent already exited")

        live = False

        def live_sessions(box):
            nonlocal live
            try:
                return tmux_sessions(box, host_root=host_root, strict=True, desktop=True)
            except AgentBoxError as exc:
                if box:
                    try:
                        current = runtime.inspect_workspace_container(box)
                        if current is None or (current.get("Id") == record["container"] and not box_running(current)):
                            live = False
                            return []
                    except AgentBoxError:
                        pass
                raise AgentBoxError(f"Herdr could not verify the live pane; use {manual_attach}: {exc}") from exc

        box = None
        if options.host:
            names = live_sessions(None)
        else:
            runtime.host_podman.require()
            box = record["container"]
            current = runtime.inspect_workspace_container(runtime.workspace_container_name(workspace))
            live = box_running(current)
            if live:
                labels = current.get("Config", {}).get("Labels", {})
                original = current.get("Id") == box
                base_label = (runtime.WORKSPACE_CONTAINER_BASE_CONFIG_LABEL if original
                              else runtime.WORKSPACE_CONTAINER_RECOVERY_CONFIG_LABEL)
                expected = record["box_shape"][0] if original else record["recovery_config_hash"]
                if (labels.get(runtime.WORKSPACE_CONTAINER_LABEL) != "true"
                        or labels.get(runtime.WORKSPACE_CONTAINER_WORKSPACE_LABEL) != runtime.workspace_identity(workspace)
                        or labels.get(base_label) != expected
                        or labels.get(runtime.WORKSPACE_CONTAINER_EXTRA_MOUNTS_LABEL) != record["box_shape"][1]):
                    raise AgentBoxError(f"Herdr recovery: another box occupies this workspace; inspect {attach}")
                runtime.protect_container_mounts(current)
            # A compatible replacement can satisfy cold launch settings, but
            # only the original container can still own this pane.
            names = live_sessions(box) if live and current.get("Id") == box else []
        if name in names:
            observe(key, record)
            publish(key, workspace.cwd)
            for retry in range(4):
                try:
                    rc = (runtime.host_session_main([name], workspace_root=options.workspace, preserve_status=True,
                                                    recovery_scope=scope)
                          if options.host else runtime.attach_main([name], options.workspace, observe_desktop=False,
                                                                  container_id=box, recovery_scope=scope))
                except (AgentBoxError, OSError, subprocess.SubprocessError) as exc:
                    if box:
                        live = box_running(runtime.inspect_workspace_container(box))
                    if (not box or live) and name in live_sessions(box):
                        raise AgentBoxError(f"Herdr could not reattach ({exc}). Use {manual_attach}") from exc
                    rc = 1
                ended = checked_exit(finish=True)
                if ended == 0:
                    return 0
                if not scope.is_file() or not path.exists():
                    # A detached observer can retire the plan after the first status read.
                    if ended is None:
                        ended = checked_exit(finish=True)
                    return rc if ended is None else ended
                if ended is not None:
                    break
                if box:
                    live = box_running(runtime.inspect_workspace_container(box))
                if (box and not live) or name not in live_sessions(box):
                    break
                # A normal detach returns zero. A lost exec can recur, even after
                # a successful reattach, while the same Core terminal and pane survive.
                if not rc:
                    return rc
                info = terminal_info(record["socket"], record["terminal"])
                if info.get("state") != "live" or info.get("created_ms") != record["created_ms"]:
                    return rc
                if retry < 3:
                    time.sleep(0.1 * (2 ** retry))
            else:
                raise AgentBoxError(f"Herdr could not reattach after repeated client failures; use {manual_attach}")
        # The recorder writes before tmux drops the pane. Recheck in that order
        # so a clean quit during session discovery cannot turn into a new launch.
        ended = checked_exit()
        if ended == 0:
            retire(agent, key, scope=scope)
            raise AgentBoxError("Herdr: this agent already exited")

        def restart_refused(reason):
            if ended is None:
                return AgentBoxError(f"{reason}. Inspect {manual_attach}. {after_exit}")
            return AgentBoxError(f"{reason}. In the original worktree, {manual_action}.")

        try:
            identity, binding_policy, stamp = read_binding(agent, key)
        except (OSError, ValueError):
            identity, binding_policy, stamp = None, None, None
        if not identity and ended is not None:
            diagnostic = startup_diagnostic(options.host, original_root, agent, record["api_provider"])
            raise AgentBoxError(f"Herdr has no confirmed conversation for exit status {ended}. {diagnostic}")
        if record["api_provider"]:
            raise restart_refused("Herdr: the external provider has no automatic conversation resume")
        if policy(config) != record["policy"]:
            raise restart_refused("Herdr recovery: launch settings changed")
        if not allow_cold or not identity or not record["cold"] or (not options.host and not live and record["extra_mounts"]):
            raise restart_refused("Herdr cannot safely restore this conversation automatically")
        if options.host or box_running(runtime.inspect_workspace_container(record["container"])):
            try:
                exited = original_exited(stamp, record["container"])
            except (OSError, subprocess.SubprocessError):
                exited = False
            if not exited:
                raise AgentBoxError(f"Herdr cannot confirm the original provider exited. Inspect {manual_attach}. {after_exit}")
        # The process may have exited while we were verifying it. An active
        # recorder owns this lock until its final status is on disk.
        if checked_exit(cold=True) == 0:
            retire(agent, key, scope=scope)
            raise AgentBoxError("Herdr: this agent already exited")
        # Keep the old record locked until the new publisher takes ownership. A refused
        # box admission can be retried because no provider process has started yet.
        resume_args = [RESUME_SELECTOR[agent], identity]
        if agent == "mcode" and "mcode_profile" in record:
            mcode.check_profile(record["mcode_profile"])
            resume_args[:0] = ["--profile", record["mcode_profile"]]
        previous = _replacing.set({**record, "key": key, "scope": scope, "binding_policy": binding_policy, "session": identity,
                                   "release_status": recorder.close})
        try:
            if options.host:
                return runtime.host_main(agent, resume_args, options)
            try:
                runtime.runtime_main([agent, *resume_args], paths.PACKAGE_ROOT, options)
            except WorkspaceAppeared:
                runtime.runtime_main([agent, *resume_args], paths.PACKAGE_ROOT, options)
        finally:
            _replacing.reset(previous)
