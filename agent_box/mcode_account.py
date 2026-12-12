"""Read the public production CLI's file-backed login without refreshing it."""
import base64
import hashlib
import json
import os
import time
from dataclasses import dataclass, field
from pathlib import Path

from . import mcode, paths
from .atomicio import read_shared_file
from .errors import AgentBoxError


@dataclass(frozen=True)
class Login:
    identity: str
    region: str
    token: str = field(repr=False)

    @property
    def quota_url(self):
        host = {"en": "platform.minimax.io", "cn": "www.minimaxi.com"}[self.region]
        return f"https://{host}/v1/api/openplatform/coding_plan/remains?business=Agent&device_platform=mcode"


def profile_directory(environment, args=()):
    for name in (mcode.DATA_ENV, "MAVIS_DATA_DIR"):
        value = environment.get(name, "").strip()
        if value:
            return Path(os.path.abspath(paths.expand_user(value)))
    profile = mcode.invocation(args).profile or environment.get("MINIMAX_PROFILE") or "default"
    mcode.check_profile(profile)
    from . import runtime
    if runtime.inside_box() and runtime.KEEPER_PATH.is_file():
        if not mcode.profiles_mounted():
            raise AgentBoxError(mcode.STATE_UNAVAILABLE)
        return paths.CONTAINER_MCODE_ROOT / profile
    return paths.mcode_profile_home(profile)


def _document(path):
    raw, info = read_shared_file(path)
    if raw is None or (path.name == "auth.json" and (info.st_uid != os.getuid() or info.st_mode & 0o077)):
        raise ValueError
    doc = json.loads(raw)
    if not isinstance(doc, dict):
        raise ValueError
    return doc


def login(directory, environment):
    """The native credential key includes the absolute path as seen by the CLI."""
    try:
        region = environment.get("MAVIS_REGION")
        if not region:
            prefs = _document(directory / "preferences/mcode-region.json")
            if prefs["version"] != 1:
                raise ValueError
            region = prefs["regions"]["prod"]
        if region not in ("en", "cn"):
            raise ValueError
        auth = directory / "auth"
        store = auth / "prod" / region / "mcode-public"
        state = _document(store / "auth-state.json")
        credentials = _document(store / "auth.json")
        digest = hashlib.sha256(f"{auth}\0mcode-public".encode()).digest()
        account = base64.urlsafe_b64encode(digest).decode().rstrip("=")
        key = f"com.minimax.mcode.oauth.prod.{region}\0{account}"
        record = credentials["records"][key]
        generation, expires = state["generation"], state["expiresAtMs"]
        if (state["schemaVersion"] != 2 or state["status"] != "authenticated" or state["storeKind"] != "file"
                or state["region"] != region or state["buildEnv"] != "prod"
                or credentials["schemaVersion"] != 1 or record["schemaVersion"] != 1
                or record["tokenType"] != "Bearer" or type(generation) is not int or generation < 1
                or type(expires) is not int or expires <= time.time() * 1000):
            raise ValueError
        for item in (state, record):
            if (item["clientId"] != "mcode-public" or item["audience"] != "agent-backend"
                    or item["scopes"] != ["agent.default"] or item["generation"] != generation
                    or item["expiresAtMs"] != expires):
                raise ValueError
        token, epoch = record["accessToken"], record["loginEpoch"]
        if (not isinstance(token, str) or not token or not token.isascii() or not token.isprintable()
                or not isinstance(epoch, str) or not epoch):
            raise ValueError
        identity = hashlib.sha256(f"{key}\0{epoch}".encode()).hexdigest()
        return Login(identity, region, token)
    except (OSError, KeyError, TypeError, ValueError, AgentBoxError):
        raise AgentBoxError("MiniMax file login missing, expired or inconsistent. Sign in with mcode login.") from None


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
