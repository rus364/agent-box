"""Launch policy for Freehand's shared native account and image-owned CLI."""

from dataclasses import dataclass, replace
import json
import os
import re
import subprocess
from pathlib import Path
from typing import NamedTuple
from urllib.parse import urlsplit

from . import agy, image_build, paths
from .atomicio import read_shared_file
from .errors import AgentBoxError, FILE_RACE_DELAYS, SharedFileConflict, retried
from .external_config import FREEHAND_EFFORTS as EFFORTS, Endpoint, anthropic_base, valid_name
from .mounts import inspected_bind_mounts, verify_mounted_object

BINARY = "/usr/local/bin/freehand"
INSTALL_ROOT = Path("/opt/agent-box-freehand")
IMAGE_VERSION = "0.1.6"
STATE_UNAVAILABLE = ("This box has no persistent Freehand state. Save active sessions, run agent-box stop "
                     "on the host, then start agent-box freehand or agent-box --freehand-state shell.")
ENABLE_HINT = ("Enable box.tools.freehand in agent-box config, run agent-box build, "
               "then save active sessions and run agent-box stop before relaunching.")
HOST_NOTICE = "Freehand has no sandbox. Its commands run with the caller's permissions."
BOX_NOTICE = "Freehand commands run inside the workspace box."

# freehand-ai 0.1.6 KEY_SERVICES: each one makes Freehand bill that provider's key.
API_KEY_ENV = (
    "AIMLAPI_API_KEY", "ANTHROPIC_API_KEY", "ANTHROPIC_FOUNDRY_API_KEY", "AWS_BEARER_TOKEN_BEDROCK",
    "AZURE_OPENAI_API_KEY", "DASHSCOPE_API_KEY", "DEEPSEEK_API_KEY", "GEMINI_API_KEY", "GROQ_API_KEY",
    "MINIMAX_API_KEY", "MISTRAL_API_KEY", "MOONSHOT_API_KEY", "OPENAI_API_KEY", "OPENROUTER_API_KEY",
    "XAI_API_KEY", "ZAI_API_KEY", "ZHIPU_API_KEY",
)
_VALUE_OPTIONS = {"--print", "--model", "--effort", "--provider", "--api-base", "--api-key-env", "--resume"}
KEY_PREFIX = "AGENT_BOX_FREEHAND_KEY_"


def key_name(name):
    # Both '-' and '_' are legal in connection names. Escaping both keeps
    # the account identity reversible even after a connection is removed.
    return KEY_PREFIX + name.upper().replace("_", "_U").replace("-", "_H")


def connection_name(variable):
    if not isinstance(variable, str) or not variable.startswith(KEY_PREFIX):
        return None
    name = re.sub("_[UH]", lambda m: "_" if m[0] == "_U" else "-", variable[len(KEY_PREFIX):]).lower()
    if not valid_name(name) or variable != key_name(name):
        raise AgentBoxError("Unrecognized Freehand connection identity. Start a new session.")
    return name


def provider_key(name):
    return name in API_KEY_ENV or name == "ANTHROPIC_AUTH_TOKEN" or name.startswith(KEY_PREFIX)


def keyed_connection(config, name):
    # The rendered snapshot omits the calling Freehand connection's key.
    # Retrieve only that name without putting it back into the snapshot.
    spec = config.agents.external_apis[name]
    if not spec.api_key and os.environ.get("AGENT_BOX_RUNTIME_CONFIG"):
        return replace(spec, api_key=os.environ.get(key_name(name), ""))
    return spec


def bind_key(config, name, environment):
    connection = keyed_connection(config, name)
    for key in list(environment):
        if provider_key(key):
            del environment[key]
    variable = key_name(name)
    environment[variable] = connection.api_key
    return variable


@dataclass
class ExternalRoute(Endpoint):
    provider: str = ""


def endpoint_name(mcode_url, api_format, claude_url):
    if mcode_url and api_format == "openai-completions":
        return "mcode"
    if claude_url:
        return "claude"
    return None


def external_route(connection):
    """Share the selected endpoint's catalog and default, never another CLI's environment."""
    endpoint = connection.mcode
    selected = endpoint_name(endpoint.url, endpoint.api_format, connection.claude.url)
    if selected == "mcode":
        provider = "openai-chat"
        base = endpoint.url.rstrip("/")
        if urlsplit(base).path.endswith("/chat/completions"):
            base = base.removesuffix("/chat/completions")
    elif selected == "claude":
        endpoint = connection.claude
        provider = "anthropic"
        base = anthropic_base(endpoint.url)
    else:
        raise AgentBoxError("Freehand requires mcode.url with api_format openai-completions or claude.url")
    return ExternalRoute(base, endpoint.models, endpoint.default_model, fallback=endpoint.fallback, provider=provider)


# Commands that only report state; like Antigravity's listings they skip the package refresh.
LISTING_COMMANDS = frozenset({"status", "sessions", "models", "skills", "stats", "trace", "doctor"})


class Invocation(NamedTuple):
    command: str | None
    info: bool
    batch: bool
    model: str | None
    effort: str | None
    resume: str | None  # Empty for -c. The native picker has no selector to verify.
    arguments: list[str]

    @property
    def read_only(self):
        return self.info or self.command in LISTING_COMMANDS

    @property
    def interactive(self):
        return not self.info and not self.batch and self.command is None


def invocation(args, *, external=False):
    """Keep prompts opaque while locating selectors, including argparse abbreviations and -cp."""
    command = None
    info = batch = False
    selected = {}
    remaining = []
    index = 0
    while index < len(args):
        start = index
        arg = args[index]
        index += 1
        if arg in ("--help", "-h", "--version"):
            info = True
        elif arg == "--":
            if command is None and index < len(args):
                command = args[index]
            remaining.extend(args[start:])
            break
        elif arg == "--json":
            batch = True
        elif command is None:
            option, equals, value = arg.partition("=")
            matches = [name for name in (*_VALUE_OPTIONS, "--continue") if name.startswith(option)]
            if arg.startswith("--") and len(matches) == 1:
                name = matches[0]
                if external and name in {"--provider", "--api-base", "--api-key-env"}:
                    raise AgentBoxError("Freehand ext owns --provider, --api-base and --api-key-env")
                if name != "--continue" and not equals:
                    if index < len(args) and (name != "--resume" or not args[index].startswith("-")):
                        value = args[index]
                        index += 1
                    elif external and name != "--resume":
                        raise AgentBoxError(f"Freehand requires a value for {name}")
                if name in ("--resume", "--continue"):
                    if external and name == "--resume" and not value:
                        raise AgentBoxError("Freehand ext requires --resume ID. Get the ID from agent-box freehand sessions.")
                    if "resume" in selected or equals and (name == "--continue" or not value):
                        raise AgentBoxError("Select one Freehand session with -c or --resume ID")
                    selected["resume"] = "" if name == "--continue" else value or None
                    if name == "--resume" and value:
                        continue
                if name in ("--model", "--effort"):
                    if external and name in selected:
                        raise AgentBoxError(f"Freehand ext accepts {name} only once")
                    selected[name] = value
                    if external:
                        continue
                batch |= name == "--print"
            elif arg.startswith("-") and not arg.startswith("--"):
                short = arg[1:].lstrip("c")
                if len(short) < len(arg) - 1:
                    if "resume" in selected:
                        raise AgentBoxError("Select one Freehand session with -c or --resume ID")
                    selected["resume"] = ""
                if short.startswith("p"):
                    batch = True
                    if short == "p":
                        index += 1
            elif not arg.startswith("-"):
                command = arg
        remaining.extend([arg, *args[start + 1:index]])
    if external:
        if command is not None:
            raise AgentBoxError("Freehand ext starts conversations only. Use -p for a prompt or agent-box freehand for commands.")
        if "--effort" in selected and selected["--effort"] not in EFFORTS:
            raise AgentBoxError(f"Freehand effort must be one of {', '.join(EFFORTS)}")
    return Invocation(command, info, batch or command == "acp", selected.get("--model"),
                      selected.get("--effort"), selected.get("resume"), remaining)


def session_record(path):
    content, _ = read_shared_file(path)
    if content is None:
        raise ValueError
    record = json.loads(content)
    if not isinstance(record, dict):
        raise ValueError
    return record


def session_configs(selector, cwd):
    """Freehand resolves prefixes across all directories and chooses -c by its own usage metadata."""
    check_home()
    directory = paths.freehand_sessions()
    identifier = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]*")
    if selector and not identifier.fullmatch(selector):
        raise AgentBoxError("Use a Freehand session ID from agent-box freehand sessions")
    try:
        if directory.is_symlink():
            raise ValueError
        if not directory.exists():
            return
        matches = []
        for path in directory.iterdir():
            if not path.name.startswith(selector):
                continue
            if path.is_symlink():
                raise ValueError
            if path.is_dir():
                matches.append(path)
        if selector and len(matches) > 1:
            raise AgentBoxError("Ambiguous Freehand session. Check agent-box freehand sessions and select --resume ID.")
        if selector and not matches:
            raise AgentBoxError("No matching Freehand session. Use --resume ID from agent-box freehand sessions.")
        for path in matches:
            session = session_record(path / "session.json")
            if (not identifier.fullmatch(path.name) or session.get("id") != path.name
                    or not isinstance(session.get("cwd"), str)):
                raise ValueError
            if not selector and session["cwd"] != str(cwd):
                continue
            saved = session_record(path / "config.json")
            if not isinstance(saved.get("provider"), str):
                raise ValueError
            yield path.name, saved
    except (OSError, ValueError, SharedFileConflict, RecursionError) as exc:
        error = SharedFileConflict if isinstance(exc, SharedFileConflict) else AgentBoxError
        raise error("Cannot verify Freehand session metadata. Use --resume ID from agent-box freehand sessions.") from None


def resume_arguments(call, *, name="", route=None, cwd=None, original=None):
    arguments = original if original is not None else call.arguments
    if call.resume is None or call.info or not name and not call.resume:
        return arguments
    # A concurrent save can change the matching sessions as well as their accounts.
    return retried(lambda: _verified_resume(call, name, route, cwd, arguments), SharedFileConflict,
                   delays=FILE_RACE_DELAYS)


def _verified_resume(call, name, route, cwd, arguments):
    checked = False
    for session_id, saved in session_configs(call.resume, cwd or Path.cwd()):
        if call.resume:
            owner = connection_name(saved.get("api_key_env"))
            if owner and owner != name:
                raise AgentBoxError(f"Freehand session belongs to connection {owner}. "
                                    f"Use agent-box ext {owner} freehand --resume {session_id}.")
        if name and (saved.get("api_key_env") != key_name(name) or saved["provider"] != route.provider
                     or saved.get("api_base") != route.url):
            hint = "Start a new conversation." if call.resume else "Use --resume ID to select a matching session."
            raise AgentBoxError(f"Freehand session does not match the route for connection {name}. {hint}")
        if call.resume:
            return ["--resume", session_id, *call.arguments]
        checked = True
    if name and not checked:
        raise AgentBoxError("No Freehand session to resume. Use --resume ID from agent-box freehand sessions.")
    return arguments


def check_command(args):
    call = invocation(args)
    if call.command == "update" and not call.info:
        raise AgentBoxError("agent-box does not run Freehand updates. In a box the image pins the version: "
                            "use agent-box build and restart the box. On the host, update Freehand with "
                            "the tool that installed it, outside agent-box.")
    return call


def interactive(args, *, batch=False):
    call = invocation(args)
    return call.interactive or (batch and not call.info and call.command in (None, "acp"))


def use_tty(args, *, stderr_terminal):
    call = invocation(args)
    return not call.batch and (stderr_terminal or call.interactive)


def overlaps(left, right):
    return left.is_relative_to(right) or right.is_relative_to(left)


def check_image_mounts(destinations):
    for target in map(Path, destinations):
        if any(overlaps(target, path) for path in (Path(BINARY), INSTALL_ROOT, Path("/usr/bin/python3"))):
            raise AgentBoxError(f"Mount at {target} overlaps the bundled Freehand runtime. Choose a narrower mount.")


def check_home():
    # A redirected home could give the CLI a checkout's hooks or expose another account.
    if paths.FREEHAND_HOME.is_symlink():
        raise AgentBoxError("The Freehand home is a symbolic link. Use a directory outside workspace mounts.")


def has_state(binds):
    return binds.get(paths.FREEHAND_HOME) == (paths.FREEHAND_HOME, False)


def check_state_mounts(binds, *, allow_home=False):
    """Also reserve a future home and resolved aliases against workspace and browser binds."""
    home = paths.FREEHAND_HOME
    try:
        private = {home.resolve()}
        private.update(path.resolve() for path in paths.freehand_private_files(home) if path.is_symlink())
        for destination, (source, read_only) in binds.items():
            target = Path(destination)
            if allow_home and target == home and source and Path(source) == home and not read_only:
                check_home()
                continue
            resolved = Path(source).resolve() if source else None
            if overlaps(target, home) or (resolved and any(overlaps(resolved, path) for path in private)):
                raise AgentBoxError("A workspace mount overlaps the Freehand home. Choose a narrower project or mount.")
    except AgentBoxError:
        raise
    except (OSError, RuntimeError) as exc:
        raise AgentBoxError("Cannot verify the Freehand home against workspace mounts") from exc


def prepare_home():
    check_home()
    try:
        paths.FREEHAND_HOME.mkdir(mode=0o700, exist_ok=True)
    except OSError as exc:
        raise AgentBoxError(f"Cannot prepare the Freehand home: {exc.strerror}") from exc


def verify_container(container):
    """A running bind may still point at an old account after its directory was replaced."""
    home = paths.FREEHAND_HOME
    mounted = inspected_bind_mounts(container)
    check_state_mounts(mounted, allow_home=True)
    check_image_mounts(mounted)
    hits = [item for item in container.get("Mounts", []) if item.get("Destination") == str(home)]
    if (len(hits) != 1 or hits[0].get("Type") != "bind" or hits[0].get("RW") is not True
            or hits[0].get("Source") != str(home) or not home.is_dir()):
        raise AgentBoxError(STATE_UNAVAILABLE)
    try:
        verify_mounted_object(container, home, home)
    except (OSError, ValueError):
        raise AgentBoxError(STATE_UNAVAILABLE) from None


def check_local_mounts(*, require_state=False, mountinfo=Path("/proc/self/mountinfo")):
    try:
        mounts = [(path, flags) for path, flags in agy.mount_entries(mountinfo) if path != Path("/")]
    except OSError as exc:
        raise AgentBoxError("Cannot verify workspace mounts for Freehand") from exc
    check_image_mounts(path for path, _ in mounts)
    if require_state:
        home = paths.FREEHAND_HOME
        hits = [(path, flags) for path, flags in mounts if overlaps(path, home)]
        if len(hits) != 1 or hits[0][0] != home or b"rw" not in hits[0][1]:
            raise AgentBoxError(STATE_UNAVAILABLE)


def version_number(raw):
    match = re.fullmatch(rb"(?:freehand(?:-ai)? )?v?(\d+\.\d+\.\d+)", raw.strip(), re.I)
    return match[1].decode("ascii") if match else None


def check_image(container=None, cwd=None, *, require_state=False):
    """Only a parsed version may appear in diagnostics, never arbitrary CLI output."""
    if container is None:
        check_local_mounts(require_state=require_state)
    try:
        raw, status, baseline = image_build.probe_cli(BINARY, container, cwd)
    except (OSError, ValueError, subprocess.SubprocessError):
        raise AgentBoxError(f"Cannot check workspace Freehand. {ENABLE_HINT}") from None
    version = version_number(raw)
    if status or not version:
        raise AgentBoxError(f"Freehand is missing or failed its version check. {ENABLE_HINT}")
    if version != IMAGE_VERSION:
        raise AgentBoxError(f"Freehand version drift: found {version}, expected {IMAGE_VERSION}. {ENABLE_HINT}")
    return baseline
