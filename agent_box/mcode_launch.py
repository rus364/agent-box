"""MiniMax's TUI and exec both read config.yaml in their selected data directory."""
from . import mcode
from .atomicio import atomic_write_json
from .errors import AgentBoxError
from .external_config import API_EFFORTS
from .provider_runner import write_time_notice_hook


# The verified agent definition applies to task children. For managed exec,
# keep the event classifier aligned with the private profile's unconditional denials.
DENIED_BUILTINS = tuple((
    "advisor read write edit bash grep glob todowrite skill web_fetch web_search task task_append task_query "
    "task_output task_stop website_deploy update_goal get_goal tool_search mcp_invoke"
).split())
# Ordinary workers run file and command tools directly; child delegation,
# skills, web, MCP, advisor and goal tools stay denied.
ORDINARY_DENIED_BUILTINS = tuple((
    "advisor skill web_fetch web_search task task_append task_query "
    "task_output task_stop website_deploy update_goal get_goal tool_search mcp_invoke"
).split())


def arguments(args):
    """Remove selectors so the CLI only sees the fully qualified connection model."""
    rest = []
    model = effort = None
    it = iter(args)
    for arg in it:
        if arg == "--":
            tail = list(it)
            if tail and (tail[0] == "review" if rest[:1] == ["exec"] else tail[0] in mcode.COMMANDS):
                raise AgentBoxError("ext mcode cannot dispatch commands after --")
            rest.extend([arg, *tail])
            break
        key, eq, value = arg.partition("=")
        if key in ("--profile", "--config", "--data-dir", "--env", "--lane", "--advisor", "--region",
                   "--connection", "--auth-mode", "--api-key-env", "--api-format", "--base-url",
                   "--resume", "--session", "--continue", "-c", "-r", "--project"):
            raise AgentBoxError("ext mcode owns the account, advisor and session")
        if key in mcode.VALUE_OPTIONS:
            if not eq:
                value = next(it, "")
            if not value:
                raise AgentBoxError(f"Missing value for {key}")
            if key in ("--model", "-m"):
                model = value
            elif key == "--effort":
                effort = value
            else:
                rest.extend([key, value])
        elif arg.startswith("-") and not arg.startswith("--") and arg not in mcode.INFO_OPTIONS:
            raise AgentBoxError("ext mcode supports the TUI and exec only")
        else:
            rest.append(arg)
    call = mcode.invocation(rest)
    if call.command and call.command != "exec":
        raise AgentBoxError("ext mcode supports the TUI and exec only")
    if call.command == "exec" and (rest[:1] != ["exec"] or call.subcommand == "review"):
        raise AgentBoxError("For ext mcode use exec before options, without the review subcommand")
    if effort is not None and effort not in API_EFFORTS["mcode"]:
        raise AgentBoxError("Unsupported MiniMax effort")
    return model, effort, rest


def external(directory, endpoint, model, settings, effort, key_name):
    """Register only the selected model. A shared catalog ID can include slashes."""
    base, _, variant = model.partition("#")
    effort = None if effort == "default" else effort
    reasoning = bool(effort or variant or settings.get("reasoning_required"))
    metadata = {"reasoning": reasoning, "modalities": {"input": settings["input_modalities"], "output": ["text"]}}
    limits = {key: settings[field] for key, field in (("context", "context_window"), ("output", "max_output_tokens"))
              if settings[field]}
    if limits:
        metadata["limit"] = limits
    if effort:
        metadata["thinking"] = {"effortOptions": [effort], "defaultEffort": effort}
    provider = {"name": "agent-box", "kind": "custom", "enabled": True, "api": endpoint.api_format,
                "options": {"baseURL": endpoint.url, "apiKey": "${" + key_name + "}", "authMode": "api-key"},
                "models": {base: metadata}}
    target = "custom_provider:agentbox/" + model
    atomic_write_json(directory / "config.yaml", {"defaultModel": target, "dataContribution": {"enabled": False},
                      "custom_provider": {"agentbox": provider}}, 0o600)
    expected = {"providerId": "custom_provider:agentbox", "modelId": base, "providerSource": "custom_provider",
                "providerKind": "custom", "protocol": endpoint.api_format}
    if reasoning:
        expected["variant"] = variant or "thinking"
    return target, expected


def builtin(profile, config, env, model, redactions):
    """Isolate the SQLite session and never grant refresh authority to the disposable login."""
    from . import mcode_account as account
    from .atomicio import read_shared_file
    from .external_launch import API_ENV
    from .provider_runner import ProviderFailure
    try:
        source = account.configured_environment(config)
        directory = account.profile_directory(source)
    except account.MissingProfiles as exc:
        raise ProviderFailure(str(exc), "unavailable", stage="preflight") from None
    except mcode.ProfileError as exc:
        raise ProviderFailure(str(exc), "configuration", stage="preflight") from None
    except AgentBoxError:
        raise ProviderFailure("Check MiniMax login or API-key settings", "configuration", stage="preflight") from None
    try:
        raw, _ = read_shared_file(directory / "config.yaml")
        key = account.billing_key(raw or b"", source)
        login = None if key else account.login(directory, source)
        region = account.selected_region(directory, source) if key else login.region
    except account.UnsupportedBillingFormat as exc:
        raise ProviderFailure(str(exc), "configuration", stage="preflight") from None
    except (AgentBoxError, ValueError, OSError, KeyError, TypeError, RecursionError):
        raise ProviderFailure("Check MiniMax login or API-key settings", "authentication", stage="preflight") from None
    base, _, variant = model.partition("#")
    expected = dict(providerId="minimax", modelId=base.removeprefix("minimax/"), variant=variant or "thinking",
                    providerSource="provider")
    settings = dict(defaultModel=model, dataContribution={"enabled": False})
    if region:
        env["MAVIS_REGION"] = region
    if key:
        redactions.add(key)
        expected.update(providerKind="minimax-api-key", protocol="anthropic-messages")
        settings.update(minimaxModelSource="minimax_api_key", minimax_api={"apiKey": "${" + API_ENV + "}"})
        env[API_ENV] = key
    else:
        redactions.add(login.token)
        expected.update(providerKind="minimax-managed")
        settings.update(minimaxModelSource="token_plan")
        store = profile / "auth" / "prod" / login.region / "mcode-public"
        store.mkdir(parents=True, mode=0o700)
        fields = dict(clientId="mcode-public", audience="agent-backend", scopes=["agent.default"],
                      generation=1, expiresAtMs=login.expires)
        state = dict(fields, schemaVersion=2, status="authenticated", storeKind="file", region=login.region, buildEnv="prod")
        record = dict(fields, schemaVersion=1, accessToken=login.token, refreshToken="disabled",
                      loginEpoch=login.identity, tokenType="Bearer")
        atomic_write_json(store / "auth-state.json", state, 0o600)
        atomic_write_json(store / "auth.json", {"schemaVersion": 1, "records": {
            account.credential_key(profile, login.region): record}}, 0o600)
    atomic_write_json(profile / "config.yaml", settings, 0o600)
    return model, expected


def host_binary(private, env, original):
    """Check the executable with the role's isolated home before granting credentials."""
    import os
    from pathlib import Path
    import shutil
    import subprocess
    from .provider_runner import ProviderFailure

    search = env.get("PATH", os.defpath)
    probe = {k: env[k] for k in ("HOME", "TMPDIR", "MINIMAX_DATA_DIR", "MCODE_OFFLINE")}
    probe["PATH"] = search

    def resolve(name):
        path = shutil.which(name, path=search)
        if not path:
            return None
        path = Path(path).absolute()
        # A mise shim looks up installations through HOME. Resolve in a neutral
        # directory with the original installer paths, then drop those paths.
        if path.resolve().name == "mise":
            selected = subprocess.run([str(path.resolve()), "which", name], env=probe | original,
                                      cwd=private, capture_output=True, timeout=15, check=True)
            path = Path(os.fsdecode(selected.stdout).strip())
            if not path.is_absolute():
                raise ValueError
        return path.resolve(strict=True)

    try:
        binary = resolve("mcode")
        if not binary:
            raise AgentBoxError(mcode.version_error("is missing", workspace=False))
        # Standalone distributions can run even with an unconfigured Node shim.
        try:
            node = resolve("node")
        except (OSError, ValueError, RuntimeError, subprocess.SubprocessError):
            node = None
        if node:
            env["PATH"] = probe["PATH"] = str(node.parent) + os.pathsep + search
        mcode.probe_version(str(binary), env=probe, cwd=private)
        return str(binary)
    except AgentBoxError as exc:
        message = str(exc)
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError):
        message = mcode.version_error("version probe failed during executable lookup", workspace=False)
    raise ProviderFailure(message, "unavailable", stage="preflight")


def role_environment(private, env, *, ordinary=False):
    """Use the same isolated binary check at admission and again immediately before dispatch."""
    from .external_launch import auth_name
    from .paths import HOST_HOME, coordinator_path
    from .provider_runner import ProviderFailure, managed_environment

    binary = mcode.managed_binary("mcode")
    if binary == mcode.BINARY:
        try:
            mcode.check_image()
        except AgentBoxError as exc:
            raise ProviderFailure(str(exc), "unavailable", stage="preflight") from None
    profile = private / "profile"
    profile.mkdir(mode=0o700)
    env = managed_environment(env)
    original = {k: v for k, v in env.items() if k in ("HOME", "XDG_STATE_HOME", "XDG_CACHE_HOME",
                                                        "XDG_CONFIG_HOME", "XDG_DATA_HOME")}
    # Ordinary workers keep the user's tool/git environment and real HOME while
    # MINIMAX_DATA_DIR isolates the CLI's own profile, auth and session store.
    stripped = ("MCODE_", "MINIMAX_", "MAVIS_", "__MAVIS_", "AGENT_BOX_MCODE_")
    if not ordinary:
        stripped += ("XDG_", "PYTHON", "GIT_")
    env = {k: v for k, v in env.items() if not auth_name(k, include_agy=True) and not k.startswith(stripped)}
    env.update(TMPDIR=str(private), TEMP=str(private), TMP=str(private),
               MINIMAX_DATA_DIR=str(profile), MAVIS_MCP_TOOL_SEARCH_ENABLED="0",
               MCODE_OFFLINE="1", PATH=coordinator_path(env))
    if ordinary:
        env.setdefault("HOME", str(HOST_HOME))
    else:
        env["HOME"] = str(private)
    if binary != mcode.BINARY:
        resolver = original.copy()
        if data := env.get("MISE_DATA_DIR"):
            resolver["MISE_DATA_DIR"] = data
        if not ordinary:
            env.pop("MISE_DATA_DIR", None)
        binary = host_binary(private, env, resolver)
    return binary, profile, env


def managed(route, role, config, private, env, root, read_paths, *, redactions=None):
    from pathlib import Path
    from . import role_tools
    from .external_config import model_default_effort, model_settings
    from .external_launch import API_ENV, connection

    ordinary = not role_tools.uses_scope(route, role)
    binary, profile, env = role_environment(private, env, ordinary=ordinary)
    model = route["model"]
    effort = route["effort"]
    if route.get("api_provider"):
        spec, endpoint = connection(config, route["api_provider"], "mcode")
        settings = model_settings(endpoint.models, model, endpoint.fallback)
        if effort == "default":
            effort = model_default_effort(endpoint, settings, "mcode", model)
        env[API_ENV] = spec.api_key
        if redactions is not None:
            redactions.add(spec.api_key)
        target, expected = external(profile, endpoint, model, settings, effort, API_ENV)
    else:
        target, expected = builtin(profile, config, env, model, redactions if redactions is not None else set())
    write_time_notice_hook("mcode", role, profile, private, root)
    if ordinary:
        cwd = Path(root)
        atomic_write_json(profile / "permission.json", dict(version=2, allow=[], ask=[], deny=[
            dict(tool_name=name, matcher=dict(kind="tool")) for name in ORDINARY_DENIED_BUILTINS]), 0o600)
        # Checked with MiniMax Code 0.9.2: exec starts neither project MCP servers
        # nor project hooks from --cwd, so clearing the profile's own list is enough.
        atomic_write_json(profile / "mcp.json", {"mcpServers": {}}, 0o600)
        command = [binary, "exec", "--cwd", str(cwd), "--model", target, "--advisor", "off",
                   "--permission", "full", "--no-ptc", "--input", "-", "--output-format", "stream-json"]
        if effort and effort != "default":
            command.extend(["--effort", effort])
        return command, env, cwd, expected, None, None
    # Scoped roles must reach project files only through the scope server. Keep cwd outside the checkout.
    cwd = private / "work"
    cwd.mkdir(mode=0o700)
    atomic_write_json(profile / "permission.json", dict(version=2, allow=[], ask=[], deny=[
        dict(tool_name=name, matcher=dict(kind="tool")) for name in DENIED_BUILTINS]), 0o600)
    server, failed = role_tools.server(route, role, private, root, read_paths, config=config)
    server["enabled"] = True
    server["timeout"] = role_tools.CLIENT_TOOL_TIMEOUT_SECONDS * 1000
    atomic_write_json(profile / "mcp.json", {"mcpServers": {"scope": server}}, 0o600)
    allowed = role_tools.names(role)
    command = [binary, "exec", "--model", target, "--advisor", "off", "--permission", "smart",
               "--no-ptc", "--input", "-", "--output-format", "stream-json"]
    if effort and effort != "default":
        command.extend(["--effort", effort])
    return command, env, cwd, expected, allowed, failed
