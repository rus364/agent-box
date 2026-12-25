"""Start a managed Antigravity turn with scoped MCP tools or ordinary worker tools."""
import contextlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess

from . import agy, paths
from .atomicio import atomic_write_bytes, atomic_write_json, parse_shared_json
from .atomicio import read_owned_file as _read_file
from .errors import AgentBoxError
from .provider_runner import ProviderFailure, role_binary, write_time_notice_hook
from .workflow_state import open_directory


# Delegation helpers and network/MCP tools stay denied for ordinary workers.
ORDINARY_DENIED_TOOLS = ("invoke_subagent", "swarm", "run_workflow", "read_url", "execute_url")


def _link_home_entries(private, home):
    """Mirror top-level entries from the real home while keeping .gemini private.

    Antigravity resolves ~/.gemini from HOME with no verified override env var,
    so ordinary workers keep a private HOME and reuse normal dotfiles and tool
    caches through symlinks instead of a hand-maintained env list.
    """
    skip = paths.CONTAINER_AGY_ROOT.name
    try:
        with os.scandir(home) as entries:
            items = list(entries)
    except OSError:
        return
    for entry in items:
        dst = private / entry.name
        if entry.name == skip or os.path.lexists(dst):
            continue
        with contextlib.suppress(FileExistsError):
            os.symlink(entry.path, dst)


def _shell_environment(private):
    """agy runs commands with umask 0, so their new files would be writable by every user."""
    bash = shutil.which("bash", path=os.defpath)
    if bash is None:
        return {}
    mask = re.search(r"^Umask:\s*([0-7]+)$", Path("/proc/self/status").read_text(), re.M)[1]
    startup = private / ".agent-box-shell"
    # Only the first shell needs it. Its children inherit the mask.
    atomic_write_bytes(startup, f"unset BASH_ENV\numask {mask}\n".encode(), 0o600)
    return {"SHELL": bash, "BASH_ENV": str(startup)}


def binary_name():
    # The image's interactive wrapper deliberately resets HOME to passwd.
    return str(agy.INSTALL_ROOT / "agy") if agy.in_managed_workspace() else "agy"


def _probe(command, env, cwd):
    return subprocess.run(command, env=env, cwd=cwd, stdin=subprocess.DEVNULL,
                          capture_output=True, timeout=15)


def role_environment(private, original, config, *, bundled, external=False, ordinary=False):
    from .external_launch import auth_name, tracker_transport
    from .provider_runner import managed_environment
    from .runtime import COMMON_TRANSPORT_ENV

    executable = str(agy.INSTALL_ROOT / "agy") if bundled else "agy"
    if bundled:
        agy.check_local_image_mounts()
        if not external and not (getattr(config, "_agy_state_mounted", False) is True and agy.state_mounted()):
            raise ProviderFailure(agy.STATE_UNAVAILABLE, "unavailable", stage="preflight")
    cwd = private / (".agent-box-probe" if ordinary else "work")
    cwd.mkdir(mode=0o700)
    if ordinary:
        _link_home_entries(private, paths.HOST_HOME)
        source = managed_environment(original)
        env = {
            key: value for key, value in source.items()
            if key not in ("REQUEST_METHOD", "DBUS_SESSION_BUS_ADDRESS")
            and not auth_name(key, include_agy=True)
            and not key.startswith(("MCODE_", "MINIMAX_", "MAVIS_", "__MAVIS_", "ANTIGRAVITY_", "AGENT_BOX_MCODE_"))
        }
        env["PATH"] = paths.coordinator_path(original)
        env.setdefault("LANG", "C.UTF-8")
        env.update(HOME=str(private), TMPDIR=str(private), TEMP=str(private), TMP=str(private),
                   AGY_CLI_DISABLE_AUTO_UPDATE="1", **_shell_environment(private))
    else:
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
        binary = role_binary(executable, original, env, cwd, bundled=bundled)
        probe = _probe([binary, "--version"], env, cwd)
        version = agy.version_tuple(os.fsdecode(probe.stdout).strip())
        if probe.returncode == 0 and version is not None and version >= agy.MIN_VERSION:
            return binary, env, cwd
    except (OSError, subprocess.SubprocessError):
        pass
    raise ProviderFailure(f"Managed roles require Antigravity CLI {minimum} or newer",
                          "unavailable", stage="preflight")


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

    ordinary = not role_tools.uses_scope(route, role)
    bundled = agy.in_managed_workspace()
    name = route.get("api_provider")
    binary, env, probe_cwd = role_environment(private, original, config, bundled=bundled,
                                              external=bool(name), ordinary=ordinary)
    profile = private / paths.CONTAINER_AGY_ROOT.name
    profile.mkdir(mode=0o700)
    if ordinary:
        settings = {"permissions": {
            "allow": ["command(*)", "read_file(*)", "write_file(*)"],
            "deny": [f"{tool}(*)" for tool in ORDINARY_DENIED_TOOLS] + ["mcp(*)"],
        }}
    else:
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
            login = _probe([binary, "login", "--status"], env, probe_cwd)
        except (OSError, subprocess.SubprocessError):
            raise ProviderFailure("Cannot check Antigravity Google sign-in", "unavailable", stage="preflight") from None
        if login.returncode:
            raise ProviderFailure("Sign in to Antigravity CLI with agy login", "authentication", stage="preflight")

    config_dir = paths.agy_config_dir(profile)
    config_dir.mkdir(mode=0o700, parents=True)
    write_time_notice_hook("agy", role, profile, private, root)
    if ordinary:
        atomic_write_json(paths.agy_mcp_path(profile), {"mcpServers": {}}, 0o600)
        command = [binary, "--input-format", "stream-json", "--output-format", "stream-json",
                   "--disable-slash-commands", "--model", model]
        if effort not in (None, "default"):
            command.extend(["--effort", effort])
        return command, env, Path(root), model, None, None

    server, failed = role_tools.server(route, role, private, root, read_paths, config=config)
    server.pop("type")
    server["timeoutSeconds"] = role_tools.CLIENT_TOOL_TIMEOUT_SECONDS
    agents = config_dir / "agents"
    agents.mkdir(mode=0o700)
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
    return command, env, probe_cwd, model, {tool["name"] for tool in tools}, failed
