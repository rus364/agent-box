"""Launch conventions for the bundled Antigravity CLI."""

import hashlib
import os
import re
import shlex
import subprocess
from pathlib import Path
from typing import NamedTuple

from . import paths
from .errors import AgentBoxError

BINARY = "/usr/local/bin/agy"
INSTALL_ROOT = Path("/opt/agent-box-agy")
MIN_VERSION = (1, 5, 30)
STATE_UNAVAILABLE = ("This box has no Antigravity CLI state. Save active sessions, run agent-box stop on the host, "
                     "then create the box with agent-box agy or agent-box --agy-state shell.")

COMMANDS = frozenset({
    "acp", "agent", "agents", "changelog", "conversations", "help", "install", "login", "logout",
    "mcp", "mic-serve", "models", "plugin", "plugins", "remote-control", "update", "usage",
})
VALUE_OPTIONS = frozenset({
    "add-dir", "agent", "conversation", "r", "resume", "effort", "input-format", "json-schema",
    "log-file", "mode", "model", "output-format", "print-timeout", "project", "i",
    "prompt-interactive", "settings", "dir", "addr", "app-data-dir", "app_data_dir", "cli_dir_name",
    "cli_log_file", "cloud_code_endpoint", "gemini-dir", "gemini_dir", "ide-mcp-port",
    "ide_mcp_port", "override_user_agent_name",
})


class Invocation(NamedTuple):
    command: str | None
    info: bool
    batch: bool
    json: bool
    acp_login: bool


def invocation(args):
    """Classify the launch without consuming the CLI's arguments."""
    command = output_format = None
    info = batch = json_output = acp_login = positional = False
    options = iter(args)
    for arg in options:
        if arg == "--":
            break
        if not arg.startswith("-") or arg == "-":
            if command is None:
                if positional or batch or arg not in COMMANDS:
                    positional = True
                else:
                    command = arg
            elif command == "acp":
                # ACP has no positional input; leave further tokens to the CLI.
                break
            continue
        option, equals, value = arg.partition("=")
        name = option.removeprefix("--") if option.startswith("--") else option[1:]
        if name in VALUE_OPTIONS:
            if not equals:
                value = next(options, None)
            if name == "output-format":
                output_format = value
        elif not equals or value in {"1", "t", "T", "true", "TRUE", "True"}:
            info |= name in {"help", "h", "version"}
            batch |= name in {"p", "print", "prompt"}
            json_output |= name == "json"
            acp_login |= command == "acp" and name == "login"
    return Invocation(command, info or command == "help", batch,
                      json_output or output_format in {"json", "stream-json"}, acp_login)


def interactive(args, *, batch=False):
    call = invocation(args)
    if call.info:
        return False
    if call.command is None:
        return (batch and call.batch) or not (call.batch or call.json)
    return batch and call.command == "acp" and not call.acp_login


def use_tty(args, *, stderr_terminal):
    """Keep provider diagnostics out of batch, JSON and ACP output."""
    call = invocation(args)
    if call.batch or call.json or (call.command == "acp" and not call.acp_login):
        return False
    return stderr_terminal or (call.command is None and not call.info)


def check_bundled_command(args):
    call = invocation(args)
    if call.command in {"install", "update"} and not call.info:
        raise AgentBoxError("Antigravity CLI is bundled with the workspace image. Run agent-box update "
                            "or agent-box build and restart the box.")


def check_image_mounts(destinations):
    """A bind must not replace the image-owned shim or payload."""
    for destination in map(Path, destinations):
        if any(destination.is_relative_to(path) or path.is_relative_to(destination)
               for path in (Path(BINARY), INSTALL_ROOT)):
            raise AgentBoxError(f"Mount at {destination} overlaps the bundled Antigravity CLI runtime. "
                                "Choose a narrower workspace or mount.")


def mount_entries(mountinfo):
    for line in mountinfo.read_bytes().splitlines():
        fields = line.split(b" ", 6)
        if len(fields) > 5:
            destination = re.sub(rb"\\([0-3][0-7]{2})", lambda match: bytes([int(match[1], 8)]), fields[4])
            yield Path(os.fsdecode(destination)), fields[5].split(b",")


def check_local_image_mounts(mountinfo=Path("/proc/self/mountinfo")):
    try:
        check_image_mounts(path for path, _ in mount_entries(mountinfo) if path != Path("/"))
    except OSError as exc:
        raise AgentBoxError(f"Cannot verify mounts for the bundled Antigravity CLI runtime: {exc}") from exc


def state_mounted(mountinfo=Path("/proc/self/mountinfo")):
    try:
        return any(path == paths.CONTAINER_AGY_ROOT and b"rw" in flags for path, flags in mount_entries(mountinfo))
    except OSError as exc:
        raise AgentBoxError(f"Cannot verify the Antigravity CLI state mount: {exc}") from exc


def container_args(args, *, bypass_permissions=False):
    flags = args[:args.index("--")] if "--" in args else args
    call = invocation(args)
    session = call.command is None or (call.command == "acp" and not call.acp_login)
    if (bypass_permissions and session and not call.info
            and not any(arg.partition("=")[0] == "--dangerously-skip-permissions" for arg in flags)):
        return ["--dangerously-skip-permissions", *args]
    return args


def api_key_billing(environ=None):
    from .atomicio import parse_shared_json, read_shared_file
    env = os.environ if environ is None else environ
    if not env.get("GEMINI_API_KEY"):
        return False
    path = paths.agy_settings_path()
    try:
        contents, _ = read_shared_file(path)
        data = parse_shared_json(contents) if contents is not None else {}
    except (OSError, ValueError) as exc:
        raise AgentBoxError(f"Cannot read Antigravity billing mode from {path}") from exc
    return isinstance(data, dict) and data.get("modelProvider") == "gemini"


def oauth_file_fingerprints(root):
    from .atomicio import read_shared_file

    tokens = []
    for path in paths.agy_oauth_paths(root):
        contents, _ = read_shared_file(path)
        if contents and contents.strip():
            tokens.append([path.name, hashlib.sha256(contents).hexdigest()])
    return tokens


def oauth_status_fingerprint(executable, environment):
    from .host_k3s import probe_environment

    try:
        result = subprocess.run([executable, "login", "--status"], env=probe_environment(environment),
                                stdin=subprocess.DEVNULL, capture_output=True, timeout=5)
        status = result.stdout.strip()
        if result.returncode == 0 and re.fullmatch(rb"Signed in as [^\s@]+@[^\s@]+ \(Google OAuth\)\.", status):
            return hashlib.sha256(status).hexdigest()
    except (OSError, subprocess.SubprocessError):
        pass
    return None


def login_environment(args, environ):
    from .links import SOCKET_ENV

    call = invocation(args)
    socket = environ.get(SOCKET_ENV)
    if (call.command == "login" and not call.info and "--status" not in args and socket and Path(socket).is_socket()
            and not (environ.get("DISPLAY") or environ.get("WAYLAND_DISPLAY"))):
        # agy requires a graphical display even when BROWSER uses the link broker.
        return {**environ, "DISPLAY": ":0"}
    return environ


def managed_binary(provider):
    if provider == "agy":
        from . import runtime
        if runtime.inside_box() and runtime.KEEPER_PATH.is_file():
            return BINARY
    return provider


def version_command():
    return f"/usr/bin/env -i PATH=/usr/bin:/bin {shlex.quote(BINARY)} --version"


def probe_image(container=None, cwd=None):
    """Publish the image version and a clean pane baseline in one exec."""
    prefix = ["podman", "exec", f"--workdir={cwd}", container] if container else []
    error = ("Run agent-box update or agent-box build, then save active sessions, "
             "run agent-box stop on the host and relaunch.")
    try:
        probe = subprocess.run(
            [*prefix, "/bin/sh", "-c",
             f'version=$({version_command()}) && printf "%s\\0" "$version" && exec /usr/bin/env -0'],
            **({} if container else {"env": {"PATH": os.defpath}}),
            stdin=subprocess.DEVNULL, capture_output=True, timeout=15,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise AgentBoxError(f"Could not check Antigravity CLI in the workspace: {exc}. {error}") from exc
    version, _, environment = probe.stdout.partition(b"\0")
    match = re.fullmatch(rb"([0-9]{1,9})\.([0-9]{1,9})\.([0-9]{1,9})(?:[-+][0-9A-Za-z.+-]+)?", version)
    if probe.returncode or not environment.endswith(b"\0") or not match:
        raise AgentBoxError(f"Workspace Antigravity CLI is missing or failed its version check. {error}")
    if tuple(map(int, match.groups())) < MIN_VERSION:
        minimum = ".".join(map(str, MIN_VERSION))
        raise AgentBoxError(f"Workspace Antigravity CLI {os.fsdecode(version)} is older than {minimum}. {error}")
    return os.fsdecode(version), dict(os.fsdecode(item).split("=", 1) for item in environment.split(b"\0") if item)


def check_image(container=None, cwd=None):
    if container is None and managed_binary("agy") == BINARY:
        check_local_image_mounts()
    return probe_image(container, cwd)[1]
