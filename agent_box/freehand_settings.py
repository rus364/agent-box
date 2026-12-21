"""Own individual entries in the one profile Freehand shares with running boxes."""
from contextlib import contextmanager
from copy import deepcopy
import fcntl
import hashlib
import json
import os
import stat

from . import agy_settings, browser, paths
from .errors import AgentBoxError


def _launcher(arguments):
    return (f"if test -f /run/.containerenv; then exec {paths.CONTAINER_LAUNCHER} {arguments}; "
            f"else exec agent-box {arguments}; fi")


NOTIFY_COMMAND = _launcher("notify freehand")
BROWSER_SERVER = {
    "command": "/bin/sh",
    "args": ["-c", _launcher("_browser freehand")],
    "env": {browser.FREEHAND_SOCKET: "${" + browser.FREEHAND_SOCKET + "}"},
}


@contextmanager
def _locked(home):
    # Freehand replaces config.json, so locking the JSON inode would miss a trust edit.
    path = home / "config.lock"
    fd = os.open(path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise AgentBoxError(f"Expected a regular Freehand lock file at {path}")
        fcntl.flock(fd, fcntl.LOCK_EX)
        if home.is_symlink() or not os.path.samestat(os.fstat(fd), path.lstat()):
            raise AgentBoxError(f"Freehand lock changed at {path}. Retry apply.")
        yield
    finally:
        os.close(fd)


def _receipt(key, value):
    # A refresh may change the command. Only the exact last publication is replaceable.
    return key + ":" + hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()


def _notifications(data, owned, added, enabled, path):
    hooks = data.get("hooks", {})
    if not isinstance(hooks, dict) or not isinstance(hooks.get("post_turn", []), list):
        raise AgentBoxError(f"Invalid Freehand hooks in {path}. Expected a hooks object and post_turn array.")
    turns = hooks.get("post_turn", [])
    index = next((i for i in reversed(range(len(turns))) if isinstance(turns[i], str)
                  and _receipt("post_turn", turns[i]) in owned), None)
    if enabled:
        if index is not None:
            turns[index] = NOTIFY_COMMAND
        elif not any((item.get("command") if isinstance(item, dict) else item) == NOTIFY_COMMAND for item in turns):
            turns.append(NOTIFY_COMMAND)
            index = len(turns) - 1
        if index is not None:
            if "hooks" not in data or "hooks" in owned:
                added.add("hooks")
            if "post_turn" not in hooks or "post_turn" in owned:
                added.add("post_turn")
            data.setdefault("hooks", hooks)["post_turn"] = turns
            added.add(_receipt("post_turn", NOTIFY_COMMAND))
    elif index is not None:
        del turns[index]
        if not turns and "post_turn" in owned:
            del hooks["post_turn"]
        if not hooks and "hooks" in owned:
            del data["hooks"]

    # Avoid a second local alert for longer turns, unless the user chose one.
    if "notify" not in data or ("notify:off" in owned and data["notify"] == "off"):
        if enabled:
            data["notify"] = "off"
            added.add("notify:off")
        else:
            data.pop("notify", None)


def _browser(data, owned, added, enabled, path, report):
    servers = data.get("mcp_servers", {})
    if not isinstance(servers, dict):
        raise AgentBoxError(f"Invalid Freehand mcp_servers in {path}. Expected an object.")
    name = browser.SERVER
    if name in servers and _receipt(name, servers[name]) not in owned:
        if enabled:
            report.append(f"preserved existing Freehand {name} in {path}. Cannot register the isolated browser.")
        return
    if enabled:
        if "mcp_servers" not in data or "mcp_servers" in owned:
            added.add("mcp_servers")
        data.setdefault("mcp_servers", servers)[name] = BROWSER_SERVER
        added.add(_receipt(name, BROWSER_SERVER))
    elif name in servers:
        del servers[name]
        if not servers and "mcp_servers" in owned:
            del data["mcp_servers"]


def reconcile(*, notifications, isolated_browser, report):
    home = paths.FREEHAND_HOME
    path = home / "config.json"
    marker = home / ".agent-box-settings.json"
    try:
        if not (notifications or isolated_browser or agy_settings._receipt_exists(marker)):
            return
        with _locked(home):
            data, original, info = agy_settings._read(path, provider="Freehand")
            ownership = agy_settings._ownership(marker, path, original, provider="Freehand")
            before = deepcopy(data)
            added = set()
            _notifications(data, ownership[0], added, notifications, path)
            _browser(data, ownership[0], added, isolated_browser, path, report)
            if agy_settings._publish(path, data, data != before, original, info, marker, ownership,
                                     sorted(added), provider="Freehand"):
                report.append(f"updated agent-box entries in {path}")
    except (OSError, ValueError) as exc:
        raise AgentBoxError(f"Cannot reconcile Freehand configuration {path} ({exc})") from exc
