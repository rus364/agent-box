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
import os
import re
import stat
import sys
from pathlib import Path

from . import config as config_module, migrations
from .atomicio import read_json
from .config import AGENT_PROXY_ACTIVE, AGENT_PROXY_FILE, AGENT_PROXY_VARIABLES, Config
from .errors import AgentBoxError
from .repo_binding import command_root, direct_git_environment, git_dir, launch_root
from .project_config import (PROJECT_FIELDS, _fields, _unique_object, check_fields, check_tracker_server, field_rule, merge)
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
_HOST_ONLY = (("host",), ("agents", "proxy"), ("box", "env", "set"))


#: Variables that name places, such as PATH, HOME or XDG_CONFIG_HOME.
_LOCATION = re.compile(r".*(?:PATH|HOME|DIR)|KUBECONFIG|AGENT_BOX_WORKFLOW_STATE")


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
    """The main checkout of the repository, because all its worktrees are one project to their owner.

    Workflow commands move between them, so settings of their own would let one
    command mix two projects. Only a worktree that the repository itself lists
    counts: any directory can hold a .git file that names it.
    """
    from .git_workflow import worktree_inventory

    root = launch_root(Path.cwd()) if root is None else Path(root)
    marker = root / ".git"
    if marker.is_symlink() or not marker.is_file():
        return root
    environ = direct_git_environment()
    main, worktrees = worktree_inventory(root, environ=environ)
    if root not in worktrees:
        return root
    return main or git_dir(root, common=True, environ=environ)


def directory():
    return config_module.CONFIG_FILE.parent / "projects"


def used():
    """Whether any project has personal settings that this process can reach."""
    return _present(directory())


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
        errors = config_module.validate(result, reviewers=baseline.workflow.review)
        if settings.get("tracker", {}).get("enabled"):
            # Launches refuse this mismatch, so saving it would only postpone the message.
            provider = result.tracker.provider
            bound = (project or {}).get("tracker", {}).get("connections", {}).get(provider, {}).get("url")
            check_tracker_server(baseline.tracker.connection(provider).url, bound)
        check_kubeconfigs(result)
    if errors:
        raise AgentBoxError(f"{where}: {errors[0]}")


def load(root):
    path = file_for(root)
    data = _read(path)
    if data is None:
        return {}
    if data["path"] != str(root.resolve()):
        raise AgentBoxError(f"Invalid personal project settings: {path}: expected settings for {root.resolve()}")
    return data["settings"]


def _read(path):
    """One checked file, or None when absent; a FIFO or device could block the read forever."""
    try:
        kind = path.lstat().st_mode
    except FileNotFoundError:
        return None
    except OSError as exc:
        # Inheriting here would drop what the owner turned off for this project.
        raise AgentBoxError(f"Cannot read personal project settings: {path}: {exc.strerror}") from None
    if stat.S_ISLNK(kind):
        raise AgentBoxError(f"Refusing symlink: {path}")
    try:
        if not stat.S_ISREG(kind):
            raise ValueError
        data = json.loads(path.read_text(), object_pairs_hook=_unique_object)
    except (OSError, ValueError):
        raise AgentBoxError(f"Invalid personal project settings: {path}: cannot read JSON object") from None
    data = migrations.PERSONAL_CONFIG.prepare(data)
    if data.keys() != {"version", "path", "settings"}:
        raise AgentBoxError(f"Invalid personal project settings: {path}: unexpected fields")
    validate(data["settings"], path)
    return data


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
    if inside_box() and snapshot is None:
        return {}, []
    # Even a project without personal settings is named, or its first file would change running sessions.
    root = project_root(root)
    names = _names(root)
    if snapshot is not None and set(names) & set(snapshot["projects"]):
        return snapshot["settings"], names
    return ({} if inside_box() else load(root)), names


def saved_browser():
    """The desktop browser this project's owner chose, for a launch from a host session."""
    saved = config_module.load_config().to_dict()
    return Config.from_dict(merge(saved, {"host": load(project_root()).get("host", {})})).host.personal_browser


def layered(base, project, settings, names=()):
    """Global < project file < personal settings, with grants beneath the project file."""
    grants, overrides = split(settings)
    # A snapshot renders neither variables nor silence, but a launch inside its session still runs
    # under both, even when those are all the project's owner chose and the settings look empty.
    opened = getattr(base, "_personal_snapshot", None)
    if opened is not None and not set(names) & set(opened["projects"]):
        opened = None
    # Names alone still tell a project opened from this session that it belongs to another one.
    if settings or opened or names:
        before = base.to_dict()
        granted = Config.from_dict(merge(before, grants))
        # Session policy travels as private attributes, which the schema does not carry.
        granted.__dict__.update({key: value for key, value in base.__dict__.items() if key.startswith("_")})
        opened = opened or {"environment": (), "silenced": False, "restore": {},
                            "proxy": settings.get("agents", {}).get("proxy", {})}
        # Only a recorded name forwards an empty value, even one the global settings share.
        changed = {name for name, value in granted.box.env.set.items()
                   if base.box.env.set.get(name) != value or not value}
        granted._personal = {
            "projects": list(names), "settings": copy.deepcopy(settings), "silenced": opened["silenced"],
            "environment": sorted({*opened["environment"], *changed}),
            # Kept apart from the settings: a session has no address or login to use it with.
            "proxy": copy.deepcopy(opened["proxy"]),
            # Another project must find its programs and settings again. Other variables may hold secrets.
            "restore": {**{name: os.environ[name] for name in changed & os.environ.keys() if _LOCATION.fullmatch(name)},
                        **opened["restore"]},
            "global": _nested((path, _lookup(before, path)) for path, _ in _leaves(grants, GRANT_FIELDS))}
        if "credentials" in grants:
            # Selecting other files for this project must not declassify the global ones.
            from .paths import private_path_overrides
            granted._private_paths = tuple(map(str, private_path_overrides(base, {})))
        base = granted
    return apply_project(base, merge(project, overrides))


def rendered(settings):
    """The part of a layer a session keeps; its own variables stay as names, whose values its process has."""
    result = _nested((path, value) for path, value in _leaves(settings, PERSONAL_FIELDS)
                     if not any(path[:len(prefix)] == prefix for prefix in _HOST_ONLY))
    environment = settings.get("box", {}).get("env", {})
    if environment.get("set"):
        names = dict.fromkeys([*environment.get("forward", ()), *sorted(environment["set"])])
        result.setdefault("box", {}).setdefault("env", {})["forward"] = list(names)
    return result


def snapshot(personal, *, container):
    """What a session keeps, including the global values another project opened from it returns to."""
    return {**personal, "settings": rendered(personal["settings"]), "global": rendered(personal["global"]),
            # Only a host session changes projects, so a box does not learn the values it replaced.
            "restore": {} if container else personal["restore"]}


def from_snapshot(data):
    """A checked session copy; ValueError marks a snapshot of another shape."""
    if (not isinstance(data, dict) or data.keys() != {"projects", "settings", "global", "environment", "silenced", "restore", "proxy"}
            or not isinstance(data["restore"], dict) or not all(isinstance(value, str) for value in data["restore"].values())
            or any(not isinstance(data[key], list) or not all(isinstance(name, str) for name in data[key])
                   for key in ("projects", "environment"))):
        raise ValueError
    for name in ("settings", "global"):
        validate(data[name], "session snapshot")
    validate({"agents": {"proxy": data["proxy"]}}, "session snapshot")
    return data


def _present(path):
    try:
        path.lstat()
    except FileNotFoundError:
        return False
    except OSError:
        pass  # Reading it will say what is wrong.
    return True


def _left(opened, root):
    """Whether ``root`` is another project than the host session's, and either has personal settings."""
    if opened is not None and set(_names(root)) & set(opened["projects"]):
        return False
    if opened is not None and any(opened[key] for key in ("settings", "environment", "silenced", "proxy")):
        return True
    return _present(file_for(root))


def leave_session():
    """Restart this command without what another project's host session put into its environment.

    Undoing it later cannot work: paths and proxy logins are read before the
    new project's settings, and its own session would record the old values.
    """
    from . import mcode
    from .external_launch import builtin_environment
    from .launch_options import parse
    from .runtime import inside_box

    if not (snapshot_file := os.environ.get("AGENT_BOX_RUNTIME_CONFIG")) or inside_box():
        return
    try:
        opened = read_json(Path(snapshot_file)).get("personal")
        opened = from_snapshot(opened) if opened is not None else None
        # These two commands follow Git, so what they run belongs to the project it names.
        target = command_root() if parse(sys.argv[1:])[1][:1] in (["tracker"], ["workflow"]) else None
        if not _left(opened, project_root(target)):
            return
    except (AgentBoxError, OSError, ValueError, AttributeError):
        return  # Loading the configuration reports it.
    # An external API session keeps the variables it replaced in a file, which would bring them back later.
    environment = builtin_environment(os.environ)
    if environment.pop(AGENT_PROXY_ACTIVE, None) == "1":
        for name in AGENT_PROXY_VARIABLES:
            environment.pop(name, None)
    environment.pop(AGENT_PROXY_FILE, None)
    if opened is not None:
        names = set(opened["environment"])
        if names & mcode.ACCOUNT_ENV:
            # The CLI keeps the chosen account under other names, which restore it in every nested command.
            names |= mcode.ACCOUNT_ENV
        for name in names:
            environment.pop(name, None)
        environment.update(opened["restore"])
    if environment != dict(os.environ):
        os.execve(sys.executable, sys.orig_argv, environment)


def reopened(base, launch, root=None):
    """The layers for a project opened from a host session that belongs to another one.

    Undoing that project's choices in its snapshot cannot work: it may have
    dropped the tracker account or replaced the published ports. The host's
    saved settings are readable here, so start from them as a new terminal
    would, keeping only what the owner asked of this session by flag.
    """
    from .runtime import inside_box

    opened = getattr(base, "_personal_snapshot", None)
    # A session without a snapshot of its project is older than the first personal settings.
    if inside_box() or opened is None and not used():
        return base, launch
    if not _left(opened, project_root(root)):
        return base, launch
    fresh = config_module.load_config()
    for name in ("_private_paths", "_workflow_guidance", "_funes_profile"):
        if hasattr(base, name):
            setattr(fresh, name, getattr(base, name))
    if "tracker" in launch:
        fresh.tracker.connections = copy.deepcopy(base.tracker.connections)
    if opened and opened["silenced"]:
        launch = {key: value for key, value in launch.items() if key != "notify"}
    return fresh, launch


def record_environment(config, names):
    """Variables a launch adds by itself, such as its cluster's login, must not outlive the project either."""
    if personal := getattr(getattr(config, "_project_base", config), "_personal", None):
        added = set(names) - set(personal["environment"])
        personal["environment"] = sorted({*personal["environment"], *added})
        personal["restore"].update({name: os.environ[name] for name in added & os.environ.keys()
                                    if _LOCATION.fullmatch(name)})


def silence(config):
    """Whether the project turned notifications off; hooks learn it from the environment."""
    personal = getattr(config._project_base, "_personal", None)
    if not personal or personal["settings"].get("host", {}).get("notifications", {}).get("enabled") is not False:
        return False
    from .notify import NOTIFY_OFF_ENV
    personal.update(silenced=True, environment=sorted({*personal["environment"], NOTIFY_OFF_ENV}))
    return True


def speak_by_flag(config):
    """An explicit choice for this launch replaces the project's, so it follows the session everywhere."""
    if personal := getattr(config._project_base, "_personal", None):
        personal["silenced"] = False


def shared_switches(settings):
    """What a project turned on that installs skills or profiles in the homes all projects share."""
    box = settings.get("box", {})
    return ({name for name in ("tracker", "workflow") if settings.get(name, {}).get("enabled")}
            | ({"k3s"} if box.get("k3s", {}).get("enabled") else set())
            | {group for groups in config_module.TOOL_SKILLS.values() for group in groups if box.get("tools", {}).get(group)})


def enabled_anywhere(config):
    """``config`` with everything on that brings skills if any project turned it on, and files it could not read.

    Their skills and native profiles live in homes all projects share, so one
    project's choice must install them and another's must not remove them.
    """
    result = copy.deepcopy(config)
    problems = []
    try:
        entries = sorted(directory() / name for name in os.listdir(directory()) if name.endswith(".json"))
    except FileNotFoundError:
        entries = []
    except OSError as exc:
        # glob() would report an unreadable directory as an empty one.
        entries = []
        problems.append(f"cannot list personal project settings, keeping installed skills and profiles: {exc}")
    for path in entries:
        try:
            settings = _read(path)["settings"]
        except (AgentBoxError, OSError, TypeError) as exc:
            problems.append(f"skipped personal project settings, keeping installed skills and profiles: {exc}")
            continue
        for name in shared_switches(settings):
            if name in ("tracker", "workflow"):
                getattr(result, name).enabled = True
            elif name == "k3s":
                result.box.k3s.enabled = True
            else:
                result.box.tools.groups[name] = True
    return result, problems
