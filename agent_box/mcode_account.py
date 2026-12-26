"""Validate the native MiniMax login and leave credential writes to mcode."""
import base64
import contextlib
import hashlib
import json
import os
import re
import sqlite3
import subprocess
import time
from dataclasses import dataclass, field
from pathlib import Path

from . import mcode, paths, usage_process
from .atomicio import read_shared_file
from .errors import AgentBoxError, SharedFileConflict


class MissingProfiles(AgentBoxError):
    """The workspace needs a different mount, not a new login."""


class UnsupportedBillingFormat(AgentBoxError):
    """A configuration error cannot authorize an automatic change of provider."""


@dataclass(frozen=True)
class Login:
    identity: str
    region: str
    token: str = field(repr=False)
    expires: int = 0

    @property
    def quota_url(self):
        host = {"en": "platform.minimax.io", "cn": "www.minimaxi.com"}[self.region]
        return f"https://{host}/v1/api/openplatform/coding_plan/remains?business=Agent&device_platform=mcode"


def configured_environment(config=None):
    """Select the account of an ordinary launch, without preparing any integrations."""
    from . import runtime
    from .launch_options import LaunchOptions
    config = config or runtime.runtime_config_base()
    from .external_launch import builtin_environment
    env = {**builtin_environment(os.environ), **config.box.env.overlay().set}
    explicit = runtime.mcode_explicit_env(config, LaunchOptions())
    if runtime.inside_box() and runtime.KEEPER_PATH.is_file():
        data = mcode.workspace_environment([], env, explicit=explicit)
        if mcode.PROFILE_DIR_ENV in data:
            profile = paths.mcode_profile_name(Path(data[mcode.PROFILE_DIR_ENV]))
            if not profile:
                raise MissingProfiles(mcode.profile_unavailable_error("default"))
            if not mcode.profile_mounted(profile):
                raise MissingProfiles(mcode.profile_mount_error(profile))
    else:
        data = mcode.account_environment(env, Path.cwd(), explicit)
    env.update(data)
    return env


def profile_directory(environment, args=()):
    call = mcode.invocation(args)
    if call.data_dir:
        return Path(os.path.abspath(call.data_dir))
    # Native children selecting another profile ignore the parent's directory.
    # The launch path clears this marker for explicit directory overrides.
    if not mcode.selects_native_profile(environment, call):
        for name in (mcode.DATA_ENV, "MAVIS_DATA_DIR"):
            value = environment.get(name, "").strip()
            if value:
                return Path(os.path.abspath(paths.expand_user(value)))
    profile = call.profile or environment.get("MINIMAX_PROFILE") or "default"
    mcode.check_profile(profile)
    from . import runtime
    if runtime.inside_box() and runtime.KEEPER_PATH.is_file():
        if not mcode.profile_mounted(profile):
            raise MissingProfiles(mcode.profile_mount_error(profile))
        return paths.mcode_profile_home(profile)
    if environment.get("HOME", str(paths.HOST_HOME)) != str(paths.HOST_HOME):
        raise mcode.ProfileError("MiniMax HOME differs from the account home. Set MINIMAX_DATA_DIR explicitly.")
    return paths.mcode_profile_home(profile)


def _document(path):
    raw, info = read_shared_file(path)
    if raw is None or (path.name == "auth.json" and (info.st_uid != os.getuid() or info.st_mode & 0o077)):
        raise ValueError
    doc = json.loads(raw)
    if not isinstance(doc, dict):
        raise ValueError
    return doc


def credential_key(directory, region):
    digest = hashlib.sha256(f"{directory / 'auth'}\0mcode-public".encode()).digest()
    account = base64.urlsafe_b64encode(digest).decode().rstrip("=")
    return f"com.minimax.mcode.oauth.prod.{region}\0{account}"


def selected_region(directory, environment):
    """Only an unconfigured profile may leave the choice to the CLI."""
    try:
        region = environment.get("MAVIS_REGION")
        if not region:
            raw, _ = read_shared_file(directory / "preferences/mcode-region.json")
            if raw is None:
                return None
            prefs = json.loads(raw)
            if type(prefs["version"]) is not int or prefs["version"] != 1:
                raise ValueError
            region = prefs["regions"]["prod"]
        if region not in ("en", "cn"):
            raise ValueError
        return region
    except (OSError, KeyError, TypeError, ValueError, RecursionError):
        raise UnsupportedBillingFormat("Check MAVIS_REGION or the MiniMax profile region (en or cn)") from None


class RenewalConflict(SharedFileConflict):
    """A renewal that did not end on the asking account: a repeated read would quietly answer for another."""


def login(directory, environment, *, allow_refresh=False, allow_expired=False):
    """The native credential key includes the absolute path as seen by the CLI.

    allow_expired only identifies the account, for limits already cached for it.
    """
    try:
        region = selected_region(directory, environment)
        if region is None:
            raise ValueError
        auth = directory / "auth"
        store = auth / "prod" / region / "mcode-public"
        state = _document(store / "auth-state.json")
        # MiniMax publishes this state before replacing credentials, then commits authenticated.
        if state.get("status") == "refreshing":
            raise SharedFileConflict("MiniMax login is refreshing")
        credentials = _document(store / "auth.json")
        # An OAuth refresh can replace the pair between two individually stable reads.
        if state != _document(store / "auth-state.json"):
            raise SharedFileConflict("MiniMax login changed while reading credentials")
        key = credential_key(directory, region)
        record = credentials["records"][key]
        if not isinstance(record, dict):
            raise ValueError
        generation, expires = state["generation"], state["expiresAtMs"]
        if (state.get("status") == "authenticated" and type(generation) is int
                and type(record.get("generation")) is int and record["generation"] > generation):
            raise SharedFileConflict("MiniMax credentials are newer than the login state")
        if (state["schemaVersion"] != 2 or state["status"] != "authenticated" or state["storeKind"] != "file"
                or state["region"] != region or state["buildEnv"] != "prod"
                or credentials["schemaVersion"] != 1 or record["schemaVersion"] != 1
                or record["tokenType"] != "Bearer" or type(generation) is not int or generation < 1
                or type(expires) is not int or expires <= 0):
            raise ValueError
        for item in (state, record):
            if (item["clientId"] != "mcode-public" or item["audience"] != "agent-backend"
                    or item["scopes"] != ["agent.default"] or item["generation"] != generation
                    or item["expiresAtMs"] != expires):
                raise ValueError
        token, epoch = record["accessToken"], record["loginEpoch"]
        # The CLI rejects incomplete credentials even when the access token
        # has not expired. Never attempt a refresh from a read-only observer.
        if (not isinstance(token, str) or not token or not token.isascii() or not token.isprintable()
                or not isinstance(record["refreshToken"], str) or not record["refreshToken"]
                or not isinstance(epoch, str) or not epoch):
            raise ValueError
        principal = [record.get(k) for k in ("subject", "accountId")]
        if any(k in record and not isinstance(record[k], str) for k in ("subject", "accountId")):
            raise ValueError
        identity = hashlib.sha256(json.dumps([key, epoch, *principal]).encode()).hexdigest()
        if allow_expired or expires > time.time() * 1000:
            return Login(identity, region, token, expires)
        if not allow_refresh:
            raise ValueError
    except (SharedFileConflict, UnsupportedBillingFormat):
        raise
    except (OSError, KeyError, TypeError, ValueError, RecursionError, AgentBoxError):
        raise AgentBoxError("MiniMax file login missing, expired or inconsistent. Sign in with mcode login.") from None

    # The native CLI owns the refresh lock and the multi-file commit. Its list
    # command can exit successfully even when the login did not refresh.
    from .runtime import provider_transport_environment, runtime_config_base
    env = provider_transport_environment(runtime_config_base(), environment)
    for name in ("MINIMAX_PROFILE", "MAVIS_DATA_DIR", "__MAVIS_RUNTIME_MANAGED", mcode.BROKER):
        env.pop(name, None)
    env[mcode.DATA_ENV] = mcode.account_path(str(directory), Path.cwd())
    env["MAVIS_REGION"] = region
    executable = mcode.managed_binary("mcode")
    try:
        result = usage_process.run([executable, "provider", "list", "--json"],
                                   env=env, cwd=paths.HOST_HOME, stdin=subprocess.DEVNULL,
                                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=10)
        if result.returncode in (126, 127):
            raise FileNotFoundError
    except FileNotFoundError:
        if os.path.isabs(executable):
            raise AgentBoxError("The workspace MiniMax executable is missing. Check the workspace image.") from None
        raise AgentBoxError(
            "Cannot start mcode for login renewal. Add its installer directory and Node.js to the desktop "
            "launcher's PATH, or run mise exec -- agent-box usage mcode for a mise installation."
        ) from None
    except subprocess.TimeoutExpired:
        raise AgentBoxError("MiniMax login renewal exceeded 10 seconds. Allow at least 15 seconds for the usage command.") from None
    except (OSError, subprocess.SubprocessError):
        raise AgentBoxError("Cannot start mcode for login renewal. Check the executable and its interpreter.") from None
    try:
        renewed = login(directory, environment)
    except SharedFileConflict as exc:
        raise RenewalConflict(str(exc)) from None
    if renewed.identity != identity:
        raise RenewalConflict("MiniMax account changed during renewal. Retry usage.")
    return renewed


def quota(data):
    """Retain only the primary plan fields. The CLI displays the first model row."""
    rows = data.get("model_remains")
    status = data.get("base_resp", {})
    if (not isinstance(status, dict) or status.get("status_code", 0) != 0
            or not isinstance(rows, list) or not rows or not isinstance(rows[0], dict)):
        return {}
    fields = {"end_time", "weekly_end_time"}
    fields.update(f"current_{kind}_{field}" for kind in ("interval", "weekly")
                  for field in ("status", "remaining_percent", "total_count", "usage_count"))
    return {key: value for key, value in rows[0].items()
            if key in fields and type(value) in (int, float) and abs(value) < 2**53}


def windows(row):
    result = []
    for kind, seconds, end in (("interval", 18000, "end_time"), ("weekly", 604800, "weekly_end_time")):
        prefix = f"current_{kind}_"
        unlimited = row.get(prefix + "status") == 3
        percent = row.get(prefix + "remaining_percent")
        total, left = row.get(prefix + "total_count"), row.get(prefix + "usage_count")
        # Despite its name, usage_count is the remaining count in this endpoint.
        if percent is None and total is not None and total > 0 and left is not None:
            percent = 100 * left / total
        reset = row.get(end, 0) / 1000
        if unlimited:
            result.append({"seconds": seconds, "remaining": 100, "unlimited": True, "reset_at": None, "models": []})
        elif percent is not None and 0 <= percent <= 100 and reset > 0:
            result.append({"seconds": seconds, "remaining": percent, "reset_at": reset, "models": []})
    return result


@contextlib.contextmanager
def session_database(directory):
    database = directory / "v2/sqlite/runtime-state.sqlite"
    with contextlib.closing(sqlite3.connect(database.as_uri() + "?mode=ro", uri=True, timeout=1)) as db:
        db.execute("PRAGMA trusted_schema=OFF")
        db.execute("BEGIN")
        yield db


def session_model(directory, cwd, session):
    """Only the exact root conversation in the admitted workspace may be resumed."""
    try:
        with session_database(directory) as db:
            row = db.execute(
                "SELECT workspace_dir, extra_data_json FROM local_runtime_sessions "
                "WHERE session_id=? AND parent_session_id IS NULL AND archived=0 AND session_kind='conversation'",
                (session,)).fetchone()
            if row and row[0] == str(cwd):
                return json.loads(row[1]).get("effectiveModel")
    except sqlite3.OperationalError as exc:
        if getattr(exc, "sqlite_errorcode", 0) & 255 in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
            raise BlockingIOError("MiniMax session database busy") from exc
    except (sqlite3.Error, ValueError, TypeError, AttributeError, RecursionError):
        pass
    return None


def user_settings(directory, filename):
    """Concurrent browser and hook registrations are independent of the user's policy."""
    from . import atomicio, mcode_bridge, runtime
    data, _ = read_shared_file(directory / filename)
    if data is None:
        return {}
    doc = atomicio.parse_shared_json(data)
    if not isinstance(doc, dict):
        raise ValueError
    if filename == "mcp.json":
        servers = doc.get("mcpServers", {})
        for name in (runtime.BROWSER_MCP_SERVER_NAME, mcode_bridge.personal_browser.SERVER):
            if mcode_bridge.owned_server(servers.get(name), name):
                del servers[name]
        if not servers:
            doc.pop("mcpServers", None)
    else:
        if doc.get("enabled") is not True:
            raise ValueError
        hooks = doc.get("hooks", {})
        for event in mcode_bridge.HOOK_EVENTS:
            mcode_bridge.remove_owned_hook(hooks, event)
        if not hooks:
            doc.pop("hooks", None)
        doc.pop("enabled", None)
    return doc


def _config_fields(raw):
    from .atomicio import parse_shared_json
    from .yaml_mapping import document_lines, fields

    lines = document_lines(raw)
    if not lines:
        return None, {}
    if lines[0].lstrip().startswith("{"):
        doc = parse_shared_json("\n".join(lines))
        if not isinstance(doc, dict) or "<<" in doc:
            raise ValueError
        return None, doc
    indent = len(lines[0]) - len(lines[0].lstrip())
    mapping = {item.key: item for item in fields(lines, 0, len(lines), indent)}
    if any(name.startswith(("---", "...")) for name in mapping):
        raise ValueError
    return lines, mapping


def staged_config(folder):
    """A staged profile has no session lock. Distinguish it from YC by keys alone."""
    from .yaml_mapping import document_lines, top_level_keys

    path = Path(f"/proc/self/fd/{folder}/config.yaml")
    raw, _ = read_shared_file(path, preserve_special=True)
    if not raw:
        return False
    try:
        keys = top_level_keys(document_lines(raw))
    except (ValueError, RecursionError):
        return False
    return ("minimaxModelSource" in keys or "minimax_api" in keys
            or {"defaultModel", "custom_provider"} <= keys)


def _billing_setting(raw):
    """Inspect the same settings snapshot used for recovery without starting a second CLI."""
    from .yaml_mapping import fields, scalar_value, single_inline_field

    lines, mapping = _config_fields(raw)
    key = "minimaxModelSource"
    if lines is None:
        source = mapping.get(key, "token_plan")
        if source == "token_plan":
            return None
        api = mapping.get("minimax_api")
        if not isinstance(api, dict) or "<<" in api:
            raise ValueError
        value = api.get("apiKey")
    else:
        source = scalar_value(lines, mapping[key]) if key in mapping else "token_plan"
        if source == "token_plan":
            return None
        api = mapping.get("minimax_api")
        if not api:
            raise ValueError
        if api.value.lstrip().startswith("{"):
            setting = single_inline_field(api, "apiKey")
        else:
            if api.value.partition("#")[0].strip() or api.start + 1 >= api.end:
                raise ValueError
            first = lines[api.start + 1]
            nested = fields(lines, api.start + 1, api.end, len(first) - len(first.lstrip()))
            setting = next((item for item in nested if item.key == "apiKey"), None)
            if not setting:
                raise ValueError
        value = scalar_value(lines, setting)
        # MiniMax ignores non-string YAML values. Do not turn a boolean
        # or number into a literal credential in the disposable JSON.
        if not setting.value.lstrip().startswith(("'", '"')) and re.fullmatch(
                r"true|false|null|~|[-+]?(?:\d+\.?\d*|\.\d+)(?:e[-+]?\d+)?|0x[0-9a-f]+|0o[0-7]+|[-+]?\.(?:inf|nan)",
                value, re.I):
            raise ValueError
    if source != "minimax_api_key" or not isinstance(value, str):
        raise ValueError
    return value


def billing_key(raw, environment):
    """Return the selected native key, or None for Token Plan. Never expose parser input."""
    try:
        value = _billing_setting(raw)
    except (ValueError, RecursionError):
        raise UnsupportedBillingFormat(
            "Unsupported MiniMax config.yaml billing settings. Use minimaxModelSource: token_plan or "
            "minimax_api_key with a single minimax_api.apiKey scalar in a block mapping, inline mapping or JSON."
        ) from None
    if value is None:
        return None
    reference = re.fullmatch(r"\$\{([A-Za-z_][A-Za-z_0-9]*)\}", value)
    if reference:
        value = environment.get(reference[1], "")
    if not value.strip() or "$" in value:
        raise ValueError
    return value


def recovery_policy(cwd, environment, session=None, *, report_contention=False):
    """Bind the native billing source before launch and confirm its model at the root hook."""
    from . import herdr
    try:
        directory = profile_directory(environment)
        if any(environment.get(k) for k in ("MCODE_PROVIDER_API_KEY", "MINIMAX_API_KEY", "MAVIS_ACCESS_TOKEN",
                                             "MCODE_AUTH_PROVIDER", "MCODE_AUTH_BASE_URL")):
            return None
        raw, _ = read_shared_file(directory / "config.yaml")
        api_key = billing_key(raw or b"", environment)
        account = (["api", api_key, selected_region(directory, environment)] if api_key
                   else ["subscription", login(directory, environment).identity])
        selected = {k: v for k, v in environment.items() if k.startswith(("MCODE_", "MINIMAX_", "MAVIS_"))}
        selection = [account, selected]
        if session is not None:
            if not herdr.conversation(session, "mcode"):
                return None
            model = session_model(directory, cwd, session)
            if not isinstance(model, str) or not model.startswith("minimax/"):
                return None
            selection.extend([session, model, user_settings(directory, "hooks.json"),
                              user_settings(directory, "mcp.json")])
            if raw is not None:
                selection.append(hashlib.sha256(raw).hexdigest())
            files = [directory / "permission.json",
                     directory / "sessions" / session / "permission.json"]
            for parent in [cwd, *cwd.parents]:
                files.extend([parent / ".mcp.json", parent / ".minimax/hooks.json",
                              parent / ".minimax/permission.json"])
            for path in files:
                raw, _ = read_shared_file(path)
                if raw is None:
                    continue
                selection.append([str(path), hashlib.sha256(raw).hexdigest()])
        return hashlib.sha256(json.dumps(selection, sort_keys=True).encode()).hexdigest()
    except (SharedFileConflict, BlockingIOError):
        if report_contention:
            raise
        return None
    except (OSError, ValueError, AttributeError, TypeError, AgentBoxError):
        return None
