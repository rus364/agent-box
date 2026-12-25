"""Best-effort CLI suggestions; a returned model does not guarantee account access."""
from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import re
import shutil
import signal
import subprocess
import tempfile

from . import agy, paths
from .errors import AgentBoxError
from .mcode import BUILTIN_MODELS
from .paths import CLAUDE_HOME, CODEX_HOME


# Offline fallback where the CLI has a known catalog.
BUNDLED_MODELS = {
    "mcode": tuple(name + suffix for name in BUILTIN_MODELS for suffix in ("", "#thinking")),
    "codex": ("gpt-6-astra", "gpt-5.6-sol", "gpt-5.6-terra", "gpt-5.6-luna", "gpt-5.5", "gpt-5.3-codex-spark"),
    "claude": ("opus", "sonnet", "haiku", "claude-opus-5", "claude-sonnet-5"),
    "agy": {},
}


def _valid_model(value):
    return isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:/-]*(?:\[1m\])?", value) is not None


def _codex_models(output):
    data = json.loads(output)
    models = data.get("models") if isinstance(data, dict) else None
    if not isinstance(models, list):
        return []
    return [item["slug"] for item in models if isinstance(item, dict)
            and item.get("visibility") == "list" and _valid_model(item.get("slug"))]


def _claude_models(output):
    for line in output.splitlines():
        data = json.loads(line)
        if not isinstance(data, dict) or data.get("type") != "control_response":
            continue
        response = data.get("response")
        if not isinstance(response, dict) or response.get("request_id") != "catalog-probe":
            continue
        payload = response.get("response")
        if response.get("subtype") != "success" or not isinstance(payload, dict):
            return []
        models = payload.get("models")
        if not isinstance(models, list):
            return []
        # "default" resets Claude's preference; it is not a model identifier.
        return [value for item in models if isinstance(item, dict)
                for value in (item.get("value"), item.get("resolvedModel"))
                if value != "default" and _valid_model(value)]
    return []


def _probe(command, *, env, cwd=None, request=None, timeout=3):
    # npm launchers can leave a child holding stdout open after the parent dies.
    with subprocess.Popen(command, env=env, cwd=cwd, text=True, start_new_session=True,
                          stdin=subprocess.PIPE if request is not None else subprocess.DEVNULL,
                          stdout=subprocess.PIPE, stderr=subprocess.DEVNULL) as process:
        try:
            output, _ = process.communicate(request, timeout=timeout)
        except (subprocess.TimeoutExpired, KeyboardInterrupt):
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            process.communicate()
            raise
        if process.returncode:
            raise subprocess.CalledProcessError(process.returncode, command)
        return output


def _agy_level(model, label):
    """Return (plain ID, level) when an Antigravity row encodes one known effort in both fields."""
    normalized = label.strip().casefold()
    for level in agy.EFFORTS:
        if level == "default":
            continue
        suffix = "-" + level
        if model.endswith(suffix) and normalized.endswith(f"({level})"):
            return model[:-len(suffix)], level
    return None


def _agy_models():
    from . import runtime
    from .external_launch import builtin_environment

    bundled = agy.in_managed_workspace()
    executable = agy.executable(bundled=bundled)
    if not executable:
        return {}
    config = runtime.runtime_config_base()
    original = builtin_environment(os.environ)
    if bundled:
        agy.check_local_image_mounts()
        if not getattr(config, "_agy_state_mounted", False) or not agy.state_mounted():
            return {}
        runtime.strip_unforwarded_agy_credentials(config, original)
    settings = agy.native_settings()
    aliases = agy.custom_model_aliases(settings)
    key = None
    if agy.native_model_provider(settings) == "gemini":
        key = agy.native_api_key(config, original, bundled=bundled)
        if not key:
            return {}
    env = agy.native_probe_environment(runtime.provider_transport_environment(config, original))
    env["PATH"] = paths.coordinator_path(env)
    # Project-local settings have no role in picking a built-in workflow model.
    with tempfile.TemporaryDirectory(prefix="agent-box-models-") as cwd:
        version = agy.version_tuple(_probe([executable, "--version"], env=env, cwd=cwd).strip())
        if version is None or version < agy.MIN_VERSION:
            return {}
        if key:
            env = env | {agy.API_KEY_ENV: key}
        output = _probe([executable, "models"], env=env, cwd=cwd, timeout=12)
    grouped = {}
    for line in output.splitlines():
        model, tab, label = line.partition("\t")
        if not (tab and label.strip() and "\t" not in label and agy.valid_model(model) and model not in aliases):
            continue
        parsed = _agy_level(model, label)
        if parsed:
            plain, level = parsed
            # A custom alias owns the plain ID, so this row keeps its full one.
            grouped.setdefault(model if plain in aliases else plain, set()).add(level)
        else:
            grouped.setdefault(model, set())
    return {model: tuple(sorted(levels, key=agy.EFFORTS.index)) for model, levels in grouped.items()}


def load_models(provider):
    """Return model IDs, or Antigravity's ``{model: listed levels}``, with probes bounded and quiet."""
    from . import runtime
    from .external_launch import builtin_environment

    try:
        if provider == "mcode":
            return BUNDLED_MODELS[provider]
        if provider == "agy":
            return _agy_models()
        original = builtin_environment(os.environ)
        search = paths.coordinator_path(original)
        executable = shutil.which(provider, path=search)
        if not executable:
            return BUNDLED_MODELS[provider]
        executable = str(Path(executable).resolve())
        env = runtime.provider_transport_environment(runtime.runtime_config_base(), original)
        env["PATH"] = search
        if provider == "codex":
            output = _probe([executable, "debug", "models"],
                            env={**env, "CODEX_HOME": str(CODEX_HOME)})
            models = _codex_models(output)
        else:
            # Initialization writes state even with session persistence disabled.
            # Keep it outside the user's settings and clean up refreshed credentials.
            with tempfile.TemporaryDirectory(prefix="agent-box-models-") as directory:
                credentials = CLAUDE_HOME / ".credentials.json"
                if credentials.is_file():
                    target = Path(directory) / ".credentials.json"
                    fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
                    with os.fdopen(fd, "wb") as destination, credentials.open("rb") as source:
                        shutil.copyfileobj(source, destination)
                env["CLAUDE_CONFIG_DIR"] = directory
                for key in ("CLAUDECODE", "CLAUDE_CODE_SESSION_ID"):
                    env.pop(key, None)
                output = _probe([
                    executable, "-p", "--safe-mode", "--no-session-persistence",
                    "--input-format", "stream-json", "--output-format", "stream-json",
                    "--verbose", "--tools", "", "--strict-mcp-config", "--mcp-config",
                    '{"mcpServers":{}}', "--setting-sources", "",
                ], request=json.dumps({"type": "control_request", "request_id": "catalog-probe",
                                     "request": {"subtype": "initialize"}}) + "\n",
                    cwd=directory, env=env)
                models = _claude_models(output)
        return tuple(dict.fromkeys(models)) or BUNDLED_MODELS[provider]
    except (AgentBoxError, OSError, ValueError, subprocess.SubprocessError):
        return BUNDLED_MODELS[provider]


def load_model_catalogs():
    """Probe CLI model catalogs in parallel on the menu's first model picker use."""
    with ThreadPoolExecutor(max_workers=3) as executor:
        return dict(zip(BUNDLED_MODELS, executor.map(load_models, BUNDLED_MODELS)))
