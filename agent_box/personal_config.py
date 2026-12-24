"""The owner's settings for one project, stored on the host instead of in its repository.

A repository must not grant itself credentials, the desktop browser or host
networking, so ``project_config`` keeps ``.agent-box.json`` narrow. This layer
is where the owner makes those choices for one project. It is keyed by the
project's path: nothing inside a checkout can select another project's file.
"""
from __future__ import annotations

import copy
import hashlib
import json
from pathlib import Path

from . import config as config_module, migrations
from .config import Config
from .errors import AgentBoxError
from .project_config import (PROJECT_FIELDS, _fields, _unique_object, check_fields, field_rule, merge, project_path)
from .project_config import apply as apply_project

_DEFAULTS = Config()
#: What this layer may set beyond a project file. These lie beneath that file,
#: which cannot name them, so every reader of the layer under the project
#: overlay sees them too. Settings that apply_config writes to files shared by
#: all projects stay global, as do tokens, account-wide limits, the standing
#: grant and the proxy address: the saved proxy login must not follow a new one.
GRANT_FIELDS = {
    "agents": {"default": str,
               **{name: {"remote_control": bool, "bypass_permissions": bool} for name in ("claude", "codex", "agy")},
               "host_env": _fields(_DEFAULTS.agents.host_env.to_dict()),
               "proxy": {"enabled": bool, "no_proxy": str}},
    "box": {"network": {"mode": str, "host_ports": list}, "audio": bool,
            "links": _fields(_DEFAULTS.box.links.to_dict()), "env": {"forward": list, "set": dict}},
    "credentials": _fields(_DEFAULTS.credentials.to_dict()),
    "tracker": {"enabled": bool},
    "workflow": {"enabled": bool},
    "host": {"personal_browser": _fields(_DEFAULTS.host.personal_browser.to_dict()),
             "notifications": {"enabled": bool}},
}
# The repository's binding names its tracker; a second identity here could only contradict it.
PERSONAL_FIELDS = merge({key: value for key, value in PROJECT_FIELDS.items() if key != "tracker"}, GRANT_FIELDS)
#: Sections a session snapshot omits, because it never needs them and some hold environment values.
_HOST_ONLY = (("host",), ("agents", "host_env"), ("agents", "proxy"), ("box", "env"), ("credentials", "git"))


def personal_field(path):
    return field_rule(PERSONAL_FIELDS, path)


def _leaves(data, rule, path=()):
    """Settings with their values; a free-keyed object such as ``box.env.set`` is one setting."""
    for key, value in data.items():
        if isinstance(rule[key], dict):
            yield from _leaves(value, rule[key], (*path, key))
        else:
            yield (*path, key), value


def _nested(leaves):
    result = {}
    for path, value in leaves:
        target = result
        for part in path[:-1]:
            target = target.setdefault(part, {})
        target[path[-1]] = copy.deepcopy(value)
    return result


def _lookup(data, path):
    for part in path:
        data = data[part]
    return data


def split(settings):
    """Grants go beneath the project file; settings it may also name go above it."""
    leaves = list(_leaves(settings, PERSONAL_FIELDS))
    return (_nested(item for item in leaves if field_rule(GRANT_FIELDS, item[0]) is not None),
            _nested(item for item in leaves if field_rule(GRANT_FIELDS, item[0]) is None))


def project_root(root=None):
    """The checkout whose choices apply; only a registered task worktree borrows its main checkout's."""
    from .workflow_state import managed_main_checkout

    root = project_path().parent if root is None else Path(root)
    return managed_main_checkout(root) or root


def directory():
    return config_module.CONFIG_FILE.parent / "projects"


def file_for(root):
    """``root`` is a :func:`project_root`."""
    return directory() / (hashlib.sha256(str(root.resolve()).encode(errors="surrogateescape")).hexdigest()[:16] + ".json")


def validate(settings, path, *, baseline=None, project=None):
    """Check one layer; with ``baseline``, also the settings it makes with this host's other layers."""
    where = f"Invalid personal project settings: {path}"
    if not isinstance(settings, dict):
        raise AgentBoxError(f"{where}: expected a JSON object")
    check_fields(settings, PERSONAL_FIELDS, where, "a personal project field")
    try:
        config_module._check_saved_fields(settings, Config.from_dict(settings))
        merged = Config.from_dict(merge(Config().to_dict(), settings))
        errors = (merged.workflow.validate() + merged.box.validate() + merged.host.personal_browser.validate())
    except AgentBoxError as exc:
        raise AgentBoxError(f"{where}: {exc}") from None
    if settings.get("host", {}).get("notifications", {}).get("enabled"):
        errors.append("host.notifications.enabled can only turn notifications off here; enable them in agent-box config")
    if baseline is not None and not errors:
        from .kubeconfigs import validate as check_kubeconfigs

        result = layered(baseline, project or {}, settings)
        errors = config_module.validate(result)
        check_kubeconfigs(result)
    if errors:
        raise AgentBoxError(f"{where}: {errors[0]}")


def load(root):
    path = file_for(root)
    if path.is_symlink():
        raise AgentBoxError(f"Refusing symlink: {path}")
    try:
        data = json.loads(path.read_text(), object_pairs_hook=_unique_object)
    except FileNotFoundError:
        return {}
    except (OSError, ValueError):
        raise AgentBoxError(f"Invalid personal project settings: {path}: cannot read JSON object") from None
    data = migrations.PERSONAL_CONFIG.prepare(data)
    if data.get("path") != str(root.resolve()) or data.keys() - {"version", "path", "settings"}:
        raise AgentBoxError(f"Invalid personal project settings: {path}: expected settings for {root.resolve()}")
    validate(data.get("settings"), path)
    return data["settings"]


def save(root, settings, *, baseline, project=None):
    path = file_for(root)
    if path.is_symlink():
        raise AgentBoxError(f"Refusing symlink: {path}")
    validate(settings, path, baseline=baseline, project=project)
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    migrations.write(path, {"path": str(root.resolve()), "settings": settings}, migrations.PERSONAL_CONFIG, mode=0o600)


def _names(root):
    # A box mounts the project at the path it was started from, where the links leading there may not exist.
    return sorted({str(root), str(root.resolve())})


def current(base, root=None):
    """This project's settings and the names that identify it: the session's copy, else the host's file."""
    from .runtime import inside_box

    snapshot = getattr(base, "_personal_snapshot", None)
    if inside_box():
        if snapshot is None:
            return {}, []
    elif snapshot is None and not directory().is_dir():
        return {}, []
    root = project_root(root)
    names = _names(root)
    if snapshot is not None and set(names) & set(snapshot["projects"]):
        return snapshot["settings"], names
    return ({} if inside_box() else load(root)), names


def host_settings():
    """The current project's saved file, for host readers of settings a session snapshot omits."""
    return load(project_root()) if directory().is_dir() else {}


def layered(base, project, settings, names=()):
    """Global < project file < personal settings, with grants beneath the project file."""
    grants, overrides = split(settings)
    if settings:
        before = base.to_dict()
        granted = Config.from_dict(merge(before, grants))
        # Session policy travels as private attributes, which the schema does not carry.
        granted.__dict__.update({key: value for key, value in base.__dict__.items() if key.startswith("_")})
        granted._personal = {
            "projects": list(names), "settings": copy.deepcopy(settings),
            "global": _nested((path, _lookup(before, path)) for path, _ in _leaves(grants, GRANT_FIELDS))}
        if "credentials" in grants:
            # Selecting other files for this project must not declassify the global ones.
            from .paths import private_path_overrides
            granted._private_paths = tuple(map(str, private_path_overrides(base, {})))
        base = granted
    return apply_project(base, merge(project, overrides))


def snapshot(personal):
    """What a session keeps, including the global values another project opened from it returns to."""
    def rendered(data):
        return _nested((path, value) for path, value in _leaves(data, PERSONAL_FIELDS)
                       if not any(path[:len(prefix)] == prefix for prefix in _HOST_ONLY))

    return {"projects": personal["projects"], "settings": rendered(personal["settings"]),
            "global": rendered(personal["global"])}


def from_snapshot(data):
    """A checked session copy; ValueError marks a snapshot of another shape."""
    if (not isinstance(data, dict) or data.keys() != {"projects", "settings", "global"}
            or not isinstance(data["projects"], list) or not all(isinstance(name, str) for name in data["projects"])):
        raise ValueError
    for name in ("settings", "global"):
        validate(data[name], "session snapshot")
    return data


def turned_off_notifications(config):
    personal = getattr(getattr(config, "_project_base", config), "_personal", None) or {}
    return personal.get("settings", {}).get("host", {}).get("notifications", {}).get("enabled") is False
