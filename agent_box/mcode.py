"""Launch conventions for the bundled MiniMax Code CLI."""

import os
import re
import subprocess
from pathlib import Path
from typing import NamedTuple

from . import image_build
from .errors import AgentBoxError
from .paths import expand_user

MIN_VERSION = (0, 8, 8)
IMAGE_VERSION = "0.8.9"
VERSION_REQUIREMENT = f"{'.'.join(map(str, MIN_VERSION))} or newer"
# Pinned local catalog. provider list --json reports no models for built-in accounts.
BUILTIN_MODELS = ("minimax/MiniMax-M4", "minimax/MiniMax-M3.1-Flash", "minimax/MiniMax-M3")
EFFORTS = ("default", "low", "medium", "high", "xhigh", "max")


def model_error(model, effort):
    base, marker, variant = model.partition("#")
    if base not in BUILTIN_MODELS or marker and variant != "thinking":
        return "Choose a built-in MiniMax model with automatic thinking or #thinking"
    if effort not in EFFORTS or base == "minimax/MiniMax-M3" and effort != "default":
        return f"{base} does not support this effort, use default"
    return None

BINARY = "/usr/local/bin/mcode"
BROKER = "__MAVIS_MCODE_TOOLS_BROKER_ENDPOINT"
STATE_UNAVAILABLE = ("This box has no forwarded MiniMax profiles. Save active sessions, run agent-box stop on the host, "
                     "and relaunch to recreate the box.")


def auth_unavailable_error(profile="default"):
    """Explain when the profile is mounted without its host auth/ directory."""
    return (f"MiniMax profile {profile!r} is mounted in this box without its host auth/ directory "
            "(it may be dangling, not a directory, or a protected symlink target on the host). "
            "Fix the host auth/ path and check the host launch warning.")


def profile_unavailable_error(profile="default"):
    """Name the missing profile when a box was created before a named profile existed."""
    if profile == "default":
        return STATE_UNAVAILABLE
    return (f"This box does not mount MiniMax profile {profile!r}. Save active sessions, run agent-box stop on the host, "
            "and relaunch to recreate the box with current native profiles.")


def profile_mount_error(profile="default", mountinfo=Path("/proc/self/mountinfo")):
    """Distinguish an old box from a profile whose host auth/ directory was omitted."""
    if auth_unmounted(profile, mountinfo):
        return auth_unavailable_error(profile)
    return profile_unavailable_error(profile)

COMMANDS = frozenset({
    "acp", "app", "app-server", "exec", "init", "login", "logout",
    "mcp", "plugin", "ppt", "provider", "update",
})
VALUE_OPTIONS = frozenset({
    "--auth-mode", "--data-dir", "--listen", "--sock", "--state-file", "--workspace",
    "-m", "-o", "--connection", "--env", "--lane", "--marketplace", "--plugin", "--ref", "--request",
    "--advisor", "--api-format", "--api-key-env", "--append-system-prompt",
    "--append-system-prompt-file", "--base-url", "--config", "--context-limit", "--cwd",
    "--diagnostics-dir", "--effort", "--file", "--input", "--input-format", "--max-steps",
    "--mode", "--model", "--name", "--output-format", "--output-last-message",
    "--output-limit", "--output-schema", "--permission", "--profile", "--prompt-mode",
    "--region", "--resume", "--system-prompt", "--system-prompt-file", "--timeout", "--tui-mode",
})
INFO_OPTIONS = frozenset({"--help", "-h", "--version", "-V"})
DATA_ENV = "MINIMAX_DATA_DIR"
PROFILE_DIR_ENV = "AGENT_BOX_MCODE_PROFILE_DIR"
SAVED_DATA = "AGENT_BOX_MCODE_DATA_DIR"
SAVED_REGION = "AGENT_BOX_MCODE_REGION"
#: Every name a session keeps its account selection under.
ACCOUNT_ENV = frozenset({DATA_ENV, "MAVIS_DATA_DIR", "MAVIS_REGION", SAVED_DATA, SAVED_REGION})
SCOUT_PID = "AGENT_BOX_MCODE_SCOUT_PID"


def remember_account(env):
    """Bash strips the native directory aliases, region and child-selection marker."""
    for key in (SAVED_DATA, SAVED_REGION):
        env.pop(key, None)
    from .external_launch import BASELINE_ENV
    if env.get(BASELINE_ENV):
        return
    for name in (DATA_ENV, "MAVIS_DATA_DIR"):
        if env.get(name):
            env[SAVED_DATA] = env[name]
            break
    if env.get("MAVIS_REGION"):
        env[SAVED_REGION] = env["MAVIS_REGION"]


def restore_account(env):
    """Restore inherited choices before applying explicit nested launch settings."""
    from .external_launch import BASELINE_ENV
    if not env.get(BROKER) or env.get(BASELINE_ENV):
        return
    directory = env.pop(SAVED_DATA, None)
    region = env.pop(SAVED_REGION, None)
    if directory and DATA_ENV not in env and "MAVIS_DATA_DIR" not in env:
        env[DATA_ENV] = directory
        env["__MAVIS_RUNTIME_MANAGED"] = "1"
    if region:
        env.setdefault("MAVIS_REGION", region)


class ProfileError(AgentBoxError):
    """A selection diagnostic safe to show before any account is read."""


class Invocation(NamedTuple):
    command: str | None
    subcommand: str | None
    profile: str | None
    info: bool
    json: bool
    data_dir: str | None
    daemon_action: str | None


def invocation(args):
    """Read launch metadata without taking ownership of the CLI's arguments."""
    command = subcommand = profile = data_dir = daemon_action = None
    info = json_output = False
    index = 0
    while index < len(args):
        arg = args[index]
        if arg == "--":
            # Commander still dispatches positional app-server subcommands
            # across the separator, including "daemon -- start".
            if command == "app-server" or (command is None and index + 1 < len(args)
                                           and args[index + 1] == "app-server"):
                index += 1
                continue
            break
        option, equals, value = arg.partition("=")
        index += 1
        if not equals and option in VALUE_OPTIONS:
            if index == len(args):
                break
            value = args[index]
            index += 1
        elif arg in {"--session", "--project"} and index < len(args) and not args[index].startswith("-"):
            index += 1
        if option == "--profile":
            profile = value
        elif option == "--data-dir" and command == "app-server":
            data_dir = value
        elif arg == "--json":
            json_output = True
        elif arg in INFO_OPTIONS:
            info = True
        elif not arg.startswith("-"):
            if command is None:
                command = arg
            elif subcommand is None:
                subcommand = arg
                if command == "app-server" and arg in {"proxy", "daemon"}:
                    data_dir = None  # Nested commands only honor their own --data-dir.
            elif command == "app-server" and subcommand == "daemon" and daemon_action is None:
                daemon_action = arg
    return Invocation(command if command in COMMANDS else None, subcommand, profile, info, json_output,
                      data_dir, daemon_action)


def check_lifetime(args):
    call = invocation(args)
    if not call.info and call.daemon_action not in (None, "version", "status", "stop"):
        raise AgentBoxError("A detached MiniMax daemon would outlive the data directory lock. "
                            "Run mcode app-server --foreground with --stdio or --listen instead.")


def check_bundled_command(args):
    call = invocation(args)
    if call.command == "update" and not call.info:
        raise AgentBoxError("MiniMax Code is bundled with the workspace image. Run agent-box build and restart the box.")


def check_image_mounts(destinations):
    """A matching version does not authenticate an executable supplied by a bind."""
    protected = (Path(BINARY), Path("/usr/local/bin/mcode-tools"), Path("/usr/bin/node"),
                 Path("/bin/node"), Path("/opt/agent-box-mcode"))
    for destination in map(Path, destinations):
        if any(destination.is_relative_to(path) or path.is_relative_to(destination) for path in protected):
            raise AgentBoxError(f"Mount at {destination} overlaps the bundled MiniMax Code runtime. "
                                "Choose a narrower workspace or mount.")


def check_local_image_mounts(mountinfo=Path("/proc/self/mountinfo")):
    """Inspect mounts in the launch's namespace, excluding the workspace rootfs."""
    try:
        entries = mountinfo.read_bytes().split(b"\n")
    except OSError as exc:
        raise AgentBoxError(f"Cannot verify mounts for the bundled MiniMax Code runtime: {exc}") from exc
    destinations = []
    for entry in entries:
        fields = entry.split(b" ", 5)
        if len(fields) > 4:
            path = re.sub(rb"\\([0-3][0-7]{2})", lambda match: bytes([int(match[1], 8)]), fields[4])
            if path != b"/":
                destinations.append(os.fsdecode(path))
    check_image_mounts(destinations)


def _mount_destinations_rw(mountinfo=Path("/proc/self/mountinfo")):
    """Return rw bind destinations from mountinfo, unescaping octal sequences."""
    try:
        entries = mountinfo.read_bytes().split(b"\n")
    except OSError as exc:
        raise AgentBoxError(f"Cannot verify the MiniMax profile mount: {exc}") from exc
    result = set()
    for entry in entries:
        fields = entry.split(b" ", 6)
        if len(fields) > 5 and b"rw" in fields[5].split(b","):
            path = re.sub(rb"\\([0-3][0-7]{2})", lambda match: bytes([int(match[1], 8)]), fields[4])
            result.add(os.fsdecode(path))
    return result


def profile_mounted(profile="default", mountinfo=Path("/proc/self/mountinfo")):
    """Require both the private profile dir and the host auth bind mount to be rw."""
    from . import paths
    home = paths.mcode_profile_home(profile)
    mounted = _mount_destinations_rw(mountinfo)
    return str(home) in mounted and str(home / "auth") in mounted


def auth_unmounted(profile="default", mountinfo=Path("/proc/self/mountinfo")):
    """True when the private profile dir is mounted rw without its host auth/ bind."""
    from . import paths
    home = paths.mcode_profile_home(profile)
    try:
        mounted = _mount_destinations_rw(mountinfo)
    except AgentBoxError:
        return False
    return str(home) in mounted and str(home / "auth") not in mounted


def profiles_mounted():
    """Linux bind mounts may share the parent filesystem's device number."""
    return profile_mounted("default")


def forwarded_profiles(extra_profiles=()):
    """Return the default profile, every existing named native MiniMax profile, and any requested ones."""
    from . import paths
    profiles = ["default"]
    seen = {"default"}
    if paths.MCODE_PROFILES_HOME.is_dir():
        for name in sorted(set(paths.mcode_profile_names())):
            if name in seen:
                continue
            try:
                check_profile(name)
            except AgentBoxError:
                continue
            home = paths.mcode_profile_home(name)
            try:
                if home.is_dir() and home.resolve(strict=True).is_dir():
                    profiles.append(name)
                    seen.add(name)
            except (OSError, RuntimeError):
                continue
    for name in extra_profiles:
        if not name or name in seen:
            continue
        check_profile(name)
        profiles.append(name)
        seen.add(name)
    return profiles


def auth_source_status(profile, *, protected_sources=(), reserved_destinations=(), protected_writable_sources=()):
    """Return ``(path, None)`` for a safe host auth/ directory, or ``(None, reason)``.

    A user-owned symlinked auth/ directory is resolved and checked against the
    same mount boundaries as other binds so dotfiles setups keep working.
    """
    from . import mounts, paths
    home = paths.mcode_profile_home(profile)
    try:
        resolved_home = home.resolve(strict=True) if home.is_symlink() else home
    except FileNotFoundError:
        return None, "profile symlink target does not exist"
    except (OSError, RuntimeError) as exc:
        detail = exc.strerror if isinstance(exc, OSError) and exc.strerror else str(exc)
        return None, f"cannot resolve profile directory ({detail})"
    if resolved_home.exists() and not resolved_home.is_dir():
        return None, "profile path is not a directory"
    auth = resolved_home / "auth"
    try:
        if auth.is_symlink():
            try:
                resolved_auth = auth.resolve(strict=True)
            except FileNotFoundError:
                return None, "symlink target does not exist"
            except (OSError, RuntimeError) as exc:
                detail = exc.strerror if isinstance(exc, OSError) and exc.strerror else str(exc)
                return None, f"cannot resolve symlink ({detail})"
            if not resolved_auth.is_dir():
                return None, "symlink target is not a directory"
            if resolved_auth.stat().st_uid != os.getuid():
                return None, "symlink target is not owned by the current user"
            resolved_profile = resolved_home.resolve()
            if resolved_auth == resolved_profile or resolved_profile in resolved_auth.parents:
                return None, "symlink target overlaps the host MiniMax profile directory"
            source = resolved_auth
        else:
            if auth.exists():
                if not auth.is_dir():
                    return None, "path is not a directory"
                if auth.stat().st_uid != os.getuid():
                    return None, "path is not owned by the current user"
            source = auth
    except OSError as exc:
        detail = exc.strerror or str(exc)
        return None, f"cannot inspect path ({detail})"
    if protected_sources or reserved_destinations or protected_writable_sources:
        try:
            mounts.check_mount_boundaries(
                {home / "auth": (source, False)},
                protected_sources=protected_sources,
                reserved_destinations=reserved_destinations,
                protected_writable_sources=protected_writable_sources,
            )
        except mounts.MountError as exc:
            return None, str(exc)
    return source, None


def auth_source(profile):
    """Return the host auth/ directory for a profile, or None if unsafe to bind."""
    return auth_source_status(profile)[0]


REGION_SYNC_MARKER = ".agent-box-region-sync.json"


def _valid_region_preferences(raw):
    import json
    try:
        prefs = json.loads(raw)
    except (ValueError, UnicodeError, RecursionError):
        return False
    return (isinstance(prefs, dict)
            and type(prefs.get("version")) is int and prefs["version"] == 1
            and isinstance(prefs.get("regions"), dict)
            and prefs["regions"].get("prod") in ("en", "cn"))


def _write_owned_file_at(dir_fd, name, data, mode=0o600):
    """Atomically write a file strictly inside an already-opened directory fd."""
    import contextlib
    import secrets

    for _ in range(16):
        tmp_name = f".agent-box.tmp.{secrets.token_hex(8)}"
        try:
            fd = os.open(tmp_name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, mode, dir_fd=dir_fd)
            break
        except FileExistsError:
            continue
    else:
        raise OSError("could not allocate temporary file")
    try:
        with os.fdopen(fd, "wb") as stream:
            os.fchmod(stream.fileno(), mode)
            stream.write(data)
            stream.flush()
        os.replace(tmp_name, name, src_dir_fd=dir_fd, dst_dir_fd=dir_fd)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp_name, dir_fd=dir_fd)
        raise


def sync_region_preferences(mcode_root, extra_profiles=()):
    """Copy validated host region preferences without overwriting a box-local choice."""
    import hashlib
    import json
    from . import paths
    from .atomicio import read_owned_file
    from .workflow_state import open_directory

    root = Path(mcode_root)
    for profile in forwarded_profiles(extra_profiles=extra_profiles):
        home = paths.mcode_profile_home(profile)
        try:
            resolved_home = home.resolve(strict=True) if home.is_symlink() else home
        except (OSError, RuntimeError):
            continue
        prefs_dir = resolved_home / "preferences"
        try:
            with open_directory(prefs_dir) as dir_fd:
                host_raw = read_owned_file(dir_fd, "mcode-region.json")
        except (OSError, ValueError, AgentBoxError):
            continue
        if host_raw is None or not _valid_region_preferences(host_raw):
            continue
        host_digest = hashlib.sha256(host_raw).hexdigest()
        marker_bytes = (json.dumps({"sha256": host_digest}, indent=2) + "\n").encode("utf-8")
        try:
            if not root.exists():
                root.mkdir(mode=0o700, parents=True, exist_ok=True)
            with open_directory(root) as root_fd:
                try:
                    os.mkdir(profile, 0o700, dir_fd=root_fd)
                except FileExistsError:
                    pass
                with open_directory(profile, parent=root_fd) as profile_fd:
                    try:
                        os.mkdir("preferences", 0o700, dir_fd=profile_fd)
                    except FileExistsError:
                        pass
                    with open_directory("preferences", parent=profile_fd) as dest_fd:
                        box_raw = read_owned_file(dest_fd, "mcode-region.json")
                        marker_raw = read_owned_file(dest_fd, REGION_SYNC_MARKER)
                        if box_raw is None:
                            _write_owned_file_at(dest_fd, "mcode-region.json", host_raw, 0o600)
                            _write_owned_file_at(dest_fd, REGION_SYNC_MARKER, marker_bytes, 0o600)
                            continue
                        box_digest = hashlib.sha256(box_raw).hexdigest()
                        if box_digest == host_digest:
                            continue
                        try:
                            parsed = json.loads(marker_raw) if marker_raw is not None else None
                            recorded = parsed.get("sha256") if isinstance(parsed, dict) else None
                        except (ValueError, UnicodeError, RecursionError):
                            recorded = None
                        if recorded == box_digest:
                            _write_owned_file_at(dest_fd, "mcode-region.json", host_raw, 0o600)
                            _write_owned_file_at(dest_fd, REGION_SYNC_MARKER, marker_bytes, 0o600)
        except (OSError, ValueError, AgentBoxError):
            continue


def interactive(args, *, batch=False):
    call = invocation(args)
    if call.info:
        return False
    if call.command is None:
        return not call.json
    if not batch:
        return False
    if call.command == "acp":
        return call.subcommand != "login"
    if call.command == "app-server":
        return call.subcommand not in {"daemon", "proxy"}
    return call.command in {"exec", "init"}


def use_tty(args, *, stderr_terminal):
    """A Podman PTY folds diagnostics into protocol and JSON output."""
    call = invocation(args)
    if call.json or call.command in {"exec", "acp", "app-server"}:
        return False
    return stderr_terminal or (call.command is None and not call.info)


def account_path(value, cwd):
    """Protect significant edge spaces from the CLI's data directory trim."""
    # Descendants may change directories before a nested --host launch.
    path = str(cwd / expand_user(value))
    return path + "/." if path != path.rstrip() else path


def account_environment(environment, cwd, explicit, *, inherited=None):
    names = (DATA_ENV, "MAVIS_DATA_DIR")
    for name in sorted(names, key=lambda key: explicit.get(key, 0), reverse=True):
        value = environment.get(name, "")
        if value and (name in explicit or value != inherited):
            return {DATA_ENV: account_path(value, cwd)}
    return {}


def selects_native_profile(environment, call):
    """An explicit child profile overrides the parent's managed data directory."""
    return call.profile is not None and environment.get("__MAVIS_RUNTIME_MANAGED") == "1"


def workspace_environment(args, environment, *, cwd=None, explicit=None):
    """Use the workspace's state unless the user explicitly forwards a root."""
    call = invocation(args)
    if call.data_dir:
        return {DATA_ENV: str((cwd or Path.cwd()) / call.data_dir)}
    inherited = environment.get(PROFILE_DIR_ENV)
    if not inherited and selects_native_profile(environment, call):
        # Custom mounts have no workspace profile marker. Bash still restores
        # them as inherited, so only a fresh directory override beats --profile.
        inherited = environment.get(DATA_ENV) or environment.get("MAVIS_DATA_DIR")
    explicit = explicit or {}
    selected = account_environment(environment, cwd or Path.cwd(), explicit, inherited=inherited)
    if selected:
        return selected

    if call.info:
        return {}
    profile = call.profile
    if profile is None:
        if inherited and environment.get(DATA_ENV) == inherited and "MINIMAX_PROFILE" not in explicit:
            from . import paths
            profile = paths.mcode_profile_name(Path(inherited))
            if not profile or inherited != str(paths.mcode_profile_home(profile)):
                raise ProfileError("Invalid inherited MiniMax Code profile directory")
        else:
            profile = environment.get("MINIMAX_PROFILE") or "default"
    check_profile(profile)
    from . import paths
    target = paths.mcode_profile_home(profile)
    return {DATA_ENV: str(target), PROFILE_DIR_ENV: str(target)}


def recovery_arguments(args):
    """Remember the picker profile even when other arguments prevent replay."""
    profile = invocation(args).profile
    if profile is None:
        return args, None
    check_profile(profile)
    # Only a leading selection may accompany an otherwise replayable launch.
    if args[0] == "--profile":
        return args[2:], profile
    if args[0].startswith("--profile="):
        return args[1:], profile
    return args, profile


def check_profile(profile):
    # The same profile becomes a directory name, so validate before crossing
    # into the workspace state or letting the CLI use an alternate path.
    if (not isinstance(profile, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}", profile)
            or ".." in profile or profile.endswith(".")
            or re.fullmatch(r"(?:con|prn|aux|nul|com[1-9]|lpt[1-9])(?:\..*)?", profile, re.I)):
        raise ProfileError("Invalid MiniMax Code profile name")


def native_profile_paths():
    """Inventory names before deciding whether a target is available for cleanup."""
    from . import paths
    for name in paths.mcode_profile_names():
        try:
            check_profile(name)
        except AgentBoxError:
            continue
        yield paths.mcode_profile_home(name)


def managed_binary(provider):
    """A keeper distinguishes admitted workspaces from unrelated development containers."""
    if provider == "mcode":
        from . import runtime
        if runtime.inside_box() and runtime.KEEPER_PATH.is_file():
            return BINARY
    return provider


def version_status(text: str) -> str:
    """There is no upper bound: an update must not disable a working CLI, and each run checks its protocol itself."""
    parts = text.split(".")
    if len(parts) != 3 or not all(re.fullmatch(r"0|[1-9][0-9]{0,8}", part) for part in parts):
        return "malformed"
    version = tuple(map(int, parts))
    return "too_old" if version < MIN_VERSION else "compatible"


def version_error(problem, *, workspace):
    remedy = ("Run agent-box build on the host, save active sessions, run agent-box stop and relaunch."
              if workspace else "Install or update @minimax-ai/code on the host PATH.")
    name = "Workspace MiniMax Code" if workspace else "MiniMax Code"
    return f"{name} {problem}. Requires {VERSION_REQUIREMENT}. {remedy}"


def _checked_version(raw, returncode, *, workspace):
    # Failure reasons are saved. Never copy arbitrary CLI output into them.
    version = raw.strip().decode("ascii", errors="replace")
    status = version_status(version)
    if returncode:
        reported = f", reported {version}" if status != "malformed" else ""
        problem = f"version probe failed (exit {returncode}{reported})"
        if returncode == 127 and not raw:
            problem += ". Check for a missing CLI or Node"
    elif status == "malformed":
        problem = "returned malformed --version output"
    elif status == "too_old":
        problem = f"{version} is too old"
    else:
        return version
    raise AgentBoxError(version_error(problem, workspace=workspace))


def probe_version(binary, *, env, cwd=None, workspace=False):
    try:
        probe = subprocess.run([binary, "--version"], env=env, cwd=cwd, stdin=subprocess.DEVNULL,
                               capture_output=True, timeout=15)
    except FileNotFoundError:
        raise AgentBoxError(version_error("is missing", workspace=workspace)) from None
    except (OSError, subprocess.SubprocessError):
        raise AgentBoxError(version_error("version probe failed", workspace=workspace)) from None
    return _checked_version(probe.stdout, probe.returncode, workspace=workspace)


def probe_image(container=None, cwd=None):
    try:
        raw, returncode, baseline = image_build.probe_cli(BINARY, container, cwd)
    except (OSError, subprocess.SubprocessError):
        raise AgentBoxError(version_error("version probe failed", workspace=True)) from None
    except ValueError:
        raise AgentBoxError(version_error("workspace probe failed", workspace=True)) from None
    return _checked_version(raw, returncode, workspace=True), baseline


def check_image(container=None, cwd=None):
    if container is None and managed_binary("mcode") == BINARY:
        check_local_image_mounts()
    return probe_image(container, cwd)[1]
