"""Host-side path resolution.

agent-box is meant to run from an arbitrary machine and directory. This module
centralizes every XDG-aware, host-side path so no other module hardcodes a
home layout.
"""
from __future__ import annotations

import errno
import hashlib
import os
import pwd
import re
import shutil
import stat
import unicodedata
from pathlib import Path


def coordinator_path(env):
    """Keep program and interpreter lookup stable across a change of workspace."""
    entries = os.get_exec_path(env)
    if env.get("PATH") == "" or all(map(os.path.isabs, entries)):
        return os.pathsep.join(entries)
    anchored = [str(Path(entry).absolute()) for entry in entries]
    if any(os.pathsep in entry for entry in anchored):
        from .errors import AgentBoxError
        raise AgentBoxError("Cannot anchor relative PATH entries from a directory containing ':'")
    return os.pathsep.join(anchored)


def anchor_ca_paths(env):
    """Keep trust roots relative to the coordinator when a managed tool changes cwd."""
    anchored = env.copy()
    for name in ("NODE_EXTRA_CA_CERTS", "SSL_CERT_FILE", "REQUESTS_CA_BUNDLE", "CURL_CA_BUNDLE"):
        if path := env.get(name):
            anchored[name] = str(Path(path).absolute())
    if directories := env.get("SSL_CERT_DIR"):
        entries = [str(Path(path).absolute()) if path else "" for path in directories.split(os.pathsep)]
        if any(os.pathsep in path for path in entries):
            from .errors import AgentBoxError
            raise AgentBoxError("Cannot anchor relative SSL_CERT_DIR entries from a directory containing ':'")
        anchored["SSL_CERT_DIR"] = os.pathsep.join(entries)
    return anchored


def anchored_launch_paths(env, *, include_profiles=False):
    """Preserve coordinator-relative launcher inputs across a change of working directory."""
    selected = {}
    names = ("XDG_CONFIG_HOME", "XDG_STATE_HOME", "XDG_CACHE_HOME", "XDG_DATA_HOME",
             "AGENT_BOX_CONFIG_DIR", "AGENT_BOX_STATE_DIR", "AGENT_BOX_WORKFLOW_STATE", "AGENT_BOX_AGENTS_DIR")
    if include_profiles:
        names += ("CODEX_HOME", "CLAUDE_CONFIG_DIR", "MISE_DATA_DIR")
    for name in names:
        if env.get(name, "").strip():
            selected[name] = str(expand_user(env[name]).absolute())
    # The rendered snapshot is a literal filename, unlike env_path overrides.
    if snapshot := env.get("AGENT_BOX_RUNTIME_CONFIG"):
        selected["AGENT_BOX_RUNTIME_CONFIG"] = str(Path(snapshot).absolute())
    return selected


def public_launcher() -> Path:
    """Preserve the installer's symlink rather than pinning its current venv."""
    command = shutil.which("agent-box")
    if command is None:
        from .errors import AgentBoxError
        raise AgentBoxError("agent-box is not on PATH; use uv tool update-shell or pipx ensurepath, then reopen your shell")
    return Path(command).absolute()


def passwd_home(uid: int | None = None) -> Path:
    """This process's real home directory, from the passwd database.

    Deliberately *not* ``Path.home()``/``os.path.expanduser("~")``: those
    consult ``$HOME`` first, so any shell (or a hostile/misconfigured
    environment) can point agent-box's build identity, bind mounts, state
    directories and container ``HOME`` at an arbitrary path. The passwd entry
    is the actual account home and is what ``--userns=keep-id`` maps back to
    on the host, so it is the only definition used here.

    Falls back to ``/`` only when the current UID has no passwd entry or the
    entry reports a non-absolute home -- a conservative, absolute value rather
    than a ``$HOME``-derived guess.
    """
    uid = os.getuid() if uid is None else uid
    try:
        home = Path(pwd.getpwuid(uid).pw_dir or "")
    except KeyError:
        home = Path("")
    return home if home.is_absolute() else Path("/")


# The real, passwd-derived home. ``$HOME`` never overrides this.
HOST_HOME = passwd_home()
CODEX_MANAGED_DIR = Path("/etc/codex")
CLAUDE_MANAGED_DIR = Path("/etc/claude-code")
CONTAINER_HERDR_IPC = Path("/dev/shm/agent-box-herdr")
CONTAINER_HERDR_TMUX = CONTAINER_HERDR_IPC.with_suffix(".tmux")
# A home workspace can expose installer-owned symlinks and virtual environments.
# Keep the container's executable and library outside that mount.
CONTAINER_LAUNCHER_ROOT = Path("/usr/local/lib/agent-box")


def env_path(name: str, default: Path, environ=None) -> Path:
    """Read an absolute-path environment variable, falling back safely.

    ``Path(os.environ.get(name, "")).expanduser()`` is a classic trap:
    ``Path("")`` normalizes to ``Path(".")``, which is truthy, so a naive
    ``... or default`` never falls back for an unset/empty variable and
    silently resolves to the current working directory instead. That bug
    previously caused ``agent-box`` to write real state (e.g. synced Claude
    skills) into whatever directory it happened to be invoked from.
    """
    value = (os.environ if environ is None else environ).get(name)
    if value is None or not value.strip():
        return default
    return expand_user(value)


def expand_user(value: str) -> Path:
    """``~``-expansion anchored on the passwd home, never on ``$HOME``.

    ``Path.expanduser()`` resolves ``~`` through ``$HOME`` when it is set, so
    a poisoned ``$HOME`` would silently redirect any tilde-using setting
    (``XDG_*``, ``CLAUDE_CONFIG_DIR``, a configured workspace root, ...) away
    from the real account home. This keeps tilde expansion consistent with
    :data:`HOST_HOME`.
    """
    if value == "~":
        return HOST_HOME
    if value.startswith("~/"):
        return HOST_HOME / value[2:]
    return Path(value)


XDG_CONFIG_HOME = env_path("XDG_CONFIG_HOME", HOST_HOME / ".config")
XDG_DATA_HOME = env_path("XDG_DATA_HOME", HOST_HOME / ".local/share")
XDG_CACHE_HOME = env_path("XDG_CACHE_HOME", HOST_HOME / ".cache")
XDG_STATE_HOME = env_path("XDG_STATE_HOME", HOST_HOME / ".local/state")


HOST_PRIVATE_STATE_ROOT = HOST_HOME / ".local/state/agent-box-private"
# Locks coordinate the same local engine across profiles, including when home is read-only.
HOST_LOCK_ROOT = Path("/dev/shm") / f"agent-box-locks-{os.getuid()}"


def cluster_admission_path(workspace_id: str) -> Path:
    """All profiles share one atomic ownership and retention decision per volume."""
    return HOST_PRIVATE_STATE_ROOT / f"k3s-admission-{workspace_id}"


def _profile_key(state_root: Path | None) -> str:
    return hashlib.sha256(os.fsencode((state_root or STATE_ROOT).resolve())).hexdigest()


def host_private_state(state_root: Path | None = None) -> Path:
    """Keep private files discoverable for mount checks across state profiles."""
    return HOST_PRIVATE_STATE_ROOT / _profile_key(state_root)


def launch_state(state_root: Path | None = None) -> Path:
    """Handoffs live only as long as the local processes and need no writable home."""
    return HOST_LOCK_ROOT / _profile_key(state_root)


def herdr_state_root(profile: Path | None = None) -> Path:
    return (profile or host_private_state()) / "herdr-desktop"


def herdr_scope_root() -> Path:
    return host_private_state() / "herdr-scopes"


def herdr_receipt_for_scope(scope: Path) -> Path:
    """Derive the profile from a discovered authorization, never from the receipt's contents."""
    from .errors import AgentBoxError
    profile = scope.parents[3]
    receipt = herdr_state_root(profile) / scope.name.partition("-")[2]
    if not all(_unredirected_private_path(HOST_PRIVATE_STATE_ROOT, path, path.resolve())
               for path in (scope, receipt)):
        raise AgentBoxError("Refusing redirected Herdr recovery state")
    return receipt


def _private_workspace_path(profile: Path, kind: str, workspace_id: str) -> Path:
    """Neither an intermediate link nor a workspace link grants access to another profile."""
    from .errors import AgentBoxError
    directory = profile / kind / workspace_id
    try:
        if _unredirected_private_path(profile.parent, directory, directory.resolve()):
            return directory
    except (OSError, RuntimeError):
        pass
    label = "launch" if kind == "launch-env" else kind
    raise AgentBoxError(f"cannot verify workspace {label} directory: {directory}")


def _unredirected_private_path(root: Path, source: Path, resolved: Path) -> bool:
    return resolved == root.parent.resolve() / root.name / source.relative_to(root)


def private_host_launch_root(workspace_id: str = "") -> Path:
    return _private_workspace_path(launch_state(), "host-launch-env", workspace_id)


def private_host_tmux_socket(host_root: Path) -> Path | None:
    key = hashlib.sha256(os.fsencode(host_root.resolve())).hexdigest()[:24]
    socket = HOST_PRIVATE_STATE_ROOT / ("tmux-" + key)
    return socket if len(os.fsencode(socket)) < 108 else None


def default_herdr_app_dir(environ=None) -> Path:
    return env_path("XDG_CONFIG_HOME", HOST_HOME / ".config", environ) / "herdr-app"


def herdr_app_dir(environ=None) -> Path:
    return env_path("HERDR_APP_HOME", default_herdr_app_dir(environ), environ)


def herdr_programs(directory=None) -> Path:
    directory = directory if directory is not None else herdr_app_dir()
    if not directory.is_absolute():
        from .errors import AgentBoxError
        raise AgentBoxError("Herdr Desktop needs an absolute configuration directory. Correct HERDR_APP_HOME or XDG_CONFIG_HOME")
    return directory / "programs.json"


def glab_config_dir() -> Path:
    """Follow glab's user config precedence without letting HOME redirect it."""
    default = HOST_HOME / ".config/glab-cli"
    if os.environ.get("GLAB_CONFIG_DIR", "").strip():
        return env_path("GLAB_CONFIG_DIR", default)
    if (default / "config.yml").is_file():
        return default
    return env_path("XDG_CONFIG_HOME", HOST_HOME / ".config") / "glab-cli"


# The login runtime directory comes from the real uid, not $XDG_RUNTIME_DIR,
# for the same reason HOST_HOME ignores $HOME: its sockets become bind mounts.
HOST_RUNTIME_DIR = Path("/run/user") / str(os.getuid())


def usage_panel_state() -> Path:
    return HOST_RUNTIME_DIR / "agent-box-usage-panel"


def usage_terminal_state() -> Path:
    return HOST_RUNTIME_DIR / "agent-box-usage-terminal"


def usage_refresh_lock(cache: Path, *, payload: bool = False) -> Path:
    # Native observations can publish while an HTTP refresh is cooling down.
    name = f"{cache.name}.payload.lock" if payload else f"{cache.name}.lock"
    return cache.parent / ".agent-box-usage-refresh" / name


def named_usage_cache(command_id: str) -> Path:
    # The ID stays the same across command edits and never becomes a path component.
    digest = hashlib.sha256(command_id.encode()).hexdigest()
    return XDG_CACHE_HOME / "agent-box/usage-commands" / f"{digest}.json"


def herdr_core_dirs():
    return {directory / "herdr-core" for directory in (
        HOST_RUNTIME_DIR, env_path("XDG_RUNTIME_DIR", HOST_RUNTIME_DIR),
        XDG_STATE_HOME, HOST_HOME / ".local/state",
    ) if directory.is_absolute()} | herdr_core_config_dirs()


def herdr_core_config_dirs():
    return {directory / "herdr-core" for directory in (XDG_CONFIG_HOME, HOST_HOME / ".config")
            if directory.is_absolute()}


def browser_user_data_dir(executable: str) -> Path | None:
    """Match native Linux Chrome/Chromium lookup without guessing other wrappers."""
    name = Path(executable).name
    if name in {"google-chrome", "google-chrome-stable", "chrome"}:
        product = "google-chrome"
    elif name in {"chromium", "chromium-browser"}:
        product = "chromium"
    else:
        return None
    override = os.environ.get("CHROME_USER_DATA_DIR")
    if override:
        path = Path(override)
        return path if path.is_absolute() else None
    config = os.environ.get("CHROME_CONFIG_HOME") or os.environ.get("XDG_CONFIG_HOME")
    if config:
        path = Path(config)
        return path / product if path.is_absolute() else None
    # Chrome may use HOME, while agent-box must never derive paths from it.
    if os.environ.get("HOME", str(HOST_HOME)) != str(HOST_HOME):
        return None
    return HOST_HOME / ".config" / product


def links_runtime_root() -> Path:
    """Coder/headless hosts may have no login-created /run/user directory; a
    fixed uid-scoped tmp root keeps Unix socket paths short without trusting
    TMPDIR. Inside a box Podman mounts the outer broker's socket directory at
    that same path, and a nested launcher stopping or preparing a broker there
    would reach the outer one, so it takes a namespace suffix as
    launcher_state_root does."""
    root = Path("/tmp") / f"agent-box-links-{os.getuid()}"
    if not Path("/run/.containerenv").is_file():
        return root
    return root.with_name(f"{root.name}-{Path('/proc/self/ns/mnt').stat().st_ino}")


LINKS_RUNTIME_DIR = links_runtime_root()

def launcher_state_root(shared: Path, environ=None) -> Path:
    """Keep nested builds and workspace records outside their parent's mounts.

    Podman creates missing bind parents as root. Even a writable parent would
    reuse the outer workspace records and read-only policy mount. A namespace
    suffix keeps the local directory stable for this box without aliasing a
    mounted parent launcher directory. Explicit test/user overrides still win.
    """
    env = os.environ if environ is None else environ
    if env.get("AGENT_BOX_STATE_DIR", "").strip() or not Path("/run/.containerenv").is_file():
        return shared
    namespace = Path("/proc/self/ns/mnt").stat().st_ino
    return HOST_HOME / ".local/share" / f"agent-box-launcher-{namespace}"


def state_roots(environ):
    """Use the launching or child environment for shared, launcher and workflow state."""
    data = env_path("XDG_DATA_HOME", HOST_HOME / ".local/share", environ)
    shared = env_path("AGENT_BOX_STATE_DIR", data / "agent-box", environ)
    local = launcher_state_root(shared, environ)
    return shared, local, env_path("AGENT_BOX_WORKFLOW_STATE", local / "workflow", environ)


_SHARED_STATE_ROOT, STATE_ROOT, WORKFLOW_STATE = state_roots(os.environ)


def private_workflow_roots(environ):
    """Selecting a different store does not release previous reviews to a new role."""
    shared, local, workflow = state_roots(environ)
    return {workflow, WORKFLOW_STATE, shared / "workflow", local / "workflow", STATE_ROOT / "workflow",
            HOST_HOME / ".local/share/agent-box/workflow", XDG_DATA_HOME / "agent-box/workflow",
            env_path("XDG_DATA_HOME", XDG_DATA_HOME, environ) / "agent-box/workflow"}


CONFIG_ROOT = env_path("AGENT_BOX_CONFIG_DIR", XDG_CONFIG_HOME / "agent-box")
HOST_SESSIONS_ROOT = STATE_ROOT / "runtime/host-sessions"
HOST_TMUX_CONFIG = Path(__file__).with_name("tmux.conf")
HOST_SESSION_RUNNER = Path(__file__).with_name("host_session.py")


def host_browser_output_root(state_root: Path, workspace_id: str) -> Path:
    return state_root / "runtime/host-browser-output" / workspace_id


CONTAINER_AGY_ROOT = HOST_HOME / ".gemini"
#: Boxes created before profiles were mounted at their native paths. Nothing new mounts it, but a
#: running box stays attachable, and must not block launches elsewhere, until it is stopped.
RUNNING_MCODE_ROOT = Path("/var/lib/agent-box/mcode")
FREEHAND_HOME = HOST_HOME / ".freehand"
AGY_USAGE_CACHE_DIR = XDG_CACHE_HOME / "agent-box/agy-usage"


def agy_settings_path(root=None) -> Path:
    return (CONTAINER_AGY_ROOT if root is None else root) / "antigravity-cli/settings.json"


def agy_permissions_marker_path(root=None) -> Path:
    return agy_settings_path(root).with_name(".agent-box-permissions.json")


def agy_oauth_paths(root=None) -> tuple[Path, ...]:
    directory = agy_settings_path(root).parent
    return (directory / "antigravity-oauth-token", directory / "antigravity-oauth-token-unified-session")


def agy_config_dir(root=None) -> Path:
    return (CONTAINER_AGY_ROOT if root is None else root) / "config"


def agy_hooks_path(root=None) -> Path:
    return agy_config_dir(root) / "hooks.json"


def agy_hooks_marker_path(root=None) -> Path:
    return agy_config_dir(root) / ".agent-box-hooks.json"


def agy_mcp_path(root=None) -> Path:
    return agy_config_dir(root) / "mcp_config.json"


def agy_skills_config_path(root=None) -> Path:
    return agy_config_dir(root) / "skills.json"


def agy_skills_marker_path(root=None) -> Path:
    return agy_config_dir(root) / ".agent-box-skills.json"


def agy_workflow_excluded_paths() -> tuple[Path, ...]:
    return (CONFIG_ROOT, XDG_CONFIG_HOME, HOST_HOME / ".config", HOST_HOME / ".ssh", HOST_HOME / ".gnupg",
            CLAUDE_HOME, DEFAULT_CLAUDE_HOME, CODEX_HOME, DEFAULT_CODEX_HOME, CONTAINER_AGY_ROOT, FREEHAND_HOME,
            AGENTS_DIR, DEFAULT_AGENTS_DIR, HOST_PRIVATE_STATE_ROOT, HOST_RUNTIME_DIR)


MCODE_PROFILES_HOME = HOST_HOME
CONTAINER_LAUNCH_ENV = Path("/var/lib/agent-box/launch-env")
CONTAINER_NOTIFY_EVENTS = CONTAINER_LAUNCH_ENV.with_name("notify-events")
CONTAINER_FUNES = CONTAINER_LAUNCH_ENV.with_name("funes")
CONTAINER_FUNES_HOME = CONTAINER_LAUNCH_ENV.with_name("funes-home")
DEFAULT_FUNES_HOME = HOST_HOME / ".funes"
FUNES_HOME = env_path("FUNES_HOME", DEFAULT_FUNES_HOME)


def notify_events_root(root: Path | None = None) -> Path:
    return (HOST_LOCK_ROOT if root is None else root) / "notify-host"


def mcode_profile_home(profile: str) -> Path:
    return MCODE_PROFILES_HOME / (".minimax" if profile == "default" else f".minimax-{profile}")


def mcode_profile_name(path: Path) -> str | None:
    """Recover the profile name from a native MiniMax directory."""
    if path.parent == MCODE_PROFILES_HOME:
        if path.name == ".minimax":
            return "default"
        if path.name.startswith(".minimax-") and path.name != ".minimax-default":
            return path.name.removeprefix(".minimax-")
    return None


def native_profile_entry(path, home=None):
    """Recognize a profile's contents even after Git removes the entire directory."""
    home = MCODE_PROFILES_HOME if home is None else Path(home)
    if not path.is_relative_to(home):
        return False
    parts = path.relative_to(home).parts
    return len(parts) > 1 and (parts[0] == ".minimax" or parts[0].startswith(".minimax-"))


def folded_path(path):
    """Git can retain another spelling after a private file or directory is removed."""
    return Path(unicodedata.normalize("NFC", os.fspath(path).casefold()))


def private_entry(path, folded, home):
    """Reuse the folded inventory across an entire patch or history traversal."""
    path = folded_path(path)
    return (".git" in path.parts or home is not None and native_profile_entry(path, folded_path(home))
            or path in folded or not folded.isdisjoint(path.parents))


def _private_stat(path, *, dir_fd=None, follow_symlinks=False):
    """An unreachable private name stays excluded even without a current identity."""
    try:
        lookup = os.stat if follow_symlinks else os.lstat
        return lookup(path, dir_fd=dir_fd)
    except OSError as exc:
        if exc.errno in (errno.ENOENT, errno.ENOTDIR, errno.ELOOP):
            return None
        # A denial inside the requested directory belongs to that request.
        if dir_fd is None and isinstance(exc, PermissionError):
            return None
        raise


def private_identities(locations, *, dir_fd=None):
    """Supplement private names with the identities of reachable files and directories."""
    return {(info.st_dev, info.st_ino) for path in locations
            if (info := _private_stat(path, dir_fd=dir_fd)) is not None}


def mcode_profile_names():
    for path in MCODE_PROFILES_HOME.iterdir():
        if path.name == ".minimax":
            yield "default"
        elif path.name.startswith(".minimax-") and path.name != ".minimax-default":
            yield path.name.removeprefix(".minimax-")


def private_mcode_paths():
    """A project can contain an inactive native profile or the target of a profile link."""
    from . import mcode
    yield HOST_PRIVATE_STATE_ROOT
    if MCODE_PROFILES_HOME.is_dir():
        for home in mcode.native_profile_paths():
            # An alias can become usable during the assignment. Keep both
            # spellings in the scope even if its target is currently offline.
            info = _private_stat(home, follow_symlinks=True)
            if info is None or stat.S_ISDIR(info.st_mode):
                yield from mcode_private_files(home)


MCODE_LOCK = ".agent-box-mcode.lock"
MCODE_SCOUT_RECOVERY = ".agent-box-scout-recovery"


def mcode_private_files(home):
    # The checkout itself can be the profile. Its .minimax subdirectory
    # still contains project settings, not the profile's runtime state.
    yield home
    for filename in (
        MCODE_LOCK, MCODE_SCOUT_RECOVERY, "auth", "config.yaml", "codex-auth.json",
        "account-identity.json", "preferences",
        "hooks.json", "permission.json", "mcp.json", "mcp-runtime-names.json", "model-access",
        "sessions", "v2", "sqlite.db", "sqlite.db-shm", "sqlite.db-wal", "sqlite.db-journal",
        "local-runtime", "tui", "tui-settings.json", "logs", "cache", "tmp", "internal",
        "memory", "memories", "scratchpads", "agents", "skills", "plugins", "plugin-hook-permissions",
        "skill-hub.json", "browser", "browser-extension", "browser-config.json", "browser-claims.json",
        "shadow-desktop", "channel-bindings.yaml", "channel-outbound-messages.yaml", "channel-routes.yaml",
        "channel-owner.yaml", "access-control.yaml", "feishu-channel.yaml", "telegram-channel.yaml",
        "wechat-channel.yaml", "qq-channel-bindings.yaml",
    ):
        yield home / filename


def workspace_launch_root(state_root: Path, workspace_id: str) -> Path:
    return _private_workspace_path(launch_state(state_root), "launch-env", workspace_id)


def workspace_notify_events_root(state_root: Path, workspace_id: str) -> Path:
    return _private_workspace_path(launch_state(state_root), CONTAINER_NOTIFY_EVENTS.name, workspace_id)


def mcode_state_root(state_root: Path, workspace_id: str) -> Path:
    # A different profile may already have mounted state_root or a parent.
    return _private_workspace_path(host_private_state(state_root), "mcode", workspace_id)


def agy_state_root(state_root: Path, workspace_id: str) -> Path:
    return _private_workspace_path(host_private_state(state_root), "agy", workspace_id)


def funes_profile(config=None) -> str:
    """A host session's environment can select different state from its launcher."""
    base = getattr(config, "_project_base", config)
    return getattr(base, "_funes_profile", None) or _profile_key(None)


def funes_root(config=None) -> Path:
    return _private_workspace_path(HOST_PRIVATE_STATE_ROOT / funes_profile(config), "funes", "")


def selected_funes_home(root: Path) -> Path | None:
    """Keep the host pathname outside the reader mounted in boxes."""
    from .atomicio import read_owned_path
    from .errors import AgentBoxError
    try:
        name = read_owned_path(root / "active").decode("utf-8")
        if "\0" not in name and Path(name).is_absolute():
            return Path(name)
    except FileNotFoundError:
        return None
    except (OSError, ValueError) as exc:
        raise AgentBoxError(f"Cannot read the selected Funes home in {root}. Check the active file.") from exc
    raise AgentBoxError(f"Invalid selected Funes home in {root}. Check the active file.")


def is_funes_mount(source: Path, resolved: Path, target: Path) -> bool:
    """Only the reader and the fallback index may leave private host state."""
    root = HOST_PRIVATE_STATE_ROOT
    suffix = "read" if target == CONTAINER_FUNES else "local/memory"
    return (source.is_relative_to(root)
            and bool(re.fullmatch(r"[0-9a-f]{64}/funes/" + suffix, str(source.relative_to(root))))
            and _unredirected_private_path(root, source, resolved))


def workspace_private_kind(destination: Path) -> str:
    return "agy" if destination == CONTAINER_AGY_ROOT else destination.name


def workspace_mount_boundary(destination: Path) -> Path:
    if destination in (CONTAINER_LAUNCH_ENV, CONTAINER_NOTIFY_EVENTS):
        return HOST_LOCK_ROOT
    return HOST_PRIVATE_STATE_ROOT


def is_workspace_private_root(source: Path, resolved: Path, destination: Path) -> bool:
    """Recognize exactly one workspace across profiles, excluding redirected directories."""
    root = workspace_mount_boundary(destination)
    if not source.is_relative_to(root):
        return False
    relative = source.relative_to(root)
    return (bool(re.fullmatch(r"[0-9a-f]{64}/" + re.escape(workspace_private_kind(destination)) + r"/[0-9a-f]{16}", str(relative)))
            and _unredirected_private_path(root, source, resolved))


def is_workspace_mcode_root(source: Path, resolved: Path) -> bool:
    """Recognize one workspace's private MiniMax root directory across profiles."""
    root = HOST_PRIVATE_STATE_ROOT
    if not source.is_relative_to(root):
        return False
    relative = source.relative_to(root)
    return (bool(re.fullmatch(r"[0-9a-f]{64}/mcode/[0-9a-f]{16}", str(relative)))
            and _unredirected_private_path(root, source, resolved))


def is_workspace_mcode_profile(source: Path, resolved: Path, profile: str) -> bool:
    """Recognize one workspace's private MiniMax profile dir, excluding redirected paths."""
    root = HOST_PRIVATE_STATE_ROOT
    if not source.is_relative_to(root):
        return False
    relative = source.relative_to(root)
    return (bool(re.fullmatch(r"[0-9a-f]{64}/mcode/[0-9a-f]{16}/" + re.escape(profile), str(relative)))
            and _unredirected_private_path(root, source, resolved))


def host_admission_lock() -> Path:
    """Keep admission serialized even while uninstall purges the state tree."""
    return HOST_LOCK_ROOT / "host-admission.lock"


def mount_admission_lock_path() -> Path:
    return HOST_LOCK_ROOT / "mount-admission.lock"


def shared_workspace_lock_path(workspace_id: str) -> Path:
    return HOST_LOCK_ROOT / f"workspace-{workspace_id}.lock"


PACKAGE_ROOT = Path(__file__).resolve().parent
HOST_LAUNCHER = PACKAGE_ROOT / "__main__.py"
CONTAINER_LAUNCHER = Path("/usr/local/bin/agent-box")
# Unix sockets need a short path; ignore caller-controlled TMPDIR.
SESSION_TEMP_ROOT = Path("/tmp")

BUILD_STATE = STATE_ROOT / "build"
TOOLS_REFRESH_FILE = BUILD_STATE / "tools-refresh"

# The one agent-box configuration file (see agent_box.config).
CONFIG_FILE = CONFIG_ROOT / "config.json"
DEFAULT_HOST_CONFIG_FILE = HOST_HOME / ".config/agent-box/config.json"
MIGRATION_STATE = STATE_ROOT / "migrations"
APPLIED_PACKAGE = CONFIG_ROOT / "applied-package.json"
PACKAGE_APPLY_LOCK = CONFIG_ROOT / "package-apply.lock"
# A retired generated copy. Apply and uninstall remove it without reading its contents.
NOTIFY_CREDENTIALS = _SHARED_STATE_ROOT / "runtime/notify.json"

DEFAULT_CLAUDE_HOME = HOST_HOME / ".claude"
DEFAULT_CLAUDE_SIDECAR = HOST_HOME / ".claude.json"
CLAUDE_HOME = env_path("CLAUDE_CONFIG_DIR", DEFAULT_CLAUDE_HOME)
DEFAULT_CODEX_HOME = HOST_HOME / ".codex"
CODEX_HOME = env_path("CODEX_HOME", DEFAULT_CODEX_HOME)
# Shared with host and other boxes that mount this same provider home.
CODEX_REMOTE_LOCK = CODEX_HOME / ".agent-box-remote-control.lock"
CODEX_PLUGIN_CACHE = CODEX_HOME / "plugins/cache"

# The shared agent tree. ``skills/`` under it is the canonical location both
# Claude and Codex read, and the place agent-box installs the skills it ships
# (see runtime.install_managed_skills).
DEFAULT_AGENTS_DIR = HOST_HOME / ".agents"
AGENTS_DIR = env_path("AGENT_BOX_AGENTS_DIR", DEFAULT_AGENTS_DIR)
AGENT_SKILLS_DIR = AGENTS_DIR / "skills"

# The skills agent-box ships and installs itself, inside the package.
MANAGED_SKILLS_SOURCE = Path(__file__).resolve().parent / "skills"

# Nonsecret policy is exposed by default so config consumers agree even when
# tracker/workflow are disabled; their credential directory remains opt-in.
POLICY_RUNTIME_DIR = STATE_ROOT / "runtime/policy"
CONTAINER_POLICY_RUNTIME_DIR = HOST_HOME / ".local/share/agent-box/runtime/policy"
TRACKER_RUNTIME_DIR = STATE_ROOT / "runtime/tracker"
CONTAINER_TRACKER_RUNTIME_DIR = HOST_HOME / ".local/share/agent-box/runtime/tracker"
CONTAINER_WORKFLOW_STATE = HOST_HOME / ".local/share/agent-box/workflow"
WORKFLOW_TEXTS = WORKFLOW_STATE / "texts"
MANAGED_WORKTREES = Path(".agent-box/worktrees")


def launcher_private_paths(environ, *, overrides_only=False):
    """An in-project launcher configuration or runtime can hold unrelated credentials."""
    shared, local, _ = state_roots(environ)
    config = env_path("AGENT_BOX_CONFIG_DIR", env_path("XDG_CONFIG_HOME", XDG_CONFIG_HOME, environ) / "agent-box", environ)
    # Include the paths fixed at import as well as current session overrides.
    # A config directory can itself be the checkout, so name the file too.
    if not overrides_only:
        yield from (CONFIG_ROOT, CONFIG_FILE, CONFIG_ROOT / "projects", STATE_ROOT / "runtime", NOTIFY_CREDENTIALS.parent,
                    NOTIFY_CREDENTIALS, XDG_DATA_HOME / "agent-box/runtime")
    if data := environ.get("XDG_DATA_HOME"):
        yield expand_user(data) / "agent-box/runtime"
    if not overrides_only or environ.get("AGENT_BOX_CONFIG_DIR") or environ.get("XDG_CONFIG_HOME"):
        yield from (config, config / "config.json", config / "projects")
    if not overrides_only or environ.get("AGENT_BOX_STATE_DIR") or environ.get("XDG_DATA_HOME"):
        yield from (shared / "runtime", local / "runtime")
    if snapshot := environ.get("AGENT_BOX_RUNTIME_CONFIG"):
        yield Path(snapshot)
    yield from integration_private_paths(environ, overrides_only=overrides_only)


def integration_private_paths(environ, *, overrides_only=False):
    """A dotfiles worktree can include logins unrelated to the assigned provider."""
    # Container copies use standard paths even when the host overrides XDG.
    configs = set() if overrides_only else {HOST_HOME / ".config", XDG_CONFIG_HOME}
    if value := environ.get("XDG_CONFIG_HOME"):
        configs.add(expand_user(value))
    for config in configs:
        yield config / "agent-box"
        yield config / "agent-box/config.json"
        yield config / "agent-box/projects"
        for directory in ("gh", "glab-cli"):
            yield config / directory
            yield config / directory / "config.yml"
            yield config / directory / "hosts.yml"
        for name in ("git/config", "git/credentials", "containers/auth.json", "helm/registry/config.json",
                     "helm/repositories.yaml", "yandex-cloud", "yandex-cloud/config.yaml"):
            yield config / name
    for name in ("GH_CONFIG_DIR", "GLAB_CONFIG_DIR"):
        if value := environ.get(name):
            directory = expand_user(value)
            yield from (directory, directory / "config.yml", directory / "hosts.yml")
    for name in ("GIT_CONFIG_GLOBAL", "REGISTRY_AUTH_FILE", "HELM_REGISTRY_CONFIG",
                 "HELM_REPOSITORY_CONFIG", "AWS_CONFIG_FILE", "AWS_SHARED_CREDENTIALS_FILE"):
        if value := environ.get(name):
            yield expand_user(value)
    for value in environ.get("KUBECONFIG", "").split(os.pathsep):
        if value:
            yield expand_user(value)
    if not overrides_only:
        for filename in (".gitconfig", ".git-credentials", ".netrc", ".ssh", ".kube", ".kube/config",
                         ".kube/k3s.yaml", ".aws", ".aws/config", ".aws/credentials", ".docker/config.json"):
            yield HOST_HOME / filename
        yield from (*CONTAINERS_AUTH_FILES, HELM_REGISTRY_CONFIG, HELM_REPOSITORY_CONFIG)


def freehand_sessions():
    return FREEHAND_HOME / "sessions"


def freehand_private_files(home):
    yield home
    for name in ("auth.json", "auth.lock", "host_id", "config.json", "sessions", "snapshots", "models.json", "logs"):
        yield home / name


def funes_private_files(home):
    """A checkout can itself be a Funes home, so name its private entries separately."""
    yield home
    for name in ("bound", "memory", "pushed", "store", "state.json", "index-coverage.json"):
        yield home / name
    # FUNES_HOME moves the state, but the plugin registry and install ID stay in ~/.funes.
    if home == DEFAULT_FUNES_HOME:
        yield home / "agents"
        yield home / "install-id"


def funes_private_paths(environ, homes=()):
    current = env_path("FUNES_HOME", DEFAULT_FUNES_HOME, environ)
    for home in {DEFAULT_FUNES_HOME, FUNES_HOME, current, *homes}:
        if home.is_absolute():
            yield from funes_private_files(home)


def cli_private_paths(environ, minimax=None, *, overrides_only=False):
    """Protect dedicated homes and name sensitive entries when the checkout itself is a home."""
    if not overrides_only:
        yield from (DEFAULT_CLAUDE_SIDECAR, CONTAINER_AGY_ROOT, CONTAINER_FUNES)
        yield from funes_private_paths(environ, (CONTAINER_FUNES_HOME,))
        yield from freehand_private_files(FREEHAND_HOME)
    # An inactive native profile still needs review and delegation exclusions.
    if value := environ.get("FREEHAND_HOME"):
        yield from freehand_private_files(expand_user(value))
    for name in ("CODEX_AUTH_PATH", "CLAUDE_CREDENTIALS_PATH"):
        if value := environ.get(name):
            yield expand_user(value)
    # The import-time homes already incorporate shell overrides. The
    # default accounts can still be tracked by a dotfiles repository.
    codex = set() if overrides_only else {DEFAULT_CODEX_HOME, CODEX_HOME}
    claude = set() if overrides_only else {DEFAULT_CLAUDE_HOME, CLAUDE_HOME}
    if value := environ.get("CODEX_HOME"):
        codex.add(expand_user(value))
    if value := environ.get("CLAUDE_CONFIG_DIR"):
        claude.add(expand_user(value))
    for home in codex:
        yield home
        yield home / "auth.json"
        yield home / "config.toml"
    for home in claude:
        yield home
        for filename in (".credentials.json", "settings.json", "settings.local.json", ".claude.json", ".mcp.json"):
            yield home / filename
    homes = {expand_user(value) for key in ("MINIMAX_DATA_DIR", "MAVIS_DATA_DIR")
             if (value := environ.get(key, "").strip())}
    if minimax is not None:
        homes.add(minimax)
    for home in homes:
        yield from mcode_private_files(home)


def private_path_overrides(config, original, *, inherited=True):
    """A later launch can override an account without declassifying its files."""
    from .aws_cloud import private_cache_paths
    base = getattr(config, "_project_base", config)
    paths = set(map(Path, getattr(base, "_private_paths", ()))) if inherited else set()
    # A directory exclusion alone misses the target of a selected file link.
    for layer in (base, config):
        paths.update(KUBECONFIG_DIR / name for name in layer.credentials.kubernetes.files)
        paths.update(YC_CONFIG_DIR / "credentials" / name for name in layer.credentials.cloud.yc)
    paths.update(private_cache_paths(list(dict.fromkeys([*base.credentials.cloud.aws, *config.credentials.cloud.aws]))))
    for assignments in ({}, base.box.env.set, base.box.env.overlay().set, config.box.env.set):
        env = {**original, **assignments}
        paths.update(launcher_private_paths(env, overrides_only=True))
        paths.update(cli_private_paths(env, overrides_only=True))
    return paths


def worktree_names(locations, project, checkouts):
    """The nearest registered checkout gives a private name's Git path, even after deletion."""
    folded = folded_path(project)
    for location in locations:
        yield location
        if checkouts:
            base = next((p for p in folded_path(location).parents if p in checkouts), None)
            if base is not None and base != folded:
                yield project.joinpath(*location.parts[len(base.parts):])


def _private_worktree_names(locations, binds, workspace):
    """A shell can enter any mounted checkout after launch, including one below a bind."""
    from .git_workflow import _linked_worktree_gitdirs
    from .workspace import linked_checkout_common

    # A missing checkout has no .git pointer. Look for its registration
    # at bind roots too, without following unrelated mounts' pointer files.
    commons = set()
    for source, _ in binds.values():
        if source:
            commons.add(source / ".git")
            # A linked checkout can mount the common directory of a bare repository.
            if (source / "HEAD").is_file() and (source / "objects").is_dir():
                commons.add(source)
    candidates = {parent for path in locations for parent in path.parents}
    if workspace is not None:
        # A wider bind can subsume the checkout, even when the launch starts inside it.
        candidates.update(root for root in (workspace.cwd, *workspace.cwd.parents)
                          if root.is_relative_to(workspace.host_root))
    for root in candidates:
        commons.add(linked_checkout_common(root) or root / ".git")
    for common in commons:
        if not (common / "worktrees").is_dir():
            continue
        checkouts = {path for path, _ in _linked_worktree_gitdirs(common)}
        if common.name == ".git":
            checkouts.add(common.parent)
        roots = set(map(folded_path, checkouts))
        for project in checkouts:
            yield from worktree_names(locations, project, roots)


def mounted_private_paths(locations, binds, *, workspace=None):
    """Translate in the source namespace. A closer mount can hide a retained store."""
    if not locations:
        return
    locations = {Path(name) for path in locations for name in (os.path.abspath(path), os.path.realpath(path))}
    # Every role already knows the default Funes home and its Git-relative names.
    if locations.difference(funes_private_files(DEFAULT_FUNES_HOME)):
        locations |= set(_private_worktree_names(locations, binds, workspace))
    folded = {path: folded_path(path) for path in locations}
    for target, (source, _) in binds.items():
        # These destinations are already private in every box.
        if not source or target in (CONTAINER_FUNES, CONTAINER_FUNES_HOME / "memory"):
            continue
        for root in {source, Path(os.path.realpath(source))}:
            base = folded_path(root)
            for path, name in folded.items():
                if base.is_relative_to(name):
                    yield str(target)
                elif name.is_relative_to(base):
                    mapped = target.joinpath(*path.parts[len(base.parts):])
                    if next(p for p in (mapped, *mapped.parents) if p in binds) == target:
                        yield str(mapped)


def session_private_paths(config, *, inherited=True):
    # Keep the spelling and the target even if a profile link disappears.
    # Arbitrary environment settings must never enter the snapshot.
    paths = private_path_overrides(config, os.environ, inherited=inherited)
    return {name for path in paths for name in (os.path.abspath(path), os.path.realpath(path))}


# Registry and Helm logins, read where podman and Helm read them: their own
# variables first, so a user who moved a file is followed and a nested launch
# reads the copies its box was given. Podman's files are in its lookup order.
# Only entries the user chose are copied out of them.
_REGISTRY_AUTH_FILE = os.environ.get("REGISTRY_AUTH_FILE", "").strip()
CONTAINERS_AUTH_FILES = ((expand_user(_REGISTRY_AUTH_FILE),) if _REGISTRY_AUTH_FILE else
                         (HOST_RUNTIME_DIR / "containers/auth.json", XDG_CONFIG_HOME / "containers/auth.json"))
HELM_REGISTRY_CONFIG = env_path("HELM_REGISTRY_CONFIG", XDG_CONFIG_HOME / "helm/registry/config.json")
HELM_REPOSITORY_CONFIG = env_path("HELM_REPOSITORY_CONFIG", XDG_CONFIG_HOME / "helm/repositories.yaml")
REGISTRY_RUNTIME_DIR = STATE_ROOT / "runtime/registries"
CONTAINER_CONTAINERS_CONFIG_DIR = HOST_HOME / ".config/containers"
CONTAINER_HELM_CONFIG_DIR = HOST_HOME / ".config/helm"

# Kubeconfigs offered for forwarding, and where the box gets the chosen ones:
# the same ~/.kube, so a nested launch finds the copies its box was given.
KUBECONFIG_DIR = HOST_HOME / ".kube"
KUBECONFIG_RUNTIME_DIR = STATE_ROOT / "runtime/kubeconfigs"
CONTAINER_K3S_KUBECONFIG = KUBECONFIG_DIR / "k3s.yaml"

# Cloud CLI profiles offered for forwarding: yc reads ~/.config/yandex-cloud
# whatever XDG_CONFIG_HOME says, and the box gets the chosen ones there too.
YC_CONFIG_DIR = HOST_HOME / ".config/yandex-cloud"
# Deliberately ignore AWS_* path overrides: selection is from this known host directory.
AWS_CONFIG_DIR = HOST_HOME / ".aws"
# Where yc's own installer puts it, and so the command kubeconfigs it writes
# name; the image's yc group links it there as well as onto PATH.
YC_INSTALLER_BIN = HOST_HOME / "yandex-cloud/bin/yc"
CLOUD_RUNTIME_DIR = STATE_ROOT / "runtime/cloud"
