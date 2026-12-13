"""MiniMax's TUI and exec both read config.yaml in their selected data directory."""
from . import mcode
from .atomicio import atomic_write_json
from .errors import AgentBoxError
from .external_config import API_EFFORTS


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


def builtin(profile, config, env, model):
    """Isolate the SQLite session and never grant refresh authority to the disposable login."""
    from . import mcode_account as account
    from .atomicio import read_shared_file
    from .external_launch import API_ENV
    source = account.configured_environment(config)
    directory = account.profile_directory(source)
    raw, _ = read_shared_file(directory / "config.yaml")
    key = account.billing_key(raw or b"", source)
    base, _, variant = model.partition("#")
    expected = dict(providerId="minimax", modelId=base.removeprefix("minimax/"), variant=variant or "thinking",
                    providerSource="provider")
    settings = dict(defaultModel=model, dataContribution={"enabled": False})
    if key:
        expected.update(providerKind="minimax-api-key", protocol="anthropic-messages")
        settings.update(minimaxModelSource="minimax_api_key", minimax_api={"apiKey": "${" + API_ENV + "}"})
        env[API_ENV] = key
    else:
        login = account.login(directory, source)
        expected.update(providerKind="minimax-managed")
        settings.update(minimaxModelSource="token_plan")
        env["MAVIS_REGION"] = login.region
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


def role_tools(role):
    from . import mcode_tools
    return {"mcp__scope__" + item["name"] for item in mcode_tools.tools(role)}


def role_prompt(role, root, prompt):
    if role == "sync":
        from .plan_sync import tool_prompt
        prompt = tool_prompt(prompt)
    return (f"Project root: {root}. Use only these scope tools: "
            + ", ".join(sorted(role_tools(role))) + ". Paths are relative to the project.\n" + prompt)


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
            raise OSError
        node = resolve("node")
        if node:
            env["PATH"] = probe["PATH"] = str(node.parent) + os.pathsep + search
        result = subprocess.run([str(binary), "--version"], env=probe, cwd=private, stdin=subprocess.DEVNULL,
                                capture_output=True, timeout=15, check=True)
        if result.stdout.strip() == mcode.VERSION.encode():
            return str(binary)
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError):
        pass
    raise ProviderFailure(f"Managed roles require MiniMax Code {mcode.VERSION} on the host PATH",
                          "unavailable", stage="preflight")


def managed(route, role, config, private, env, root, read_paths):
    from pathlib import Path
    import sys
    from . import mcode_bridge, mcode_tools
    from .external_config import model_default_effort, model_settings
    from .external_launch import API_ENV, auth_name, connection
    from .provider_runner import ProviderFailure, managed_environment

    binary = mcode.managed_binary("mcode")
    if binary == mcode.BINARY:
        try:
            mcode.check_image()
        except AgentBoxError as exc:
            raise ProviderFailure(str(exc), "unavailable", stage="preflight") from None
    profile = private / "profile"
    profile.mkdir(mode=0o700)
    original = {k: v for k, v in env.items() if k in ("HOME", "XDG_STATE_HOME", "XDG_CACHE_HOME",
                                                        "XDG_CONFIG_HOME", "XDG_DATA_HOME")}
    env = {k: v for k, v in managed_environment(env).items() if not auth_name(k)
           and not k.startswith(("MCODE_", "MINIMAX_", "MAVIS_", "__MAVIS_", "XDG_", "AGENT_BOX_MCODE_",
                                 "PYTHON", "GIT_"))}
    env.update(HOME=str(private), TMPDIR=str(private), TEMP=str(private), TMP=str(private),
               MINIMAX_DATA_DIR=str(profile), MAVIS_MCP_TOOL_SEARCH_ENABLED="0",
               MCODE_OFFLINE="1")
    if binary != mcode.BINARY:
        binary = host_binary(private, env, original)
    model = route["model"]
    effort = route["effort"]
    if route.get("api_provider"):
        spec, endpoint = connection(config, route["api_provider"], "mcode")
        settings = model_settings(endpoint.models, model, endpoint.fallback)
        if effort == "default":
            effort = model_default_effort(endpoint, settings, "mcode")
        env[API_ENV] = spec.api_key
        target, expected = external(profile, endpoint, model, settings, effort, API_ENV)
    else:
        try:
            target, expected = builtin(profile, config, env, model)
        except (AgentBoxError, ValueError, OSError, KeyError, TypeError, RecursionError):
            raise ProviderFailure("Check MiniMax login or API-key settings", "authentication", stage="preflight") from None
    # Project MCP servers load even with a fresh HOME. Keep cwd outside the checkout.
    cwd = private / "work"
    cwd.mkdir(mode=0o700)
    denied = ("advisor read write edit bash grep glob todowrite skill web_fetch web_search task task_append task_query "
              "task_output task_stop website_deploy update_goal get_goal tool_search mcp_invoke").split()
    atomic_write_json(profile / "permission.json", dict(version=2, allow=[], ask=[], deny=[
        dict(tool_name=name, matcher=dict(kind="tool")) for name in denied]), 0o600)
    failed = private / "tool-failed"
    scope = private / "scope.json"
    atomic_write_json(scope, dict(role=role, root=str(Path(root).resolve()), paths=[str(Path(p).resolve()) for p in read_paths],
                                  launcher=mcode_bridge.helper(), failed=str(failed), environment=original,
                                  assignment=route.get("assignment", {})), 0o600)
    server = dict(enabled=True, type="stdio", command=sys.executable,
                  args=["-I", "-S", str(Path(mcode_tools.__file__).resolve()), str(scope)])
    atomic_write_json(profile / "mcp.json", {"mcpServers": {"scope": server}}, 0o600)
    allowed = role_tools(role)
    command = [binary, "exec", "--model", target, "--advisor", "off", "--permission", "smart",
               "--no-ptc", "--input", "-", "--output-format", "stream-json"]
    if effort and effort != "default":
        command.extend(["--effort", effort])
    return command, env, cwd, expected, allowed, failed
