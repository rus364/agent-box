"""Launch conventions for the bundled MiniMax Code CLI."""

import os
import re
import shlex
import subprocess
from pathlib import Path
from typing import NamedTuple

from .errors import AgentBoxError
from .paths import CONTAINER_MCODE_ROOT, expand_user

MIN_VERSION = (0, 8, 8)
IMAGE_VERSION = "0.8.9"
VERSION_REQUIREMENT = (f"{'.'.join(map(str, MIN_VERSION))} or newer in the "
                       f"{MIN_VERSION[0]}.{MIN_VERSION[1]}.x line")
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
STATE_UNAVAILABLE = ("This box has no MiniMax profiles. Save active sessions, run agent-box stop on the host, "
                     "then create the box with agent-box mcode or agent-box --mcode-state shell.")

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


def profiles_mounted():
    """Linux bind mounts may share the parent filesystem's device number."""
    target = os.fsencode(CONTAINER_MCODE_ROOT)
    try:
        with open("/proc/self/mountinfo", "rb") as mounts:
            return any(len(parts) > 5 and parts[4] == target and b"rw" in parts[5].split(b",")
                       for parts in map(bytes.split, mounts))
    except OSError as exc:
        raise AgentBoxError(f"Cannot verify the MiniMax profile mount: {exc}") from exc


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


def workspace_environment(root, args, environment, *, cwd=None, explicit=None):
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
            profile = Path(inherited).name
            if inherited != str(root / profile):
                raise ProfileError("Invalid inherited MiniMax Code profile directory")
        else:
            profile = environment.get("MINIMAX_PROFILE") or "default"
    check_profile(profile)
    return {DATA_ENV: str(root / profile), PROFILE_DIR_ENV: str(root / profile)}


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
    """Patch releases can share a CLI contract. A new line needs fresh evidence."""
    parts = text.split(".")
    if len(parts) != 3 or not all(re.fullmatch(r"0|[1-9][0-9]{0,8}", part) for part in parts):
        return "malformed"
    version = tuple(map(int, parts))
    if version < MIN_VERSION:
        return "too_old"
    return "compatible" if version[:2] == MIN_VERSION[:2] else "incompatible"


def version_error(problem, *, workspace):
    remedy = ("Run agent-box build on the host, save active sessions, run agent-box stop and relaunch."
              if workspace else "Install a compatible @minimax-ai/code on the host PATH.")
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
    elif status == "incompatible":
        problem = f"{version} is incompatible"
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
    """Capture the pane baseline first so malformed version output cannot inject environment entries."""
    prefix = ["podman", "exec", f"--workdir={cwd}", container] if container else []
    try:
        probe = subprocess.run(
            [*prefix, "/bin/sh", "-c",
             "/usr/bin/env -0 && printf '\\0' && "
             f"exec /usr/bin/env -i PATH=/usr/bin:/bin {shlex.quote(BINARY)} --version"],
            # Local probes start inside the box. Only the host-side Podman
            # invocation needs its normal environment and returns a pane baseline.
            **({} if container else {"env": {"PATH": os.defpath}}),
            stdin=subprocess.DEVNULL, capture_output=True, timeout=15,
        )
    except (OSError, subprocess.SubprocessError):
        raise AgentBoxError(version_error("version probe failed", workspace=True)) from None
    environment, separator, raw = probe.stdout.partition(b"\0\0")
    if not separator:
        raise AgentBoxError(version_error("workspace probe failed", workspace=True))
    version = _checked_version(raw, probe.returncode, workspace=True)
    return version, dict(os.fsdecode(item).split("=", 1) for item in environment.split(b"\0") if item)


def check_image(container=None, cwd=None):
    if container is None and managed_binary("mcode") == BINARY:
        check_local_image_mounts()
    return probe_image(container, cwd)[1]
