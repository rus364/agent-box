"""Start a managed Antigravity turn with only its assigned MCP tools."""
import contextlib
import json
import os
import shutil
import stat
import subprocess

from . import agy, paths
from .atomicio import atomic_write_bytes, atomic_write_json, parse_shared_json
from .errors import AgentBoxError
from .provider_runner import ProviderFailure
from .workflow_state import open_directory


def binary_name():
    # The image's interactive wrapper deliberately resets HOME to passwd.
    return str(agy.INSTALL_ROOT / "agy") if agy.in_managed_workspace() else "agy"


def _probe(command, env, cwd):
    return subprocess.run(command, env=env, cwd=cwd, stdin=subprocess.DEVNULL,
                          capture_output=True, timeout=15)


def role_environment(private, original, config, *, bundled, external=False):
    from .external_launch import tracker_transport
    from .runtime import COMMON_TRANSPORT_ENV

    executable = str(agy.INSTALL_ROOT / "agy") if bundled else "agy"
    if bundled:
        agy.check_local_image_mounts()
        if not external and not (getattr(config, "_agy_state_mounted", False) is True and agy.state_mounted()):
            raise ProviderFailure(agy.STATE_UNAVAILABLE, "unavailable", stage="preflight")
    cwd = private / "work"
    cwd.mkdir(mode=0o700)
    env = paths.anchor_ca_paths({
        key: value for key, value in original.items()
        if key in COMMON_TRANSPORT_ENV or (tracker_transport(key) and key != "REQUEST_METHOD")
    })
    env.update(HOME=str(private), TMPDIR=str(private), TEMP=str(private), TMP=str(private),
               PATH=os.defpath, LANG="C.UTF-8", AGY_CLI_DISABLE_AUTO_UPDATE="1")
    if bundled:
        env["AGY_CLI_FORCE_FILE_TOKEN_STORAGE"] = "1"
    minimum = ".".join(map(str, agy.MIN_VERSION))
    try:
        search = paths.coordinator_path(original)
        binary = shutil.which(executable, path=search)
        if not binary:
            raise FileNotFoundError
        resolved = os.path.realpath(binary, strict=True)
        if not bundled and os.path.basename(resolved) == "mise":
            # The shim resolves via the original installer locations. The
            # role itself must never inherit those paths or a user's config.
            installer = paths.anchored_launch_paths(original, include_profiles=True)
            probe = _probe([resolved, "which", "agy"], env | {
                **{key: value for key, value in installer.items() if key.startswith(("MISE_", "XDG_"))},
                "HOME": str(paths.HOST_HOME), "PATH": search,
            }, cwd)
            resolved = os.fsdecode(probe.stdout).strip()
            if probe.returncode or not os.path.isabs(resolved) or not os.access(resolved, os.X_OK):
                raise FileNotFoundError
            binary = os.path.realpath(resolved, strict=True)
        elif not bundled:
            binary = resolved
        probe = _probe([binary, "--version"], env, cwd)
        version = agy.version_tuple(os.fsdecode(probe.stdout).strip())
        if probe.returncode == 0 and version is not None and version >= agy.MIN_VERSION:
            return binary, env, cwd
    except (OSError, subprocess.SubprocessError):
        pass
    raise ProviderFailure(f"Managed roles require Antigravity CLI {minimum} or newer",
                          "unavailable", stage="preflight")


def _read_file(directory, name):
    # Bind to the admitted directory and refuse links and special files even
    # when another process replaces an entry during this read.
    try:
        fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
    except FileNotFoundError:
        return None
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(stream.fileno())
        limit = 1024 * 1024
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_nlink != 1:
            raise ValueError
        data = stream.read(limit + 1)
        if len(data) > limit or os.fstat(stream.fileno()).st_ctime_ns != info.st_ctime_ns:
            raise ValueError
        return data


def _redact_auth(data, redactions):
    content = data.decode("utf-8", errors="ignore").strip()
    if content:
        redactions.add(content)
    with contextlib.suppress(ValueError, RecursionError):
        fields = [json.loads(content)]
        while fields:
            value = fields.pop()
            if isinstance(value, dict):
                fields.extend(value.values())
            elif isinstance(value, list):
                fields.extend(value)
            elif isinstance(value, str) and len(value) >= 8:
                redactions.add(value)


def _billing(profile, original, env, config, bundled, redactions, *, model):
    source = paths.CONTAINER_AGY_ROOT
    settings = paths.agy_settings_path(source)
    destination = paths.agy_settings_path(profile).parent
    destination.mkdir(mode=0o700, parents=True)
    credentials = {}
    provider = None
    custom_alias = False
    try:
        with contextlib.ExitStack() as stack:
            try:
                root = stack.enter_context(open_directory(source))
                directory = stack.enter_context(open_directory(settings.parent.name, root))
            except FileNotFoundError:
                directory = None
            if directory is not None:
                raw = _read_file(directory, settings.name)
                data = parse_shared_json(raw) if raw is not None else {}
                if not isinstance(data, dict):
                    raise ValueError
                provider = data.get("modelProvider")
                custom_alias = model in agy.custom_model_aliases(data)
                if not custom_alias and provider in (None, "antigravity"):
                    for token in paths.agy_oauth_paths(source):
                        if content := _read_file(directory, token.name):
                            credentials[token.name] = content
    except (AgentBoxError, OSError, ValueError, RecursionError):
        raise ProviderFailure("Cannot safely read Antigravity billing settings or OAuth files",
                              "configuration", stage="preflight") from None
    if custom_alias:
        raise ProviderFailure(f"Native Antigravity model alias {model!r} is unavailable in built-in managed roles. "
                              "Select its underlying model with a named agy@NAME route.",
                              "unsupported", stage="preflight")
    if provider == "gemini":
        key = agy.native_api_key(config, original, bundled=bundled)
        if not key:
            raise ProviderFailure(agy.API_KEY_REQUIRED, "authentication", stage="preflight")
        env[agy.API_KEY_ENV] = key
        redactions.add(key)
    elif provider not in (None, "antigravity"):
        raise ProviderFailure("Unsupported Antigravity modelProvider in managed roles; "
                              "select Google sign-in or Gemini API-key billing", "configuration", stage="preflight")
    for name, data in credentials.items():
        _redact_auth(data, redactions)
        atomic_write_bytes(destination / name, data, 0o600)
    if credentials or provider == "gemini":
        env["AGY_CLI_FORCE_FILE_TOKEN_STORAGE"] = "1"
    return provider


def managed(route, role, config, private, original, root, read_paths, *, redactions):
    from . import role_tools
    from .external_config import model_default_effort, model_settings
    from .external_launch import connection

    bundled = agy.in_managed_workspace()
    name = route.get("api_provider")
    binary, env, cwd = role_environment(private, original, config, bundled=bundled, external=bool(name))
    profile = private / paths.CONTAINER_AGY_ROOT.name
    profile.mkdir(mode=0o700)
    settings = {"permissions": {"allow": ["mcp(scope/*)"],
                                "deny": ["command(*)", "read_file(*)", "write_file(*)",
                                         "read_url(*)", "execute_url(*)"]}}
    model, effort = route["model"], route["effort"]
    if name:
        spec, endpoint = connection(config, name, "agy")
        # A pin or saved candidate can specify a level even when the picker offers only default.
        if spec.agy_gateway:
            effort = None
        elif effort == "default":
            selected = model_settings(endpoint.models, model, endpoint.fallback)
            effort = model_default_effort(endpoint, selected, "agy", model)
        billing, model, overrides = agy.external_launch(spec, model, private)
        settings.update(billing)
        env.update(overrides)
        env["AGY_CLI_FORCE_FILE_TOKEN_STORAGE"] = "1"
        redactions.add(spec.api_key)
    else:
        provider = _billing(profile, original, env, config, bundled, redactions, model=model)
        if provider:
            settings["modelProvider"] = provider
    atomic_write_json(paths.agy_settings_path(profile), settings, 0o600)
    if not name and settings.get("modelProvider") != "gemini":
        # Account files are optional on keyring-backed installations. Check
        # the isolated CLI itself before it can open an interactive sign-in.
        try:
            login = _probe([binary, "login", "--status"], env, cwd)
        except (OSError, subprocess.SubprocessError):
            raise ProviderFailure("Cannot check Antigravity Google sign-in", "unavailable", stage="preflight") from None
        if login.returncode:
            raise ProviderFailure("Sign in to Antigravity CLI with agy login", "authentication", stage="preflight")

    server, failed = role_tools.server(route, role, private, root, read_paths, config=config)
    server.pop("type")
    config_dir = paths.agy_config_dir(profile)
    agents = config_dir / "agents"
    agents.mkdir(mode=0o700, parents=True)
    atomic_write_json(paths.agy_mcp_path(profile), {"mcpServers": {"scope": server}}, 0o600)
    tools = role_tools.tools(role)
    schemas = "\n".join(f'{tool["name"]}: {tool["description"]} {json.dumps(tool["inputSchema"], separators=(",", ":"))}'
                        for tool in tools)
    # Antigravity adds the MCP dispatcher automatically. Listing it in the
    # profile prevents it from loading as an MCP tool.
    atomic_write_bytes(agents / "scope.md", (
        "---\nname: scope\ndescription: Perform the assigned workflow role\nexcludeDefaultComponents: true\n"
        "tools: []\n---\n"
        "Use only call_mcp_tool with ServerName=scope, ToolName set to a bare name below, "
        "and Arguments set to a JSON object. Never use other tools or delegate.\n" + schemas + "\n"
    ).encode("utf-8"), 0o600)
    command = [binary, "--input-format", "stream-json", "--output-format", "stream-json",
               "--disable-slash-commands", "--model", model, "--agent", "scope"]
    if effort not in (None, "default"):
        command.extend(["--effort", effort])
    return command, env, cwd, model, {tool["name"] for tool in tools}, failed
