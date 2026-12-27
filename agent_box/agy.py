"""Launch conventions for the bundled Antigravity CLI."""

import contextlib
import hashlib
import json
import os
import re
import shlex
import shutil
import stat
import subprocess
from pathlib import Path
from typing import NamedTuple
from urllib.parse import urlsplit

from . import paths
from .errors import AgentBoxError

BINARY = "/usr/local/bin/agy"
INSTALL_ROOT = Path("/opt/agent-box-agy")
MIN_VERSION = (1, 5, 30)
EFFORTS = ("default", "none", "low", "medium", "high", "xhigh", "max")
EXTERNAL_EFFORTS = tuple(level for level in EFFORTS if level != "none")
EXTERNAL_MODEL = "agent-box-external"
API_KEY_ENV = "GEMINI_API_KEY"
API_URL_ENV = "GOOGLE_GEMINI_BASE_URL"
API_KEY_REQUIRED = "Antigravity Gemini API-key billing requires GEMINI_API_KEY; in a workspace forward it by name"
STATE_UNAVAILABLE = ("This box has no Antigravity CLI state. Save active sessions, run agent-box stop on the host, "
                     "and relaunch to recreate the box.")
KEYRING_SERVICE = "gemini"
KEYRING_USERNAME = "antigravity"
LOGIN_LOOKUP_TIMEOUT = 2
LOGIN_SYNC_MARKER = ".agent-box-oauth-sync.json"

COMMANDS = frozenset({
    "acp", "agent", "agents", "changelog", "conversations", "help", "install", "login", "logout",
    "mcp", "mic-serve", "models", "plugin", "plugins", "remote-control", "update", "usage",
})
PRINT_OPTIONS = frozenset({"p", "print", "prompt"})
INFO_OPTIONS = frozenset({"h", "help", "version"})
INFO_ARGUMENTS = frozenset({"-h", "--help", "--version"})
VALUE_OPTIONS = frozenset({
    "add-dir", "agent", "conversation", "r", "resume", "effort", "input-format", "json-schema",
    "log-file", "mode", "model", "output-format", "print-timeout", "project", "i",
    "prompt-interactive", "settings", "dir", "addr", "app-data-dir", "app_data_dir", "cli_dir_name",
    "cli_log_file", "cloud_code_endpoint", "gemini-dir", "gemini_dir", "ide-mcp-port",
    "ide_mcp_port", "override_user_agent_name",
}) | PRINT_OPTIONS


def _option(arg):
    if arg.startswith("-") and arg != "-":
        return arg.removeprefix("--" if arg.startswith("--") else "-").partition("=")
    return None


def _native_arguments(args):
    """Keep command operands visible even after native option parsing stops."""
    args = iter(args)
    options = first_operand = True
    for arg in args:
        if arg == "--":
            options = False
            yield arg, None
            continue
        option = _option(arg) if options else None
        if option is not None:
            name, equals, value = option
            if name in VALUE_OPTIONS and not equals:
                value = next(args, None)
            option = name, equals, value
        elif first_operand:
            first_operand = False
            # A command found after the separator can still take its own options.
            options |= arg in COMMANDS
        yield arg, option


def native_options(args):
    """Inspect options without mistaking their values or literal prompts for flags."""
    for _, option in _native_arguments(args):
        if option is not None:
            name, _, value = option
            yield name, value


class Invocation(NamedTuple):
    command: str | None
    info: bool
    batch: bool
    json: bool
    acp_login: bool
    listing: bool = False
    no_browser: bool = False

    @property
    def read_only(self):
        return self.info or self.listing

    @property
    def conversation(self):
        return not self.info and (self.command is None or self.command == "acp" and not self.acp_login)


def invocation(args):
    """Classify the launch without consuming the CLI's arguments."""
    command = subcommand = input_format = output_format = None
    info = batch = json_output = acp_login = positional = False
    login_status = no_browser = False
    for arg, option in _native_arguments(args):
        if arg == "--":
            continue
        if option is None:
            if command is None:
                if not positional and arg in INFO_ARGUMENTS:
                    info = True
                elif positional or arg not in COMMANDS:
                    positional = True
                else:
                    command = arg
            elif command == "acp":
                # ACP has no positional input; leave further tokens to the CLI.
                break
            elif subcommand is None:
                subcommand = arg
            continue
        name, equals, value = option
        if name in PRINT_OPTIONS:
            batch = True
            # Native help and version still win when passed as separate tokens.
            info |= not equals and value in INFO_ARGUMENTS
        elif name == "input-format":
            input_format = value
        elif name == "output-format":
            output_format = value
        elif name in VALUE_OPTIONS:
            continue
        elif not equals or value in {"1", "t", "T", "true", "TRUE", "True"}:
            info |= name in INFO_OPTIONS
            json_output |= name == "json"
            acp_login |= command == "acp" and name == "login"
            login_status |= command == "login" and name == "status"
            no_browser |= name == "no-browser"
    listing = (
        login_status
        or (command in {"models", "conversations", "agents", "changelog", "usage"} and subcommand in (None, "list"))
        or (command in {"mcp", "plugin", "plugins", "agent"} and subcommand == "list")
    )
    batch |= command is None and input_format == output_format == "stream-json"
    return Invocation(command, info or command == "help", batch,
                      json_output or output_format in {"json", "stream-json"}, acp_login, listing, no_browser)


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
    if (bypass_permissions and invocation(args).conversation
            and not any(name == "dangerously-skip-permissions" for name, _ in native_options(args))):
        return ["--dangerously-skip-permissions", *args]
    return args


def workflow_git_candidate(args):
    call = invocation(args)
    return (not call.info and call.command is None
            and not any(name in {"settings", "project", "remote-agent", "new-project"}
                        for name, _ in native_options(args)))


def linked_git_directory(marker, environment, *, visible=lambda path: True):
    """Verify both ends of the link and return the common and worktree Git directories."""
    if marker.is_dir() and not marker.is_symlink():
        return None

    def checked(path, mode, *, write=True):
        info = path.lstat()
        if (path.resolve(strict=True) != path or not mode(info.st_mode)
                or info.st_uid != os.getuid() or (stat.S_ISREG(info.st_mode) and info.st_nlink != 1)):
            raise ValueError
        if info.st_mode & 0o022:
            raise AgentBoxError(
                f"Antigravity cannot share linked-worktree Git metadata. {str(path)!r} "
                f"allows group or other writes (mode {stat.S_IMODE(info.st_mode):04o}). "
                "Inspect it on the host. If you trust it and intend private use, run chmod go-w -- PATH "
                "on that entry and relaunch."
            )
        if not visible(path) or not os.access(path, os.R_OK | (os.W_OK if write else 0)):
            raise ValueError
        return info

    def read(path):
        expected = checked(path, stat.S_ISREG, write=False)
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, "rb") as stream:
            info = os.fstat(stream.fileno())
            if not os.path.samestat(expected, info) or info.st_ctime_ns != expected.st_ctime_ns or info.st_size > 8192:
                raise ValueError
            line = stream.read(8193).rstrip(b"\r\n")
            if os.fstat(fd).st_ctime_ns != info.st_ctime_ns:
                raise ValueError
        if not line or any(c in line for c in (b"\r", b"\n", b"\0")):
            raise ValueError
        return os.fsdecode(line)

    def target(pointer, value):
        path = pointer.parent / value
        normalized = Path(os.path.normpath(path))
        if path.resolve(strict=True) != normalized:
            raise ValueError
        return normalized

    try:
        if any(name in environment for name in (
            "GIT_DIR", "GIT_COMMON_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_OBJECT_DIRECTORY",
            "GIT_ALTERNATE_OBJECT_DIRECTORIES", "GIT_NAMESPACE", "GIT_CONFIG_PARAMETERS", "GIT_CONFIG_COUNT",
        )):
            raise ValueError
        pointer = read(marker)
        if not pointer.startswith("gitdir: "):
            raise ValueError
        gitdir = target(marker, pointer.removeprefix("gitdir: "))
        if gitdir.parent.name != "worktrees":
            raise ValueError
        common = gitdir.parent.parent
        common_pointer = gitdir / "commondir"
        if (common.name != ".git" or common.is_relative_to(marker.parent)
                or target(common_pointer, read(common_pointer)) != common):
            raise ValueError
        for directory in (common, common / "refs", common / "objects", gitdir.parent, gitdir):
            checked(directory, stat.S_ISDIR)
        for path in (common / "HEAD", common / "config", gitdir / "HEAD"):
            checked(path, stat.S_ISREG)
        for path in (gitdir / "index", common / "packed-refs"):
            if os.path.lexists(path):
                checked(path, stat.S_ISREG)
        backlink = gitdir / "gitdir"
        if (target(backlink, read(backlink)) != marker
                or any(os.path.lexists(common / name) for name in (
                    "commondir", "gitdir", "objects/info/alternates", "objects/info/http-alternates",
                ))):
            raise ValueError
        return common, gitdir
    except AgentBoxError:
        raise
    except (OSError, RuntimeError, ValueError):
        raise AgentBoxError("Antigravity could not verify writable linked-worktree Git metadata. "
                            "Use a host launch with an ordinary linked worktree or explicitly share "
                            "its common .git directory with write access.") from None


def workflow_git_defaults(gitdir, *, container=False):
    # agy can start terminals with umask 0000. An unconditional override would
    # also be saved by git init and git clone in unrelated repositories.
    package = paths.CONTAINER_LAUNCHER_ROOT / "agent_box" if container else paths.PACKAGE_ROOT
    # Git treats the gitdir condition as a glob, even for an absolute path.
    pattern = re.sub(r"([\\*?\[])", r"\\\1", str(gitdir))
    return {"AGENT_BOX_AGY_GIT_DIR": str(gitdir), "GIT_CONFIG_COUNT": "1",
            "GIT_CONFIG_KEY_0": f"includeIf.gitdir:{pattern}.path",
            "GIT_CONFIG_VALUE_0": str(package / "agy-git.conf")}


def clear_workflow_git_defaults(environment):
    """Remove only our unchanged include before a child launch or managed role."""
    if gitdir := environment.get("AGENT_BOX_AGY_GIT_DIR"):
        defaults = workflow_git_defaults(gitdir)
        if defaults.items() <= environment.items():
            for name in defaults:
                del environment[name]


def workflow_git_args(args, directory):
    flag = str(directory)
    if ("add-dir", flag) in native_options(args):
        return args
    return ["--add-dir", flag, *args]


def native_settings():
    from .atomicio import parse_shared_json, read_shared_file

    path = paths.agy_settings_path()
    try:
        contents, _ = read_shared_file(path)
        data = parse_shared_json(contents) if contents is not None else {}
        if not isinstance(data, dict):
            raise ValueError
    except (OSError, ValueError) as exc:
        raise AgentBoxError(f"Cannot read Antigravity billing mode from {path}") from exc
    return data


def native_model_provider(settings=None):
    provider = (native_settings() if settings is None else settings).get("modelProvider")
    if provider not in (None, "antigravity", "gemini"):
        raise AgentBoxError("Unsupported Antigravity modelProvider; select Google sign-in or Gemini API-key billing")
    return provider


def custom_model_aliases(settings):
    custom = settings.get("customModelsConfig")
    models = custom.get("customModels") if isinstance(custom, dict) else None
    return frozenset(models) if isinstance(models, dict) else frozenset()


def api_key_billing(environ=None):
    env = os.environ if environ is None else environ
    return bool(env.get(API_KEY_ENV)) and native_model_provider() == "gemini"


def native_api_key(config, environment, *, bundled):
    """Resolve only the Gemini key from the restored built-in environment."""
    policy = config.box.env.overlay(environ=environment)
    if API_KEY_ENV in policy.set:
        return policy.set[API_KEY_ENV]
    # Snapshots retain grant names, with the launch's winning value in env.
    if bundled and API_KEY_ENV not in policy.forward and API_KEY_ENV not in getattr(config, "_env_forward", ()):
        return None
    return environment.get(API_KEY_ENV)


def oauth_file_fingerprints(root):
    from .atomicio import read_shared_file

    tokens = []
    for path in paths.agy_oauth_paths(root):
        contents, _ = read_shared_file(path)
        if contents and contents.strip():
            tokens.append([path.name, hashlib.sha256(contents).hexdigest()])
    return tokens


def parse_login(raw):
    """Validate an Antigravity OAuth payload without ever exposing its contents."""
    try:
        doc = json.loads(raw)
    except (ValueError, UnicodeError, RecursionError):
        return None
    if not isinstance(doc, dict):
        return None
    token = doc.get("token")
    if not isinstance(token, dict):
        return None
    if not any(isinstance(token.get(field), str) and token[field] for field in ("access_token", "refresh_token")):
        return None
    return doc


def _account_digest(doc):
    email = doc.get("id_token_email")
    if isinstance(email, str) and email.strip():
        return hashlib.sha256(email.strip().casefold().encode("utf-8")).hexdigest()
    return None


def _token_expiry(doc):
    import datetime
    import math

    value = doc.get("token", {}).get("expiry")
    if type(value) in (int, float) and math.isfinite(value):
        return float(value)
    if isinstance(value, str) and value.strip():
        try:
            parsed = datetime.datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
        except ValueError:
            return None
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=datetime.timezone.utc)
        return parsed.timestamp()
    return None


def _has_session_bus(environ):
    if environ.get("DBUS_SESSION_BUS_ADDRESS"):
        return True
    try:
        return (paths.HOST_RUNTIME_DIR / "bus").is_socket()
    except OSError:
        return False


def read_keyring_login(*, timeout=LOGIN_LOOKUP_TIMEOUT, environ=None):
    """Read the Secret Service login without prompting to unlock or blocking launch.

    Checking Locked via busctl first is mandatory: secret-tool alone can block on
    a desktop unlock prompt when the item sits in a locked collection.
    """
    import time

    env = os.environ if environ is None else environ
    if not _has_session_bus(env):
        return None, "unavailable"
    busctl = shutil.which("busctl")
    secret_tool = shutil.which("secret-tool")
    if not busctl or not secret_tool:
        return None, "unavailable"
    deadline = time.monotonic() + max(0.0, timeout)

    def remaining():
        left = deadline - time.monotonic()
        return left if left > 0 else None

    left = remaining()
    if left is None:
        return None, "unavailable"
    try:
        search = subprocess.run(
            [busctl, "--user", "--json=short", "call",
             "org.freedesktop.secrets", "/org/freedesktop/secrets",
             "org.freedesktop.Secret.Service", "SearchItems",
             "a{ss}", "2", "service", KEYRING_SERVICE, "username", KEYRING_USERNAME],
            env=env, stdin=subprocess.DEVNULL, capture_output=True, timeout=left,
        )
    except (OSError, subprocess.SubprocessError):
        return None, "unavailable"
    if search.returncode != 0:
        return None, "unavailable"
    try:
        payload = json.loads(search.stdout)
        data = payload.get("data") if isinstance(payload, dict) else None
    except (ValueError, UnicodeError, RecursionError):
        return None, "unavailable"
    if not isinstance(data, list) or len(data) != 2 or not all(isinstance(part, list) for part in data):
        return None, "unavailable"
    unlocked, locked = data
    if locked:
        return None, "locked"
    if not unlocked:
        return None, "missing"
    left = remaining()
    if left is None:
        return None, "unavailable"
    try:
        lookup = subprocess.run(
            [secret_tool, "lookup", "service", KEYRING_SERVICE, "username", KEYRING_USERNAME],
            env=env, stdin=subprocess.DEVNULL, capture_output=True, timeout=left,
        )
    except (OSError, subprocess.SubprocessError):
        return None, "unavailable"
    if lookup.returncode != 0 or not lookup.stdout.strip():
        return None, "unavailable"
    if parse_login(lookup.stdout) is None:
        return None, "unavailable"
    return lookup.stdout, "ok"


def read_host_login(*, timeout=LOGIN_LOOKUP_TIMEOUT, environ=None):
    """Prefer the host token file; fall back to the Secret Service keyring."""
    from .atomicio import read_owned_file
    from .workflow_state import open_directory

    host_file = paths.agy_oauth_paths(paths.CONTAINER_AGY_ROOT)[0]
    file_present = False
    try:
        with open_directory(host_file.parent) as dir_fd:
            raw = read_owned_file(dir_fd, host_file.name)
            file_present = raw is not None
    except FileNotFoundError:
        raw = None
    except (OSError, ValueError, AgentBoxError):
        return None, "unavailable"
    if raw and raw.strip() and parse_login(raw) is not None:
        return raw, "ok"
    kr_raw, kr_status = read_keyring_login(timeout=timeout, environ=environ)
    if kr_raw is not None:
        return kr_raw, kr_status
    if file_present and kr_status == "missing":
        return None, "unavailable"
    return kr_raw, kr_status


def sync_host_login(workspace_root, *, timeout=LOGIN_LOOKUP_TIMEOUT, environ=None, host_login=None):
    """Sync the host Antigravity OAuth login into private workspace state.

    Never overwrites a login created inside the box, a different account chosen
    there, or a newer refresh written by the CLI for the account still signed in
    on the host. Removes
    an untouched copy only when the host lookup clearly reports it missing.
    """
    from .atomicio import json_bytes, read_owned_file, write_owned_file
    from .workflow_state import open_directory

    dest = paths.agy_oauth_paths(Path(workspace_root))[0]
    marker = dest.with_name(LOGIN_SYNC_MARKER)
    host_raw, host_status = read_host_login(timeout=timeout, environ=environ) if host_login is None else host_login

    box_raw = None
    marker_data = None
    try:
        with open_directory(dest.parent) as dir_fd:
            box_raw = read_owned_file(dir_fd, dest.name)
            marker_raw = read_owned_file(dir_fd, marker.name)
    except FileNotFoundError:
        box_raw = None
        marker_raw = None
    except (OSError, ValueError, AgentBoxError):
        return "unavailable"
    if marker_raw is not None:
        try:
            parsed = json.loads(marker_raw)
        except (ValueError, UnicodeError, RecursionError):
            parsed = None
        if isinstance(parsed, dict):
            marker_data = parsed

    box_doc = parse_login(box_raw) if box_raw else None
    if host_raw is None:
        if (host_status == "missing" and box_raw is not None and marker_data is not None
                and marker_data.get("sha256") == hashlib.sha256(box_raw).hexdigest()):
            with contextlib.suppress(FileNotFoundError, OSError, ValueError, AgentBoxError):
                with open_directory(dest.parent) as dir_fd:
                    for name in (dest.name, marker.name):
                        with contextlib.suppress(FileNotFoundError):
                            os.unlink(name, dir_fd=dir_fd)
            return "missing"
        return "ok" if box_doc is not None else host_status

    host_doc = parse_login(host_raw)
    if host_doc is None:
        return "ok" if box_doc is not None else "unavailable"
    host_digest = hashlib.sha256(host_raw).hexdigest()
    host_account = _account_digest(host_doc)
    new_marker = {"sha256": host_digest, **({"account": host_account} if host_account else {})}

    def write_login():
        dest.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        # The box can replace this directory, so write through the opened one.
        with open_directory(dest.parent) as dir_fd:
            write_owned_file(dir_fd, dest.name, host_raw)
            write_owned_file(dir_fd, marker.name, json_bytes(new_marker))

    if box_raw is None:
        write_login()
        return "ok"
    box_digest = hashlib.sha256(box_raw).hexdigest()
    if box_digest == host_digest:
        return "ok"
    if marker_data is None:
        return "ok"
    if marker_data.get("sha256") == box_digest:
        write_login()
        return "ok"
    marker_account = marker_data.get("account")
    # A refresh inside the box keeps the forwarded account, so it still follows the host.
    if marker_account and host_account and box_doc is not None and _account_digest(box_doc) == marker_account:
        box_expiry = _token_expiry(box_doc)
        host_expiry = _token_expiry(host_doc)
        if (host_account == marker_account and box_expiry is not None and host_expiry is not None
                and box_expiry >= host_expiry):
            return "ok"
        write_login()
    return "ok"


#: The login check itself failed. Falsy like None, which means signed out.
UNKNOWN_LOGIN = ""


def oauth_status_fingerprint(executable, environment, *, run=None):
    from .host_k3s import probe_environment

    run = run or subprocess.run
    try:
        result = run([executable, "login", "--status"], env=probe_environment(native_probe_environment(environment)),
                     stdin=subprocess.DEVNULL, capture_output=True, timeout=5)
        status = result.stdout.strip()
        if result.returncode == 0 and re.fullmatch(rb"Signed in as [^\s@]+@[^\s@]+ \(Google OAuth\)\.", status):
            return hashlib.sha256(status).hexdigest()
        if result.returncode not in (0, 1):  # Killed or never started, so it did not answer.
            return UNKNOWN_LOGIN
    except (OSError, subprocess.SubprocessError):
        return UNKNOWN_LOGIN
    return None


def native_environment(environment):
    """Match the passwd-derived account used for agent-box's integration files."""
    return {**environment, "HOME": str(paths.HOST_HOME)}


def native_probe_environment(environment):
    from .config import ENV_PREFIX

    # Probes can use the native account without updating its CLI or selecting an ambient Gemini backend.
    env = native_environment({name: value for name, value in environment.items()
                               if not (api_environment_name(name) or name.startswith(ENV_PREFIX))})
    env["AGY_CLI_DISABLE_AUTO_UPDATE"] = "1"
    return env


def login_environment(args, environ):
    from .links import SOCKET_ENV

    call = invocation(args)
    socket = environ.get(SOCKET_ENV)
    if (call.command == "login" and not (call.read_only or call.no_browser) and socket and Path(socket).is_socket()
            and not (environ.get("DISPLAY") or environ.get("WAYLAND_DISPLAY"))):
        # agy requires a graphical display even when BROWSER uses the link broker.
        return {**environ, "DISPLAY": ":0"}
    return environ


def in_managed_workspace():
    from . import runtime

    return runtime.inside_box() and runtime.KEEPER_PATH.is_file()


def executable(*, bundled):
    if bundled:
        return BINARY
    from .external_launch import builtin_environment

    return shutil.which("agy", path=paths.coordinator_path(builtin_environment(os.environ)))


def valid_model(model):
    return isinstance(model, str) and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._/-]*", model) is not None


def valid_external_model(model, *, gateway=False):
    if gateway:
        return valid_model(model) and all(part not in ("", ".", "..") for part in model.split("/"))
    return isinstance(model, str) and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*", model) is not None


def managed_model_error(model, *, external=False):
    # Pins are parsed before the connection is available. The resolved
    # endpoint also enforces Gemini's narrower grammar before execution.
    valid = valid_external_model(model, gateway=True) if external else valid_model(model)
    if not valid:
        return "invalid Antigravity model ID"
    name = model.rsplit("/", 1)[-1].lower()
    if name == "gemini-pro-orchestrator" or name.startswith("gemini-pro-orchestrator-"):
        return "Antigravity Orchestrator models cannot run managed roles"
    return None


def api_environment_name(name):
    return (name.startswith(("AGY_LLM_GATEWAY_", "GEMINI_", "GOOGLE_GEMINI_", "GOOGLE_GENAI_"))
            or name in {"GOOGLE_API_KEY", "GOOGLE_APPLICATION_CREDENTIALS", "GOOGLE_CLOUD_PROJECT",
                        "GOOGLE_CLOUD_LOCATION", "GOOGLE_CLOUD_QUOTA_PROJECT", "GOOGLE_VERTEX_BASE_URL",
                        "GOOGLE_OAUTH_ACCESS_TOKEN", "GOOGLE_CLOUD_API_KEY", "CLOUDSDK_AUTH_ACCESS_TOKEN",
                        "CLOUDSDK_AUTH_CREDENTIAL_FILE_OVERRIDE"})


GATEWAY_MODEL_LIMIT = 32


def gateway_base(agy_url, mcode_url, api_format):
    """Only the native Gateway appends /v1/chat/completions to its base."""
    if agy_url or api_format != "openai-completions" or not mcode_url:
        return ""
    base = mcode_url.rstrip("/")
    if urlsplit(base).path.endswith("/v1"):
        base = base.removesuffix("/v1").rstrip("/")
    return base


def external_settings(model):
    if not valid_external_model(model):
        raise AgentBoxError("Antigravity external models require a plain model ID")
    return {"modelProvider": "gemini", "customModelsConfig": {"customModels": {
        EXTERNAL_MODEL: {"modelName": f"gemini-api://{model}", "label": EXTERNAL_MODEL},
    }}}


def external_launch(connection, model, run):
    """Bind settings, CLI model and credentials to the same named route."""
    endpoint = connection.agy
    if endpoint.url:
        return external_settings(model), EXTERNAL_MODEL, {
            API_KEY_ENV: connection.api_key, API_URL_ENV: endpoint.url,
        }
    base = connection.agy_gateway
    if not base or not valid_external_model(model, gateway=True):
        raise AgentBoxError("Antigravity Gateway requires a Chat Completions endpoint and a valid model ID")
    # Requests and retries in one conversation share an opaque ID. Never
    # disclose snapshot or private profile paths to the endpoint.
    session = hashlib.sha256(os.fsencode(run)).hexdigest()
    # agy 1.6.0 keeps only the first GATEWAY_MODEL_LIMIT entries and rejects a
    # selected model past them, so the selected one always leads.
    models = list(dict.fromkeys((model, *endpoint.models)))[:GATEWAY_MODEL_LIMIT]
    # The Gateway is selected by its environment alone; agy rejects any
    # named provider for it. The empty value overrides a saved "gemini".
    return {"modelProvider": ""}, model, {
        "AGY_LLM_GATEWAY_WIRE_PROTOCOL": "openai",
        "AGY_LLM_GATEWAY_URL": base,
        "AGY_LLM_GATEWAY_API_KEY": connection.api_key,
        "AGY_LLM_GATEWAY_MODELS": ",".join(models),
        "AGY_LLM_GATEWAY_HEADERS": json.dumps({"x-opencode-session": session}),
    }


def external_arguments(args):
    """Accept conversation options only, using the CLI's one- and two-dash spellings."""
    values = {"model", "effort", "add-dir", "input-format", "output-format", "json-schema", "print-timeout"}
    switches = {"json", "sandbox", "dangerously-skip-permissions", "disable-slash-commands", "no-browser"}
    selected, clean = {}, []
    headless = False
    for arg, option in _native_arguments(args):
        if option is None:
            raise AgentBoxError("Antigravity ext launches conversations only. Pass prompt text as the value of --print.")
        name, equals, value = option
        if name in PRINT_OPTIONS:
            if not value:
                raise AgentBoxError("Antigravity ext requires a prompt value for --print")
            if not equals and value in INFO_ARGUMENTS:
                raise AgentBoxError("Antigravity ext requires --print=VALUE to send a help or version flag as prompt text")
            if headless:
                raise AgentBoxError("Antigravity ext accepts only one print prompt")
            headless = True
            # Bind the prompt to its flag so the CLI cannot interpret it as a command or an option.
            clean.append(f"--print={value}")
        elif name in values:
            if not value or value == "--":
                raise AgentBoxError(f"Antigravity ext requires a value for --{name}")
            if name in {"model", "effort"}:
                if name in selected:
                    raise AgentBoxError(f"Antigravity ext accepts --{name} only once")
                selected[name] = value
            else:
                clean.append(f"--{name}={value}")
        elif name in switches:
            clean.append(arg)
        else:
            raise AgentBoxError("Unsupported Antigravity ext option. The connection owns billing and settings, "
                                "and ext cannot resume another session or use Remote Control.")
    return selected.get("model"), selected.get("effort"), clean, headless


def version_tuple(version):
    match = re.fullmatch(r"([0-9]{1,9})\.([0-9]{1,9})\.([0-9]{1,9})(?:[-+][0-9A-Za-z.+-]+)?", version)
    return tuple(map(int, match.groups())) if match else None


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
    raw_version, _, environment = probe.stdout.partition(b"\0")
    version = os.fsdecode(raw_version)
    parsed = version_tuple(version)
    if probe.returncode or not environment.endswith(b"\0") or parsed is None:
        raise AgentBoxError(f"Workspace Antigravity CLI is missing or failed its version check. {error}")
    if parsed < MIN_VERSION:
        minimum = ".".join(map(str, MIN_VERSION))
        raise AgentBoxError(f"Workspace Antigravity CLI {version} is older than {minimum}. {error}")
    return version, dict(os.fsdecode(item).split("=", 1) for item in environment.split(b"\0") if item)


def check_image(container=None, cwd=None):
    if container is None and in_managed_workspace():
        check_local_image_mounts()
    return probe_image(container, cwd)[1]
