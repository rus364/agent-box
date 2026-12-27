"""Podman image/workspace lifecycle: the single authoritative place that
builds image, persistent workspace-container, and ``podman exec`` commands.

Every local command -- ``agent-box claude``/``codex``/``shell``/``doctor`` --
goes through :func:`container_lifetime_args`, so there is exactly one
definition of what a container can see. What that is depends on
``agent-box config``: host credentials are exposed only where the user turned
the corresponding switch on (see :mod:`agent_box.config`).
"""
from __future__ import annotations

import copy
import fcntl
import hashlib
import ipaddress
import json
import os
import re
import shlex
import shutil
import socket
import stat
import subprocess
import sys
import tempfile
import time
import uuid
from collections import deque
from collections.abc import Mapping
from contextlib import ExitStack, contextmanager, nullcontext, suppress
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from functools import cache
from pathlib import Path

import tomllib
import urllib.parse

from . import personal_browser, clipboard, herdr, workflow_state
from . import claude_settings
from . import notify as notify_module
from . import notify_service
from . import agy, agy_bridge, agy_settings, browser, freehand, host_k3s, k3s, mcode, mcode_bridge, paths
from . import funes, host_podman, nested_podman, runtime_bundle
from . import aws_cloud, cloud, kubeconfigs, registries, links, glab_config
from .atomicio import atomic_write_bytes, atomic_write_json, atomic_write_text, read_json, read_owned_path, read_shared_file, write_shared_text
from .config import EXTERNAL_ENDPOINTS, AGENT_PROXY_ACTIVE, AGENT_PROXY_FILE, AGENT_PROXY_VARIABLES, LAUNCH_AGENTS, vendor_names
from .config import AgentProxyConfig, BoxConfig, K3sConfig, environment_overrides
from .config import ENV_PREFIX, IMPLEMENTED_TRACKERS, TOOL_SKILLS, WORKFLOW_SKILLS, Config, apply_box_policy, load_config, effective_config, session_account
from . import image_build, migrations, networking
from .errors import (AgentBoxError, AgyRefreshError, CodexRefreshError, FILE_RACE_DELAYS, FreehandRefreshError, HerdrApplyError,
                     HerdrStateUnavailable, LaunchRaced, ProfileRefreshError, SharedFileConflict, retried)
from .external_config import has_toml_spelling, toml_string
from .external_launch import value_options as external_value_options
from .identity import HostIdentity, detect_host_identity
from .launch_options import CREDENTIAL_SELECTIONS, CREDENTIAL_SNAPSHOTS, LaunchOptions, ineffective
from .mounts import (
    MountError, MountSpec, RecoveryOverlap, check_funes_sources, check_mount_boundaries, inspected_bind_mounts, plan_mounts,
    verify_mounted_object,
)
from .usage_config import checked_layout
from .paths import (
    AGENT_SKILLS_DIR,
    AGENTS_DIR,
    DEFAULT_AGENTS_DIR,
    BUILD_STATE,
    CLAUDE_HOME,
    DEFAULT_CLAUDE_HOME,
    DEFAULT_CLAUDE_SIDECAR,
    CODEX_HOME,
    CODEX_PLUGIN_CACHE,
    CONFIG_ROOT,
    CONTAINER_LAUNCHER_ROOT,
    CONTAINER_LAUNCHER,
    CONTAINER_LAUNCH_ENV,
    PACKAGE_ROOT,
    HOST_LAUNCHER,
    CONTAINER_TRACKER_RUNTIME_DIR,
    CONTAINER_POLICY_RUNTIME_DIR,
    CONTAINER_WORKFLOW_STATE,
    HOST_HOME,
    coordinator_path,
    session_private_paths,
    glab_config_dir,
    host_browser_output_root,
    private_host_launch_root,
    mcode_state_root,
    agy_state_root,
    workspace_launch_root,
    HOST_RUNTIME_DIR,
    HOST_SESSIONS_ROOT,
    HOST_SESSION_RUNNER,
    MANAGED_SKILLS_SOURCE,
    NOTIFY_CREDENTIALS,
    STATE_ROOT,
    state_roots,
    TOOLS_REFRESH_FILE,
    TRACKER_RUNTIME_DIR,
    POLICY_RUNTIME_DIR,
    WORKFLOW_STATE,
    XDG_CACHE_HOME,
)
from .sessions import (DESKTOP_RECOVERY_AGENTS, SESSION_ENV, desktop_session, discard_status, exit_status, host_tmux_env, recorder_active, request_pane_stop,
                       shell_status, tmux_argv, tmux_session_exists, tmux_sessions)
from .workspace import Workspace, linked_common_directory, resolve_workspace

IMAGE = os.environ.get("AGENT_BOX_IMAGE", "localhost/agent-box:latest")
CHATGPT_DESKTOP_RESOURCES = "/usr/lib/chatgpt/resources/"
WORKSPACE_CONTAINER_SCHEMA = "4"
WORKSPACE_RUNTIME_LABEL = "io.agent-box.runtime"
WORKSPACE_CONTAINER_POLICY_LABEL = "io.agent-box.policy"
WORKSPACE_CONTAINER_ACCESS_LABEL = "io.agent-box.access-hash"
WORKSPACE_CONTAINER_LABEL = "io.agent-box.managed"
WORKSPACE_CONTAINER_WORKSPACE_LABEL = "io.agent-box.workspace"
WORKSPACE_CONTAINER_BASE_CONFIG_LABEL = "io.agent-box.base-config-hash"
WORKSPACE_CONTAINER_RECOVERY_CONFIG_LABEL = "io.agent-box.recovery-config-hash"
WORKSPACE_CONTAINER_EXTRA_MOUNTS_LABEL = "io.agent-box.extra-mounts-hash"
WORKSPACE_CONTAINER_SCHEMA_LABEL = "io.agent-box.schema"
WORKSPACE_CONTAINER_K3S_LABEL = "io.agent-box.k3s-enabled"
#: The workspace id that owns a nested Podman volume, as ``io.agent-box.k3s`` for a cluster.
NESTED_PODMAN_LABEL = "io.agent-box.podman"
WORKSPACE_PATH_LABEL = host_podman.WORKSPACE_PATH_LABEL
#: The project directory of a workspace, beside the rest of its state.
WORKSPACE_PATH_FILE = "path"
KEEPER_PATH = CONTAINER_LAUNCHER_ROOT / "agent_box/keeper.sh"
#: Only these run as a person's live session; ``doctor`` is a diagnostic
#: script whose output belongs on the caller's stdout.
TMUX_AGENTS = frozenset((*LAUNCH_AGENTS, "shell"))
BOX_COMMANDS = TMUX_AGENTS | {"doctor"}
BUNDLED_AGENTS = {"mcode": mcode, "agy": agy, "freehand": freehand}
BROWSER_AGENTS = frozenset({"claude", "codex", *BUNDLED_AGENTS})
NOTIFICATION_AGENTS = frozenset({"claude", "codex", "mcode", "agy", "freehand"})
CONTAINER_RUNTIME_PATH = (
    f"{HOST_HOME}/.local/share/mise/shims:{HOST_HOME}/.cargo/bin:/usr/local/bin:{HOST_HOME}/.local/bin:"
    "/usr/local/sbin:/usr/sbin:/usr/bin:/sbin:/bin"
)


def warn(message: str) -> None:
    print(f"agent-box: warning: {message}", file=sys.stderr)


def _uses_chatgpt_desktop_resources(server: object) -> bool:
    if not isinstance(server, dict):
        return False
    values = [server.get("command")]
    args = server.get("args")
    if isinstance(args, list):
        values.extend(args)
    env = server.get("env")
    if isinstance(env, dict):
        values.extend(env.values())
    return any(
        isinstance(value, str) and CHATGPT_DESKTOP_RESOURCES in value
        for value in values
    )


#: One ``-c`` config path segment Codex accepts without quoting.
CODEX_BARE_KEY = re.compile(r"[A-Za-z0-9_-]+")


def codex_disable(path: list[str]) -> str:
    """One ``-c`` override setting the last ``path`` segment to false.

    Codex splits a ``-c`` key on dots itself and never unquotes a segment, so
    a path carrying a character TOML forbids in a bare key cannot be spelled
    the obvious way: ``mcp_servers."node_repl".enabled=false`` sends Codex
    looking for a server named ``"node_repl"`` and aborts the launch with
    "invalid transport", while ``plugins."id@market"…`` is ignored outright.
    Such a path is written as an inline table instead, which Codex merges into
    the table it already has and which agent-box's own launch validation can
    parse as TOML -- a value it must parse, because the plugin ids it filters
    always carry an ``@``.
    """
    if all(CODEX_BARE_KEY.fullmatch(part) for part in path):
        return ".".join(path) + "=false"
    table = "false"
    for part in reversed(path[1:]):
        key = part if CODEX_BARE_KEY.fullmatch(part) else toml_string(part)
        table = f"{{{key}={table}}}"
    root = path[0] if CODEX_BARE_KEY.fullmatch(path[0]) else toml_string(path[0])
    return f"{root}={table}"


def _plugin_mcp_overrides(config: dict) -> list[str]:
    plugins = config.get("plugins")
    if not isinstance(plugins, dict):
        return []

    overrides = []
    for plugin_id, settings in plugins.items():
        if not isinstance(plugin_id, str) or not isinstance(settings, dict):
            continue
        if settings.get("enabled") is not True:
            continue
        name, separator, marketplace = plugin_id.rpartition("@")
        if not separator or not name or not marketplace:
            continue
        plugin_cache = CODEX_PLUGIN_CACHE / marketplace / name
        for manifest_path in sorted(plugin_cache.glob("*/.codex-plugin/plugin.json")):
            plugin_root = manifest_path.parent.parent
            try:
                manifest = json.loads(manifest_path.read_text())
                mcp_config_name = manifest.get("mcpServers")
                if not isinstance(mcp_config_name, str):
                    continue
                mcp_config_path = (plugin_root / mcp_config_name).resolve()
                if not mcp_config_path.is_relative_to(plugin_root.resolve()):
                    continue
                mcp_config = json.loads(mcp_config_path.read_text())
            except (OSError, UnicodeDecodeError, json.JSONDecodeError):
                warn(f"could not read Codex plugin MCP configuration for '{plugin_id}'")
                continue
            plugin_servers = mcp_config.get("mcpServers")
            if not isinstance(plugin_servers, dict):
                continue
            for server_name, server in plugin_servers.items():
                if not isinstance(server_name, str) or not _uses_chatgpt_desktop_resources(server):
                    continue
                if not has_toml_spelling(plugin_id) or not has_toml_spelling(server_name):
                    warn(f"could not disable desktop MCP of plugin '{plugin_id}': "
                         f"'{server_name}' has no TOML spelling")
                    continue
                overrides.append(codex_disable(
                    ["plugins", plugin_id, "mcp_servers", server_name, "enabled"]
                ))
    return overrides


def codex_runtime_overrides() -> list[str]:
    """Disable MCPs that only the host ChatGPT desktop application provides.

    ``CODEX_HOME`` remains the normal bind-mounted home, so both the user's
    explicit MCPs and MCPs contributed by enabled plugins must be inspected.
    These ephemeral command-line settings stop Codex in the container from
    trying to execute desktop resources without changing either source.
    """
    config_path = CODEX_HOME / "config.toml"
    if not config_path.is_file():
        return []
    try:
        data = tomllib.loads(config_path.read_text())
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError):
        warn(f"could not parse Codex config at {config_path}; not filtering MCP servers")
        return []
    configured_servers = data.get("mcp_servers")
    servers = configured_servers if isinstance(configured_servers, dict) else {}

    overrides = []
    for name in sorted(servers):
        server = servers[name]
        if not isinstance(name, str):
            continue
        if not _uses_chatgpt_desktop_resources(server):
            continue
        overrides.append(codex_disable(["mcp_servers", name, "enabled"]))
    overrides.extend(_plugin_mcp_overrides(data))
    return sorted(set(overrides))


def bound_workflow_checkout(config, root):
    """Both the repository binding and an explicit session binding can enable handoffs."""
    from .repo_binding import Binding
    return (config.workflow.enabled and root is not None and (root / ".git").exists()
            and Binding.session(root, launch=getattr(config, "_launch", {}), config=config) is not None)


def codex_workflow_storage(config, rest, cwd, source, *, destination=None, default_state=None, environ=None, checkout=..., common_dir=None, writable=True):
    """Grant checkout handoffs and family storage, including future managed worktrees."""
    if not host_interactive_invocation("codex", herdr.codex_storage_args(rest), fresh=True):
        return []
    from .provider_runner import prune_delegate_responses
    from .repo_binding import NoWorktree, repository_root
    try:
        # Pin the configured mount once. Only links below this root can redirect a grant.
        state = (source or WORKFLOW_STATE).resolve()
        default = default_state or workflow_state.STATE_ROOT / "workflow"
        default = default.parent.resolve() / default.name
        try:
            root = repository_root(cwd, environ=environ, require_inside=True) if checkout is ... else checkout
        except NoWorktree:
            root = None
        if root is not None and (state.is_relative_to(root) or destination is not None and destination.is_relative_to(root)):
            if bound_workflow_checkout(config, root):
                raise AgentBoxError("choose workflow storage outside the checkout")
            return []
        prune_delegate_responses(state, default_state=default)
        if not bound_workflow_checkout(config, root):
            return []
        if source is None or not writable:
            raise AgentBoxError("workspace mounts must expose the checkout, Git metadata and writable workflow storage")
        roots = workflow_state.prepare_checkout(state, root, default_state=default, common_dir=common_dir,
                                               environ=environ)
        from .text_delivery import prune_checkout_texts
        prune_checkout_texts(state)
    except (AgentBoxError, OSError, RuntimeError) as exc:
        warn(f"workflow handoff storage unavailable: {exc}; keeping existing Codex permissions")
        return []
    return [(destination or state) / relative for relative in roots]


def codex_workflow_overrides(rest: list[str], config: Config) -> list[str]:
    """Apply coordinator capacity and waits without changing the user's Codex config."""
    if not config.workflow.enabled or not host_interactive_invocation("codex", rest):
        return []
    limit = config.workflow.scout.limit
    # V2 counts the coordinator; its explicit feature setting takes precedence
    # over agents.*. Set both from the same policy for either native tool surface.
    overrides = [f"agents.max_concurrent_threads_per_session={limit}",
                 f"features.multi_agent_v2.max_concurrent_threads_per_session={limit + 1}"]
    policy = config.agents.codex.native_agent_wait
    if policy.enabled and not policy.validate():
        overrides.append(f"features.multi_agent_v2.default_wait_timeout_ms={policy.interval_seconds * 1000}")
    return overrides


def codex_command(
    rest: list[str], config: Config,
    browser_session_dir: Path | None = None, *, api_provider="",
) -> list[str]:
    """Build the Codex command, including all container-only config overrides.

    ``browser_session_dir`` adds the container-native Playwright MCP server
    for this invocation only (see :func:`browser_codex_overrides`). It is
    additive: the ChatGPT desktop MCP filtering below is unaffected, and both
    kinds of override reach Codex through the same ephemeral ``-c`` mechanism
    without ever writing to the user's ``~/.codex/config.toml``.
    """
    command = ["codex"]
    for override in browser_codex_overrides(browser_session_dir):
        command += ["-c", override]
    for override in codex_runtime_overrides():
        command += ["-c", override]
    for override in codex_workflow_overrides(rest, config):
        command += ["-c", override]
    return [*command, *permission_args("codex", rest, config, api_provider=api_provider)]


def ensure_state_dirs() -> None:
    for path in (
        BUILD_STATE, STATE_ROOT / "uv", STATE_ROOT / "mise", STATE_ROOT / "mise/state",
        STATE_ROOT / "mise-config", STATE_ROOT / "cargo", STATE_ROOT / "rustup",
        STATE_ROOT / "runtime/workspaces", CODEX_HOME, CLAUDE_HOME,
    ):
        path.mkdir(parents=True, exist_ok=True)


def ensure_refresh_token() -> None:
    if not TOOLS_REFRESH_FILE.is_file() or TOOLS_REFRESH_FILE.stat().st_size == 0:
        atomic_write_text(TOOLS_REFRESH_FILE, "initial\n")


#: Label the image carries, naming the optional tool groups it was built with.
IMAGE_TOOLS_LABEL = "io.agent-box.tools"


def tool_build_args(config: Config) -> list[str]:
    """``--build-arg`` flags selecting the image's optional tool groups.

    Every group is passed explicitly, including the ones that are off, so the
    build never depends on the Containerfile's own defaults agreeing with the
    configuration -- and so turning a group off is as much a decision the
    build layer sees as turning one on.
    """
    args: list[str] = []
    for name, enabled in sorted(config.box.tools.groups.items()):
        args += ["--build-arg", f"TOOLS_{name.upper()}={'1' if enabled else '0'}"]
    args += ["--build-arg", f"AGENT_BOX_TOOLS={','.join(config.box.tools.enabled_groups())}"]
    return args


def runtime_config_base() -> Config:
    """Nested launches use the session snapshot; the host config is not mounted."""
    if os.environ.get("AGENT_BOX_RUNTIME_CONFIG"):
        return effective_config(include_project=False)
    return load_config()


def personal_record(config: Config) -> dict:
    """What the project's personal settings did to this launch or session."""
    base = getattr(config, "_project_base", config)
    return getattr(base, "_personal", None) or getattr(base, "_personal_snapshot", None) or {}


def project_proxy(config: Config, root: Path | None = None) -> dict:
    """The proxy choice of the project a command serves, or of the checkout ``root`` it was routed to.

    Quota, model, login and built-in provider requests load no project, but
    they must not use a proxy that its owner turned off either.
    """
    from . import personal_config
    base = getattr(config, "_project_base", config)
    record = personal_record(config)
    if record and root is None:
        return record["proxy"]
    if root is None and base is not config or inside_box() or not (record or personal_config.used()):
        return {}
    settings, names = personal_config.current(base, root)
    if record and set(names) & set(record["projects"]):
        return record["proxy"]
    return settings.get("agents", {}).get("proxy", {})


def saved_host_settings(config: Config, root: Path | None = None) -> Config:
    """What a host session's snapshot omits, read live except for the proxy choice its project made."""
    from .project_config import merge
    return Config.from_dict(merge(load_config().to_dict(), {"agents": {"proxy": project_proxy(config, root)}}))


def agent_proxy_environment(config: Config, inherited: Mapping[str, str], root: Path | None = None) -> dict[str, str]:
    # A host session's snapshot omits proxy settings. Its next launch can
    # read the live global choice; a workspace only has the launch handoff.
    if os.environ.get("AGENT_BOX_RUNTIME_CONFIG") and not inside_box():
        return saved_host_settings(config, root).agents.proxy.environment()
    settings = config.agents.proxy
    # The handoff already carries the project's choice, while the snapshot has no address to apply it to.
    if not inside_box() and not hasattr(config, "_project_base") and (chosen := project_proxy(config, root)):
        settings = AgentProxyConfig.from_dict({**settings.to_dict(), **chosen})
    return settings.environment(inherited)


def image_build_arguments(config: Config, identity: HostIdentity) -> list[str]:
    return [
        "--build-arg", f"USER_NAME={identity.name}",
        "--build-arg", f"USER_UID={identity.uid}",
        "--build-arg", f"USER_GID={identity.gid}",
        "--build-arg", f"USER_HOME={identity.home}",
        "--build-arg", f"USER_CACHE_HOME={XDG_CACHE_HOME}",
        "--build-arg", f"TOOLS_REFRESH={TOOLS_REFRESH_FILE.read_text().strip()}",
        *tool_build_args(config), *nested_podman_build_args(config, identity),
    ]


def build_image(script_dir: Path, refresh: bool, no_cache: bool,
                identity: HostIdentity | None = None,
                config: Config | None = None) -> int:
    ensure_state_dirs()
    identity = identity or detect_host_identity()
    config = effective_config(runtime_config_base()) if config is None else config
    with image_build.lock(BUILD_STATE):
        ensure_refresh_token()
        if refresh:
            now = datetime.now(timezone.utc)
            token = now.strftime("%Y%m%dT%H%M%S.") + f"{time.time_ns() % 1_000_000_000:09d}Z\n"
            atomic_write_text(TOOLS_REFRESH_FILE, token)
        arguments = image_build_arguments(config, identity)
        with image_build.context(script_dir, BUILD_STATE, arguments) as (directory, fingerprint, iidfile):
            rc, _ = image_build.build(IMAGE, directory, fingerprint, iidfile, arguments, no_cache)
    if rc == 0 and config.box.k3s.enabled and not inside_box():
        k3s.pull(config.box.k3s)
    return rc


def ensure_workspace_image(script_dir: Path, config: Config, *, allow_pull=True) -> str:
    """Recheck under the build lock; return an ID immune to later tag changes."""
    with image_build.lock(BUILD_STATE):
        ensure_refresh_token()
        arguments = image_build_arguments(config, detect_host_identity())
        with image_build.context(script_dir, BUILD_STATE, arguments) as (directory, fingerprint, iidfile):
            current = image_build.current(IMAGE)
            if current is not None and current[1] == fingerprint:
                return current[0]
            reason = "missing" if current is None else "older build inputs or no input label"
            print(f"agent-box: workspace image {reason}; building with layer cache...", file=sys.stderr)
            # Only the launched command owns stdout, including on a cold start.
            rc, identity = image_build.build(IMAGE, directory, fingerprint, iidfile, arguments, False, sys.stderr,
                                             allow_pull=allow_pull)
            if rc:
                raise AgentBoxError("required workspace image build failed; previous image retained; "
                                    "fix the build error and retry the launch or run agent-box build")
            return identity


def nested_podman_ranges(identity: HostIdentity) -> dict[str, list[tuple[int, int]]]:
    """The subordinate UID and GID ranges this Podman can delegate to a box."""
    try:
        mappings = nested_podman.host_info()["idMappings"]
        return {kind: nested_podman.subid_ranges(mappings[kind + "map"], getattr(identity, kind))
                for kind in ("uid", "gid")}
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise AgentBoxError(f"Cannot configure nested Podman IDs: {exc}") from exc


def nested_podman_build_args(config: Config, identity: HostIdentity) -> list[str]:
    if not config.box.tools.groups["podman"]:
        return []
    return [arg for kind, ranges in nested_podman_ranges(identity).items()
            for arg in ("--build-arg", f"PODMAN_{kind.upper()}_RANGES={json.dumps(ranges, separators=(',', ':'))}")]


def nested_podman_volume(workspace_id: str) -> str:
    return f"agent-box-podman-{workspace_id}"


def _nested_podman_volume_owner(workspace_id: str) -> str | None:
    """The volume's owner label: ``None`` when it is absent, ``""`` when nobody's."""
    volume = nested_podman_volume(workspace_id)
    try:
        exists = subprocess.run(["podman", "volume", "exists", volume], text=True, capture_output=True)
        # Only 1 means absent: a failing Podman must not pass for deleted data.
        if exists.returncode == 1:
            return None
        if exists.returncode:
            raise AgentBoxError(f"cannot inspect the Podman volume {volume}: "
                                f"{exists.stderr.strip() or f'exit {exists.returncode}'}")
        result = subprocess.run(["podman", "volume", "inspect", "--format",
                                 f'{{{{index .Labels "{NESTED_PODMAN_LABEL}"}}}}', volume],
                                text=True, capture_output=True)
    except OSError as exc:
        raise AgentBoxError(f"cannot inspect the Podman volume {volume}: {exc}") from exc
    if result.returncode:
        raise AgentBoxError(f"cannot inspect the Podman volume {volume}: {result.stderr.strip()}")
    owner = result.stdout.strip()
    return "" if owner == "<no value>" else owner


def _require_own_nested_podman_volume(workspace_id: str, owner: str) -> None:
    if owner != workspace_id:
        volume = nested_podman_volume(workspace_id)
        raise AgentBoxError(f"the Podman volume {volume} exists but agent-box did not create it for this "
                            f"workspace; agent-box neither uses nor deletes it -- inspect it, then "
                            f"'podman volume rm {volume}'")


def ensure_nested_podman_volume(workspace_id: str, workspace_path: str) -> None:
    """Create the workspace's nested Podman volume with the labels that name its owner and project.

    Explicit rather than left to ``--mount``, which creates an unlabelled
    volume: the labels let ``uninstall`` and ``workspaces`` find every such
    volume and say which project it belongs to, since the workspace id is a
    hash that cannot be turned back into a path.
    """
    owner = _nested_podman_volume_owner(workspace_id)
    if owner is None:
        command = ["podman", "volume", "create", f"--label={NESTED_PODMAN_LABEL}={workspace_id}",
                   f"--label={WORKSPACE_PATH_LABEL}={workspace_path}",
                   f"--label={host_podman.volume_state_label(STATE_ROOT)}", nested_podman_volume(workspace_id)]
        try:
            created = subprocess.run(command, text=True, capture_output=True)
        except OSError as exc:
            raise AgentBoxError(f"cannot create the Podman volume: {exc}") from exc
        if not created.returncode:
            return
        # Another launch may have created it first; anything else is an error.
        owner = _nested_podman_volume_owner(workspace_id)
        if owner is None:
            raise AgentBoxError(f"cannot create the Podman volume: {created.stderr.strip()}")
    _require_own_nested_podman_volume(workspace_id, owner)


def remove_nested_podman_volume(workspace_id: str) -> bool:
    """Delete the workspace's nested Podman data; whether there was any."""
    owner = _nested_podman_volume_owner(workspace_id)
    if owner is None:
        return False
    _require_own_nested_podman_volume(workspace_id, owner)
    volume = nested_podman_volume(workspace_id)
    result = subprocess.run(["podman", "volume", "rm", volume], text=True, capture_output=True)
    if result.returncode:
        raise AgentBoxError(f"cannot delete the Podman volume {volume}: {result.stderr.strip()}")
    return True


def nested_podman_workspaces() -> list[str]:
    """Workspace ids with a nested Podman volume agent-box created, for uninstall."""
    return sorted(match.group(1) for line in host_podman.volume_names(NESTED_PODMAN_LABEL)
                  if (match := re.fullmatch(r"agent-box-podman-([0-9a-f]{16})", line.strip())))


def nested_podman_args(config: Config, workspace: Workspace) -> list[str]:
    if not config.box.tools.groups["podman"]:
        return []
    try:
        if not os.access("/dev/net/tun", os.R_OK | os.W_OK):
            raise ValueError("/dev/net/tun must be readable and writable for userspace networking")
        host = nested_podman.host_info()
        profile = nested_podman.seccomp_profile(read_json(Path(host["security"]["seccompProfilePath"])))
        text = json.dumps(profile, sort_keys=True) + "\n"
        # A changed host profile changes the workspace identity. Never overwrite
        # a profile an existing container was created with.
        digest = hashlib.sha256(text.encode()).hexdigest()
        path = STATE_ROOT / "runtime/nested-podman" / f"seccomp-{digest}.json"
        if not path.exists():
            atomic_write_text(path, text)
        return ["--cap-add=SETUID", "--cap-add=SETGID", "--device=/dev/net/tun",
                "--security-opt=unmask=/proc/*", f"--security-opt=seccomp={path}",
                f"--mount=type=volume,source={nested_podman_volume(workspace_identity(workspace))},"
                f"target={HOST_HOME}/.local/share/containers"]
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise AgentBoxError(f"Cannot configure nested Podman: {exc}") from exc


def image_label(name: str, image: str | None = None) -> str | None:
    """A label of the built image, or ``None`` when it is absent or cannot be read."""
    command = ["podman", "image", "inspect", "--format",
               f"{{{{index .Labels \"{name}\"}}}}", image or IMAGE]
    try:
        result = subprocess.run(command, text=True, capture_output=True)
    except OSError:
        return None
    if result.returncode:
        return None
    value = result.stdout.strip()
    return None if value in ("", "<no value>") else value


def image_tool_groups(image: str | None = None) -> list[str] | None:
    """The groups the built image carries, or ``None`` when it cannot be read.

    ``None`` is not "no groups": an image that predates the label, or a
    Podman that cannot be asked, must not be reported as missing everything.
    """
    value = image_label(IMAGE_TOOLS_LABEL, image)
    if value is None:
        return None
    return sorted(part for part in value.split(",") if part)


def image_tool_drift(config: Config) -> tuple[list[str], list[str]]:
    """Groups the configuration wants but the image lacks, and the reverse.

    Read rather than acted on: rebuilding an image is slow and destroys
    nothing the user asked to keep, so agent-box reports the mismatch and
    lets them choose the moment.
    """
    built = image_tool_groups()
    if built is None:
        return ([], [])
    wanted = config.box.tools.enabled_groups()
    return ([g for g in wanted if g not in built], [g for g in built if g not in wanted])


#: Marks a skill directory as one agent-box installed and therefore owns.
#: Its ``digest`` is the fingerprint of the shipped copy that produced it, so
#: an install can tell "already current" from "shipped copy changed" without
#: comparing trees, and a directory with no marker is recognised as the
#: user's own and never touched.
MANAGED_SKILL_MARKER = ".agent-box-managed.json"


def skill_tree_digest(root: Path) -> str:
    """A content fingerprint of one skill directory.

    Covers relative paths and file bytes, so a renamed or deleted file
    changes the answer as surely as an edited one. The marker file itself is
    excluded, because it carries the digest.
    """
    digest = hashlib.sha256()
    for path in sorted(root.rglob("*")):
        if path.name == MANAGED_SKILL_MARKER or "__pycache__" in path.parts:
            continue
        relative = path.relative_to(root).as_posix()
        if path.is_dir():
            digest.update(b"d\0" + relative.encode() + b"\0")
            continue
        digest.update(b"f\0" + relative.encode() + b"\0")
        digest.update(path.read_bytes())
    return digest.hexdigest()


def shipped_skill(name: str) -> Path | None:
    """The copy of *name* that ships inside this package, if it exists."""
    source = MANAGED_SKILLS_SOURCE / name
    return source if (source / "SKILL.md").is_file() else None


def managed_skill_digest(target: Path) -> str | None:
    """The digest recorded in *target*'s marker, or ``None`` when unmanaged."""
    try:
        data = migrations.read(target / MANAGED_SKILL_MARKER, migrations.SKILL_MARKER)
    except (FileNotFoundError, NotADirectoryError, ValueError):
        return None
    digest = data.get("digest") if isinstance(data, dict) else None
    return digest if isinstance(digest, str) else None


def install_managed_skill(name: str, directory: Path | None = None) -> bool:
    """Install or refresh one shipped skill in the shared agent tree; whether it changed.

    agent-box installs the skills its integrations need rather than waiting
    for the user to produce them: an integration that can be switched on but
    then reports a missing file is not an integration, it is a checklist.

    Ownership is explicit and one-directional. A directory carrying the
    managed marker belongs to agent-box and is replaced whenever the shipped
    copy differs, so upgrading agent-box upgrades the skill. A directory
    *without* the marker is the user's own -- hand-written, or a symlink into
    a checkout they maintain -- and is left exactly where it is, with a
    warning, because silently overwriting someone's working tree to install a
    convenience is never the right trade.
    """
    source = shipped_skill(name)
    if source is None:
        warn(f"no skill named '{name}' ships with agent-box")
        return False
    target = (directory or AGENT_SKILLS_DIR) / name
    digest = skill_tree_digest(source)
    recorded = None
    if target.exists() or target.is_symlink():
        recorded = managed_skill_digest(target)
        if recorded is None or target.is_symlink() or skill_tree_digest(target) != recorded:
            warn(f"skill '{name}' already exists and is not managed by agent-box; keeping {target}")
            return False
        if recorded == digest:
            return False
    target.parent.mkdir(parents=True, exist_ok=True)
    # Publish only a complete, marked tree. A failed copy must not leave an
    # unmarked target that the next upgrade would mistake for user content.
    with tempfile.TemporaryDirectory(prefix=".agent-box-stage-", dir=target.parent) as staging:
        prepared = Path(staging) / name
        shutil.copytree(source, prepared, ignore=shutil.ignore_patterns("__pycache__"))
        atomic_write_json(prepared / MANAGED_SKILL_MARKER,
                          {"format_version": migrations.SKILL_MARKER.version,
                           "skill": name, "digest": digest}, 0o644)
        if target.exists() or target.is_symlink():
            if (recorded is None or target.is_symlink()
                    or managed_skill_digest(target) != recorded or skill_tree_digest(target) != recorded):
                warn(f"skill '{name}' changed during installation; keeping {target}")
                return False
            # Retire the whole old tree before cleanup: a partial rmtree must
            # never leave an unrecognizable installed skill behind on retry.
            os.replace(target, Path(staging) / "retired")
        os.replace(prepared, target)
    return True


def remove_managed_skill(name: str, directory: Path | None = None) -> bool:
    """Remove a skill agent-box installed; never one the user owns. Whether it went."""
    target = (directory or AGENT_SKILLS_DIR) / name
    recorded = managed_skill_digest(target)
    if recorded is not None and not target.is_symlink() and skill_tree_digest(target) == recorded:
        with tempfile.TemporaryDirectory(prefix=".agent-box-retired-", dir=target.parent) as retired:
            os.replace(target, Path(retired) / name)
        return True
    return False


def managed_skills(config: Config) -> set[str]:
    """The shipped skills the current configuration asks for."""
    wanted = {"ab-setup"}
    if config.agents.funes:
        wanted.add(funes.SKILL_NAME)
    if config.tracker.enabled or config.workflow.enabled:
        wanted.add("ab-tracker")
    if config.workflow.enabled:
        wanted.update(WORKFLOW_SKILLS)
    if config.host.tool_skills:
        wanted.update(name for name, groups in TOOL_SKILLS.items()
                      if any(config.box.tools.groups[group] for group in groups))
        if config.box.k3s.enabled:
            wanted.add("ab-kubernetes")
    return wanted


def sync_managed_skills(config: Config | None, directory: Path | None = None, *, remove=True) -> list[str]:
    """Bring one skill tree in line with what the configuration enables; None retires every owned skill.

    ``remove`` names the unwanted skills that may go; True means all of them.
    Returns the names installed, refreshed or removed.
    """
    directory = directory or AGENT_SKILLS_DIR
    wanted = managed_skills(config) if config is not None else set()
    changed = [name for name in sorted(wanted) if install_managed_skill(name, directory)]
    if remove and directory.is_dir():
        for target in sorted(directory.iterdir()):
            if target.name not in wanted and (remove is True or target.name in remove) and not target.is_symlink():
                if remove_managed_skill(target.name, directory):
                    changed.append(target.name)
    return changed


def claude_skill_links(config: Config) -> bool:
    """Mirror the shared skill tree into Claude's own skills directory.

    Claude reads ``~/.claude/skills`` while Codex reads ``~/.agents/skills``
    directly, so without these symlinks the two agents would see different
    skills. The links land in the user's real Claude configuration, which
    Claude sessions started outside agent-box also read -- hence the switch,
    and hence the care below.

    A name already occupied by something that is not one of these links is
    left alone with a warning: it is the user's, and a shared skill is not
    worth overwriting a real directory for. Turning the switch off removes
    only the links agent-box created, leaving anything else untouched.
    Returns whether any link was added or removed.
    """
    source, target_root = AGENT_SKILLS_DIR, CLAUDE_HOME / "skills"
    changed = False

    def points_into_tree(link: Path) -> bool:
        return link.is_symlink() and os.readlink(link).startswith(str(source) + os.sep)

    if not config.host.claude_skill_links:
        if target_root.is_dir():
            for link in target_root.iterdir():
                if points_into_tree(link):
                    link.unlink(missing_ok=True)
                    changed = True
        return changed
    if not source.is_dir():
        return changed
    target_root.mkdir(parents=True, exist_ok=True)
    for skill in source.iterdir():
        if not (skill / "SKILL.md").is_file():
            continue
        target = target_root / skill.name
        if target.is_symlink():
            try:
                if target.resolve(strict=True) == skill.resolve(strict=True):
                    continue
            except FileNotFoundError:
                pass
            warn(f"Claude skill '{skill.name}' already points elsewhere; keeping {target}")
        elif target.exists():
            warn(f"Claude skill '{skill.name}' already exists; keeping {target}")
        else:
            target.symlink_to(skill)
            changed = True
    for link in target_root.iterdir():
        if points_into_tree(link) and not link.exists():
            link.unlink(missing_ok=True)
            changed = True
    return changed


def seed_state_dir(target: Path, *sources: Path, exclude: tuple[Path, ...] = ()) -> bool:
    """Return whether the new snapshot contains any host files."""
    excluded = set()
    for path in exclude:
        if path.is_file():
            info = path.stat()
            excluded.add((info.st_dev, info.st_ino))

    def dangling_links(directory, names):
        # copytree's ignore_dangling_symlinks tests relative targets against
        # cwd; checking the source entry preserves valid relative dotfiles.
        entries = (Path(directory) / name for name in names)
        ignored = []
        for path in entries:
            if path.is_symlink() and not path.exists():
                ignored.append(path.name)
            elif excluded:
                # A config may also be reachable through an in-tree symlink
                # target or hardlink; none may reintroduce the unfiltered file.
                info = path.stat()
                if (info.st_dev, info.st_ino) in excluded:
                    ignored.append(path.name)
        return ignored

    remove_credential_tree(target)
    target.mkdir(parents=True, exist_ok=True)
    os.chmod(target, 0o700)
    copied = False
    for source in sources:
        if not source.exists():
            continue
        if source.is_dir():
            # Dotfile symlinks must become independent copies, not writable
            # links back to host files or targets unavailable inside the box.
            shutil.copytree(source, target, dirs_exist_ok=True, ignore=dangling_links)
        else:
            shutil.copy2(source, target / "config")
        # Host permissions must neither expose credentials nor prevent edits
        # to the snapshot (including a later source overriding an earlier one).
        for directory, _, files in os.walk(target):
            os.chmod(directory, 0o700)
            for name in files:
                copied = True
                path = Path(directory) / name
                os.chmod(path, 0o600 | (path.stat().st_mode & 0o100))
    return copied


GIT_IDENTITY_KEYS = ("user.name", "user.email")

#: Scoped to github.com only -- GH_TOKEN is a GitHub credential, not a
#: generic one, so this must not apply to any other remote host.
GH_CREDENTIAL_URL = "https://github.com"
#: Delegates to the GitHub CLI's own credential support (the same mechanism
#: `gh auth setup-git` configures). `gh` picks up GH_TOKEN/GITHUB_TOKEN from
#: its own process environment -- which is exactly how the token already
#: reaches the container (see `github_env`) -- so this line never embeds the
#: token value itself; it only tells git which program to ask. The
#: container's image always has `gh` on PATH (see docs/image.md).
GH_CREDENTIAL_HELPER = "!gh auth git-credential"


def _set_git_config(config_file: Path, key: str, value: str) -> None:
    """Set ``key`` to exactly one value, even if the file (e.g. a copied-in
    full host gitconfig) already defines it multiple times -- plain ``git
    config --file ... key value`` refuses to overwrite an ambiguous
    multi-valued key outright, so this always uses ``--replace-all``."""
    config_file.parent.mkdir(parents=True, exist_ok=True)
    config_file.touch(exist_ok=True)
    subprocess.run(
        ["git", "config", "--file", str(config_file), "--replace-all", key, value], check=False,
    )


def seed_git_config(target: Path, config: Config) -> bool:
    """Populate the container's git config directory and report a full host copy.

    Three outcomes for the bulk of it, by design:

    * ``full_config`` on -- copy the host's git configuration wholesale. A
      real ``~/.gitconfig`` commonly carries ``credential.helper`` entries,
      ``http.<url>.extraHeader`` bearer tokens, ``url.insteadOf`` rewrites and
      ``include.path`` directives, so this is opt-in.
    * ``identity`` on (the default) -- write a minimal config holding only
      ``user.name`` and ``user.email``, read one key at a time from the host so
      nothing else can ride along. That is what commit attribution needs and
      it reveals nothing beyond a name and address the commits would carry
      anyway.
    * both off -- only the pruning rule below; git falls back to its own defaults.

    A box sees one checkout of a repository. Git's automatic maintenance would
    take the others for deleted ones and drop their index with staged changes,
    so it never prunes worktrees there; the host's Git still does.

    Independently of those three, when GitHub token passthrough is enabled
    (``github_enabled``), a
    ``credential.https://github.com.helper`` entry is added so a plain
    ``git push`` over HTTPS actually has a usable credential path -- without
    this, forwarding ``GH_TOKEN`` into the container environment alone does
    nothing, because plain git never consults it on its own.
    """
    if config.credentials.git.full_config:
        copied = seed_state_dir(target, HOST_HOME / ".config/git", HOST_HOME / ".gitconfig")
    else:
        copied = False
        seed_state_dir(target)
        # A failed full copy did not expose the fallback identity either.
        if config.credentials.git.identity and "git-config" not in getattr(config, "_missing_snapshots", ()):
            lines = []
            for key in GIT_IDENTITY_KEYS:
                result = subprocess.run(
                    ["git", "config", "--global", "--get", key], text=True, capture_output=True,
                )
                value = result.stdout.strip() if result.returncode == 0 else ""
                if value:
                    lines.append(f"\t{key.split('.', 1)[1]} = {value}")
            if lines:
                atomic_write_text(target / "config", "[user]\n" + "\n".join(lines) + "\n")
    # The last value wins, so this has to follow any include in a copied configuration.
    with (target / "config").open("a") as stream:
        stream.write("\n[gc]\n\tworktreePruneExpire = never\n")
    if github_enabled(config):
        _set_git_config(target / "config", f"credential.{GH_CREDENTIAL_URL}.helper", GH_CREDENTIAL_HELPER)
        # SSH credentials never enter the box. Route the standard GitHub SSH
        # forms through the HTTPS helper in this disposable snapshot only.
        for prefix in ("git@github.com:", "ssh://git@github.com/"):
            subprocess.run(
                ["git", "config", "--file", str(target / "config"), "--add",
                 "url.https://github.com/.insteadOf", prefix], check=True,
            )
    return copied


@dataclass(frozen=True)
class WorkspaceRuntimeState:
    """Mutable bind sources owned by one resolved workspace box."""

    root: Path
    git: Path
    gh: Path
    glab: Path

    @property
    def launch_env(self) -> Path:
        return workspace_launch_root(STATE_ROOT, self.root.name)

    @property
    def notify_events(self) -> Path:
        return paths.workspace_notify_events_root(STATE_ROOT, self.root.name)


def workspace_state_root(workspace_id: str) -> Path:
    return STATE_ROOT / "runtime/workspaces" / workspace_id


def workspace_private_mounts(workspace_id: str) -> dict[Path, Path]:
    """Per-workspace mounts outside the state tree also need shutdown checks."""
    return {CONTAINER_LAUNCH_ENV: workspace_launch_root(STATE_ROOT, workspace_id),
            paths.CONTAINER_NOTIFY_EVENTS: paths.workspace_notify_events_root(STATE_ROOT, workspace_id),
            paths.CONTAINER_AGY_ROOT: agy_state_root(STATE_ROOT, workspace_id)}


def workspace_state_dirs(workspace_id: str) -> list[Path]:
    """Every directory agent-box keeps for one workspace, its own state root first."""
    return [workspace_state_root(workspace_id), TRACKER_RUNTIME_DIR / "workspaces" / workspace_id,
            POLICY_RUNTIME_DIR / "workspaces" / workspace_id, registries.runtime_dir(workspace_id),
            kubeconfigs.runtime_dir(workspace_id), cloud.runtime_dir(workspace_id).parent,
            HOST_SESSIONS_ROOT / workspace_id, host_browser_output_root(STATE_ROOT, workspace_id),
            links.directory(workspace_id), mcode_state_root(STATE_ROOT, workspace_id),
            *workspace_private_mounts(workspace_id).values(),
            private_host_launch_root(workspace_id)]


def record_workspace_path(workspace_id: str, path: str) -> None:
    """Name the project beside its state, for ``agent-box workspaces``; the id alone cannot."""
    root = workspace_state_root(workspace_id)
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    # Bytes, as the path itself is: a directory name need not be UTF-8.
    atomic_write_bytes(root / WORKSPACE_PATH_FILE, os.fsencode(path) + b"\n", 0o600)


def workspace_runtime_state(workspace: Workspace) -> WorkspaceRuntimeState:
    root = workspace_state_root(workspace_identity(workspace))
    return WorkspaceRuntimeState(root=root, git=root / "git", gh=root / "gh", glab=root / "glab")


def legacy_runtime_state(workspace: Workspace | None = None) -> WorkspaceRuntimeState:
    """State used only by the retained disposable argv compatibility path."""
    return WorkspaceRuntimeState(
        root=workspace_runtime_state(workspace).root if workspace is not None else STATE_ROOT,
        git=STATE_ROOT / "git",
        gh=STATE_ROOT / "gh",
        glab=STATE_ROOT / "glab",
    )


def git_snapshot_mounts(runtime_state):
    """All three writable snapshots are reseeded on box creation, even with forwarding disabled."""
    return [
        (runtime_state.git, HOST_HOME / ".config/git", False),
        (runtime_state.gh, HOST_HOME / ".config/gh", False),
        (runtime_state.glab, HOST_HOME / ".config/glab-cli", False),
    ]


def _requested_mcode_profiles(config: Config) -> tuple[str, ...]:
    profile = getattr(config, "_mcode_profile", None)
    return (profile,) if profile else ()


def _mcode_auth_source(profile: str):
    source, reason = mcode.auth_source_status(profile)
    home = paths.mcode_profile_home(profile)
    if source is None or not (home.is_symlink() or (home / "auth").is_symlink()):
        return source, reason
    # Only a symlink can point elsewhere, and collecting the boundaries slows every launch.
    protected, destinations, _reservations, writable = _mount_boundary_policy(prune=False)
    return mcode.auth_source_status(
        profile,
        protected_sources=protected,
        reserved_destinations=destinations,
        protected_writable_sources=writable,
    )


def prepare_container_lifetime_state(
    config: Config, *, runtime_state: WorkspaceRuntimeState | None = None,
    workflow_seed: Path | None = None,
) -> None:
    """Seed bind-mount sources immediately before creating a new box.

    Git and CLI configuration snapshots are directory bind mounts. Reseeding them replaces
    their root inodes, so it is safe only when no workspace container is using
    them.  Callers for persistent boxes therefore invoke this only from the
    new-container branch under the workspace transition lock.  The retained
    disposable argv helper prepares on every run because its box has no
    surviving mounts.
    """
    has_workspace_state = runtime_state is not None
    runtime_state = runtime_state or legacy_runtime_state()
    ensure_state_dirs()
    if has_workspace_state:
        agy_state_root(STATE_ROOT, runtime_state.root.name).mkdir(mode=0o700, parents=True, exist_ok=True)
        mcode_root = mcode_state_root(STATE_ROOT, runtime_state.root.name)
        mcode_root.mkdir(mode=0o700, parents=True, exist_ok=True)
        for profile in mcode.forwarded_profiles(extra_profiles=_requested_mcode_profiles(config)):
            profile_dir = mcode_root / profile
            profile_dir.mkdir(mode=0o700, exist_ok=True)
            (profile_dir / "auth").mkdir(mode=0o700, exist_ok=True)
            auth_src, _ = _mcode_auth_source(profile)
            if auth_src is not None:
                # Create missing auth/ directories private to the user so a login made
                # inside the box is shared back to the host on later launches.
                if not auth_src.parent.exists():
                    auth_src.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
                if not auth_src.exists():
                    auth_src.mkdir(mode=0o700, exist_ok=True)
    if getattr(config, "_freehand_state", False):
        freehand.prepare_home()
    if config.box.persistent_cache:
        for path in (STATE_ROOT / "cache", XDG_CACHE_HOME / "claude-code", XDG_CACHE_HOME / "claude-cli-nodejs"):
            path.mkdir(parents=True, exist_ok=True)
    # Recovery can already have withheld copies missing from the original box.
    if not herdr.recovering() or not hasattr(config, "_missing_snapshots"):
        config._missing_snapshots = [key for key in getattr(config, "_missing_snapshots", ()) if key == "links"]
    git = seed_git_config(runtime_state.git, config)
    gh = seed_state_dir(
        runtime_state.gh,
        *((HOST_HOME / ".config/gh",) if config.credentials.github.config else ()),
    )
    source, rendered = None, None
    glab_error = None
    if config.credentials.gitlab.config:
        source = glab_config_dir()
        try:
            rendered = glab_config.snapshot_config(source / "config.yml")
        except AgentBoxError as exc:
            # A locked keyring or an unreadable file costs the box its glab login, not its launch.
            glab_error = str(exc)
            source = None
    if source:
        # The original may contain rotating OAuth refresh tokens. Never publish
        # that file even briefly; only the access-token snapshot reaches the mount.
        glab = seed_state_dir(runtime_state.glab, source, exclude=(source / "config.yml",))
        if rendered is not None:
            atomic_write_text(runtime_state.glab / "config.yml", rendered, 0o600)
            glab = True
    else:
        glab = seed_state_dir(runtime_state.glab)
    # Only creation knows which files came from the host. The box can edit all three copies.
    for key, copied in (("git-config", git), ("gh-config", gh), ("glab-config", glab)):
        section, setting = CREDENTIAL_SNAPSHOTS[key]
        if not copied and getattr(getattr(config.credentials, section), setting):
            config._missing_snapshots.append(key)
            reason = glab_error if key == "glab-config" and glab_error else "no host files to copy"
            warn(f"{key.removesuffix('-config')} configuration not forwarded to this box ({reason})")
    tracker_mounts(config, runtime_state)[0][0].mkdir(parents=True, exist_ok=True)
    for source, _, _ in [*registries.mounts(config, runtime_state.root.name),
                         *kubeconfigs.mounts(config, runtime_state.root.name),
                         *cloud.mounts(config, runtime_state.root.name)]:
        source.mkdir(mode=0o700, parents=True, exist_ok=True)
    if kubeconfigs.mounts(config, runtime_state.root.name):
        (kubeconfigs.runtime_dir(runtime_state.root.name) / "cache").mkdir(mode=0o700, exist_ok=True)
        if config.box.persistent_cache:
            (STATE_ROOT / "cache/kube").mkdir(mode=0o700, parents=True, exist_ok=True)
    try:
        if config.box.links.enabled:
            links.prepare(runtime_state.root.name)
        elif not links.foreign_root():
            # The name can be reused before the old broker's liveness check.
            links.stop(runtime_state.root.name)
    except (OSError, ValueError) as exc:
        raise AgentBoxError(f"Cannot end the previous link broker of this workspace: {exc}") from exc
    if config.tracker.enabled or config.workflow.enabled:
        if workflow_seed is not None:
            workflow_seed.mkdir(mode=0o700, parents=True, exist_ok=True)
        for problem in tracker_warnings(config):
            warn(problem)


def agent_tree_mounts() -> list[tuple[Path, Path, bool]]:
    """Mount ``~/.agents`` safely while letting agents maintain their skills.

    Scope, decided deliberately: the **whole** ``~/.agents`` tree is walked
    recursively, not just ``~/.agents/skills``.

    The tree itself is bind-mounted read-only at its own path, then ``skills/``
    is overlaid read-write. This lets skill-authoring agents create and update
    their own skills without also granting write access to shared agent
    definitions, commands, or prompt fragments elsewhere in the tree.

    Every symlink in the tree is followed so it resolves in the container.
    External targets linked from ``skills/`` are read-write; targets linked
    only from elsewhere stay read-only. Symlinks pointing back inside
    ``~/.agents`` are skipped (the whole-tree mounts already cover them), and
    a broken symlink is warned about and skipped rather than failing the run.
    """
    agents = AGENTS_DIR
    if not agents.is_dir():
        return []
    skills = AGENT_SKILLS_DIR
    mounts: list[tuple[Path, Path, bool]] = [(agents, agents, True)]
    if skills.is_dir() and not skills.is_symlink():
        mounts.append((skills, skills, False))
    external_modes: dict[Path, bool] = {}
    for link in sorted(agents.rglob("*")):
        if not link.is_symlink():
            continue
        try:
            host_target = link.resolve(strict=True)
        except (OSError, RuntimeError):
            warn(f"broken agent symlink: {link}")
            continue
        if agents in host_target.parents or host_target == agents:
            continue  # already covered by the whole-tree mounts above
        read_only = not link.is_relative_to(skills)
        # The same target can be shared by skill and non-skill links. One
        # writable skill reference must keep that target writable regardless
        # of which link sorts first.
        external_modes[host_target] = external_modes.get(host_target, True) and read_only
    for host_target, read_only in sorted(
        external_modes.items(), key=lambda item: (len(item[0].parts), str(item[0]))
    ):
        mounts.append((host_target, host_target, read_only))
    return mounts


#: Podman's stable name for the host as seen from inside a container. Both
#: pasta and slirp4netns write it into the container's /etc/hosts, so it does
#: not depend on which rootless network backend is in use.
CONTAINER_HOST_ALIAS = "host.containers.internal"
#: Podman's magic ``--add-host`` target: the host's address as the container
#: sees it, resolved by Podman at creation time rather than guessed here.
CONTAINER_HOST_GATEWAY = "host-gateway"
#: Host names that mean "this machine" to the host but would mean "this
#: container" inside one. Compared lower-cased; an IPv6 literal has already
#: had its brackets stripped by ``urlsplit``.
LOOPBACK_HOSTNAMES = frozenset({"localhost", "127.0.0.1", "::1"})


def is_ip_literal(host: str) -> bool:
    """True when *host* is an address rather than a name to be resolved."""
    try:
        ipaddress.ip_address(host)
    except ValueError:
        return False
    return True


def is_host_local(host: str) -> bool:
    """True when *host* names an address this machine itself answers on.

    Binding is the test rather than an inventory of interface addresses: the
    kernel lets a socket bind only to an address the local stack owns, which
    is precisely the question being asked, and it needs neither a subprocess
    nor a dependency. The candidate addresses come from the host's own
    resolver, so a LAN name that DNS points at this machine is recognised the
    same way a bare address literal is.

    Any resolution or binding failure answers "not local", which leaves the
    URL untouched: an address agent-box cannot reason about is better handed
    to the skill verbatim than redirected on a guess.
    """
    try:
        candidates = socket.getaddrinfo(host, None, type=socket.SOCK_STREAM)
    except OSError:
        return False
    for family, socktype, proto, _canonname, sockaddr in candidates:
        try:
            with socket.socket(family, socktype, proto) as probe:
                probe.bind(sockaddr)
        except OSError:
            continue
        return True
    return False


def container_tracker_url(raw: str) -> str:
    """Rewrite a Vikunja address that has no name worth preserving.

    A self-hosted tracker is almost always configured on the host as
    ``http://127.0.0.1:3456``. Inside a container that address is the
    *container's* own loopback, so the skill would fail to connect with no
    hint as to why. The same trap closes on the host's own LAN address:
    Podman's rootless networking gives the container that address too, so
    forwarding it verbatim still addresses the container. Rewriting only the
    host part -- scheme, port and path are preserved -- turns the host's own
    setting into a working one without asking the user to maintain a second
    URL, and without touching the host configuration the skill also uses
    outside agent-box.

    Only an address with no name to preserve is rewritten here: ``localhost``
    or an IP literal belonging to this machine. A DNS name that resolves to
    the host keeps its URL and is redirected by :func:`tracker_host_args`
    instead, because rewriting it would break TLS certificate validation and
    reverse-proxy virtual-host routing. A genuinely remote Vikunja -- a LAN
    box next door or a public domain -- is returned unchanged.
    """
    url = raw.strip()
    if not url:
        return ""
    parts = urllib.parse.urlsplit(url)
    try:
        host, port = parts.hostname, parts.port
    except ValueError:
        # A malformed authority (e.g. a non-numeric port). Not agent-box's to
        # repair: hand it through and let the skill report it.
        return url
    if host is None:
        return url
    if host.lower() not in LOOPBACK_HOSTNAMES and not (
            is_ip_literal(host) and is_host_local(host)):
        return url
    netloc = CONTAINER_HOST_ALIAS if port is None else f"{CONTAINER_HOST_ALIAS}:{port}"
    if parts.username:
        credentials = parts.username
        if parts.password:
            credentials = f"{credentials}:{parts.password}"
        netloc = f"{credentials}@{netloc}"
    return urllib.parse.urlunsplit(parts._replace(netloc=netloc))


def sync_tracker_runtime(config: Config, directory: Path | None = None, *, policy=False, container=True,
                         freehand_connection="", binds=None, workspace=None) -> None:
    """Render only explicitly enabled capabilities; directory mounts see atomic updates."""
    guidance = getattr(config, "_workflow_guidance", None)
    launch = getattr(config, "_launch", {})
    # A nested --host uses the outer box even when a project or flag
    # selected a different cluster policy from the saved global default.
    cluster_policy = config.box.k3s.to_dict() if container and policy else getattr(config, "_cluster_policy", None)
    agy_state = getattr(config, "_agy_state_mounted", None)
    freehand_state = getattr(config, "_freehand_state_mounted", None)
    if container and policy:
        agy_state = bool(agy_state)
    if cluster_policy is not None:
        launch = {key: value for key, value in launch.items() if key != "k3s"}
    browser_enabled = config.box.browser.active()
    network = config.box.network.to_dict()
    isolated_network = container and config.box.network.mode != "host"
    base = getattr(config, "_project_base", config)
    standalone = ()
    families = ()
    unverified = False
    if policy and container and binds is not None:
        try:
            if not inside_box():
                standalone = funes.standalone_paths(config)
            # Every role already knows the default Funes home, including its Git-relative names.
            defaults = {paths.DEFAULT_FUNES_HOME, paths.DEFAULT_FUNES_HOME / "memory"}
            if getattr(base, "_private_paths", ()) or set(standalone) - defaults:
                from .role_tools import mounted_worktrees
                families = tuple(mounted_worktrees(binds, workspace))
        except (OSError, RuntimeError):
            # Defer the error to scoped tools. Ordinary sessions can still run.
            unverified = True
    private_paths = session_private_paths(config, binds=binds, standalone=standalone, families=families) if policy else []
    # Nested agents need the grant names. The values stay in the session environment.
    env_forward = [*getattr(config, "_env_forward", ()), *config.box.env.forward]
    env_forward.extend(name for name, value in config.box.env.set.items() if value)
    config = base
    directory = TRACKER_RUNTIME_DIR if directory is None else directory
    if not policy and not (config.tracker.enabled or config.workflow.enabled):
        (directory / "config.json").unlink(missing_ok=True)
        try:
            directory.rmdir()
        except OSError:
            pass
        return
    directory.mkdir(parents=True, exist_ok=True)
    os.chmod(directory, 0o700)
    tracker = config.tracker.to_dict()
    if not config.tracker.enabled:
        tracker["connections"] = {}
    external = {name: spec.to_dict() for name, spec in config.agents.external_apis.items() if spec.enabled}
    if freehand_connection:
        # The per-exec variable is the only carrier for this credential, even
        # if another enabled connection happens to use the same key.
        key = external[freehand_connection]["api_key"]
        for spec in external.values():
            if spec["api_key"] == key:
                spec["api_key"] = ""
    if isolated_network:
        for spec in external.values():
            for cli in EXTERNAL_ENDPOINTS:
                spec[cli]["url"] = container_tracker_url(spec[cli]["url"])
    cli_settings = {name: getattr(config.agents, name).to_dict() for name in ("claude", "codex", "agy", "mcode")}
    del cli_settings["claude"]["statusline"]
    # A nested --host inside a box still launches the CLI in that box.
    if container or inside_box():
        for settings in cli_settings.values():
            del settings["host_bypass_permissions"]
    rendered = {
        **({"private_paths": private_paths} if private_paths else {}),
        **({"workflow_guidance": guidance} if guidance else {}),
        "tracker": tracker,
        "tracker_urls": {name: container_tracker_url(connection.url) if isolated_network else connection.url
                         for name, connection in config.tracker.connections.items()
                         if config.tracker.enabled},
        "global_tracker_urls": getattr(config, "_global_tracker_urls", {
            name: connection.url for name, connection in config.tracker.connections.items()}),
        "workflow": rendered_workflow(config, external),
        "usage": checked_layout(config.usage),
        "agents": {
            "default": config.agents.default,
            "funes": config.agents.funes,
            **cli_settings,
            "host_env": config.agents.host_env.to_dict(),
            "external_apis": external,
        },
        "credentials": {"git": config.credentials.git.to_dict(),
                        "github": config.credentials.github.to_dict(),
                        "gitlab": config.credentials.gitlab.to_dict(),
                        "registries": config.credentials.registries.to_dict(),
                        "kubernetes": config.credentials.kubernetes.to_dict(),
                        "cloud": config.credentials.cloud.to_dict()},
        # A nested box inherits the outer box's sound socket at the same path.
        "box": {"tools": config.box.tools.to_dict(), "browser": config.box.browser.to_dict(), "k3s": config.box.k3s.to_dict(),
                "network": network,
                "podman": config.box.podman.to_dict(),
                "persistent_cache": config.box.persistent_cache,
                "audio": config.box.audio, "links": config.box.links.to_dict()},
        "container": container,
        # Re-applied over the project configuration inside the session.
        "launch": launch,
    }
    if hasattr(config, "_box_policy"):
        rendered["box_policy"] = copy.deepcopy(config._box_policy)
        # A nested launch may explicitly replace its inherited outer network.
        rendered["box_policy"]["box"]["network"] = network
        # Browser containers are per-session capabilities, independent of the box image.
        rendered["box_policy"]["box"]["browser"] = {"enabled": browser_enabled}
        # A joined box snapshots the per-launch choice. Nested Freehand still
        # needs the global opt-in that controls its shared MCP registration.
        if (global_enabled := _global_browser_enabled(config)) != browser_enabled:
            rendered["global_browser_enabled"] = global_enabled
        rendered["box"]["browser"] = {"enabled": browser_enabled}
    if cluster_policy is not None:
        rendered["cluster_policy"] = copy.deepcopy(cluster_policy)
    if agy_state is not None:
        rendered["agy_state"] = agy_state
    if freehand_state is not None:
        rendered["freehand_state"] = freehand_state
    if policy and not container and not inside_box():
        # Scoped roles still need to exclude retained stores after opt-out.
        rendered["funes_profile"] = paths.funes_profile(config)
    if unverified or getattr(config, "_funes_unverified", False):
        rendered["funes_unverified"] = True
    if config.agents.funes and not config.host.claude_skill_links:
        # A nested launch must also respect the owner's discovery opt-out.
        rendered["host"] = {"claude_skill_links": False}
    if config.agents.funes and (container and inside_box() or getattr(config, "_funes_nested", False)):
        # A nested --host still reads the mounts of the box it runs in.
        rendered["funes_nested"] = True
    if config.agents.funes and getattr(config, "_funes_stale", False):
        rendered["funes_stale"] = True
    if personal := getattr(config, "_personal", None):
        from .personal_config import snapshot as personal_snapshot
        rendered["personal"] = personal_snapshot(personal, container=container)
    if env_forward:
        rendered["env_forward"] = list(dict.fromkeys(env_forward))
    atomic_write_json(directory / "config.json", rendered, 0o600)


def session_runtime(config, *, container=True, runtime_state=None, freehand_connection="", binds=None, workspace=None):
    """Snapshots survive detached sessions; later launches never replace their file."""
    import uuid
    if container:
        if runtime_state is None:
            raise ValueError("Container snapshots require workspace runtime state")
        root = tracker_mounts(config, runtime_state)[0][0]
    else:
        root = TRACKER_RUNTIME_DIR if config.tracker.enabled or config.workflow.enabled else POLICY_RUNTIME_DIR
    directory = root / "sessions" / uuid.uuid4().hex
    sync_tracker_runtime(config, directory, policy=True, container=container, freehand_connection=freehand_connection,
                         binds=binds, workspace=workspace)
    path = directory / "config.json"
    return path


def requested_network(saved, options):
    network = copy.deepcopy(saved)
    if options.network is not None:
        network.mode = options.network
    if options.publish is not None:
        network.ports = list(options.publish)
    if options.host_ports is not None:
        network.host_ports = list(options.host_ports)
    return network


def launch_config(options=None, *, box_policy=None):
    """Saved settings, then the project and its owner's choices, then this launch's flags."""
    from . import launch_options, personal_config
    options = options or launch_options.LaunchOptions()
    session = bool(os.environ.get("AGENT_BOX_RUNTIME_CONFIG"))
    if session and options.overrides.get("notify"):
        # Ignored entirely, so it cannot lift a project's silence for the sessions below this one.
        options = replace(options, overrides={k: v for k, v in options.overrides.items() if k != "notify"})
    base = runtime_config_base()
    overrides = {**getattr(base, "_launch", {}), **options.overrides}
    config = effective_config(base)
    if session and not inside_box():
        # The snapshot omits host settings, but this launch still runs on the owner's desktop.
        config.host.personal_browser = personal_config.saved_browser()
    if "notify" in options.overrides:
        personal_config.speak_by_flag(config)
    if overrides.get("notify"):
        config.host.notifications.enabled = base.host.notifications.enabled
    elif "notify" not in overrides and personal_config.silence(config):
        overrides["notify"] = False
    policy = config._project_base.box.env.overlay(options.env)
    if box_policy is not None:
        browser_enabled = config.box.browser.active()
        if not box_policy["workflow_mount"]:
            from .launch_options import WORKFLOW_KEYS
            required = next((key for key in overrides if key in WORKFLOW_KEYS | {"tracker", "project"}), None)
            if required:
                raise AgentBoxError(f"--{required} needs a workflow mount absent from the running workspace box; "
                                    "end it with agent-box stop and rerun")
        apply_box_policy(config, box_policy)
        apply_box_policy(config._project_base, box_policy)
        # An empty request must not activate unused names remembered by the box on snapshot replay.
        for key, section in CREDENTIAL_SELECTIONS.items():
            if overrides.get(key) and not getattr(config.credentials, section).active:
                del overrides[key]
        for key in CREDENTIAL_SNAPSHOTS:
            if key in box_policy.get("missing_snapshots", ()):
                overrides.pop(key, None)
        if not config.box.links.enabled:
            overrides.pop("links", None)
        config.box.browser.off = not browser_enabled
    launch_options.apply(config, overrides)
    config.box.network = requested_network(config.box.network, options)
    # The snapshot renders from the layer beneath the project overlay. Only
    # --no-workflow's withdrawal of the tracker and the --tracker account belong
    # there; any other flag would reach a project copy made inside the session.
    if "workflow" in overrides:
        launch_options.apply(config._project_base, {"workflow": overrides["workflow"]})
    if "tracker" in options.overrides:
        launch_options.bind_tracker_account(config, overrides["tracker"])
    if options.overrides.get("notify") and config.host.notifications.usable:
        # Clear inherited suppression in the same environment used by hooks,
        # panes and observers. Keep an explicit --env opt-out on this launch.
        off = notify_module.NOTIFY_OFF_ENV
        if off not in dict(options.env) and policy.set.get(off, os.environ.get(off)):
            policy = policy.overlay([(off, "")], environ={})
    config.box.env = policy
    if config.tracker.enabled:
        from .project_config import check_tracker_server, load
        provider = config.tracker.provider
        project_url = overrides.get("tracker") or load().get("tracker", {}).get("connections", {}).get(provider, {}).get("url")
        check_tracker_server(session_account(config).connection(provider).url, project_url)
    return config


def tracker_mounts(config: Config, runtime_state: WorkspaceRuntimeState) -> list[tuple[Path, Path, bool]]:
    # The workspace root is mounted even with integrations disabled. Keep
    # credentials outside it, and never mount host or other workspace sessions.
    workspace = runtime_state.root.name
    policy = getattr(config, "_box_policy", None)
    if policy is not None:
        source, destination, read_only = policy["session_mount"]
        mounts = [(Path(source), Path(destination), read_only)]
        if policy["workflow_mount"]:
            mounts.append((WORKFLOW_STATE, CONTAINER_WORKFLOW_STATE, False))
        return mounts
    if not (config.tracker.enabled or config.workflow.enabled):
        return [(POLICY_RUNTIME_DIR / "workspaces" / workspace, CONTAINER_POLICY_RUNTIME_DIR, True)]
    return [(TRACKER_RUNTIME_DIR / "workspaces" / workspace, CONTAINER_TRACKER_RUNTIME_DIR, True),
            (WORKFLOW_STATE, CONTAINER_WORKFLOW_STATE, False)]


def tracker_host_alias(raw: str) -> str:
    """The tracker hostname that must be pointed back at the host, or ``""``.

    Only a DNS name qualifies. Loopback names and address literals are
    already handled by :func:`container_tracker_url`, and a name that
    resolves anywhere but this machine is reachable from the container as it
    stands.
    """
    url = raw.strip()
    if not url:
        return ""
    try:
        parts = urllib.parse.urlsplit(url)
        parts.port
        host = parts.hostname
    except ValueError:
        return ""
    if not host or host.lower() in LOOPBACK_HOSTNAMES or is_ip_literal(host):
        return ""
    return host if is_host_local(host) else ""


def tracker_host_args(config: Config) -> list[str]:
    """``--add-host=NAME:host-gateway`` for a host-local tracker hostname.

    A self-hosted tracker is often addressed by a LAN name such as
    ``pm.example.org`` that DNS resolves to the host's own address. Podman's
    rootless networking hands the container that same address, so the
    forwarded URL names the container itself and the connection is refused
    with nothing to suggest why. Mapping the name to the host gateway fixes
    the destination while leaving the name in the URL intact, so SNI,
    certificate validation and reverse-proxy virtual-host routing all still
    see the name the server was configured for -- none of which survives a
    URL rewrite.

    Structural rather than per-exec: the mapping belongs to the same
    container lifetime as the mounts it addresses, and changing it therefore
    rebuilds the box rather than silently diverging from the running one.
    """
    if config.box.network.mode == "host":
        return []
    urls = [connection.url for connection in config.tracker.connections.values()] if config.tracker.enabled else []
    urls += [getattr(spec, cli).url for spec in config.agents.external_apis.values() if spec.enabled
             for cli in EXTERNAL_ENDPOINTS]
    hosts = {tracker_host_alias(url) for url in urls}
    return [f"--add-host={host}:{CONTAINER_HOST_GATEWAY}" for host in sorted(hosts) if host]



def rendered_workflow(config: Config, external: dict) -> dict:
    """The session's workflow, without weights of APIs the session cannot reach.

    A disabled API is not rendered, so its name would fail the session's
    vendor check; it cannot run there either, so its share is dropped rather
    than rendering a placeholder API entry. Without a reachable positive
    weight the session has nothing to balance and runs list order.
    """
    # Global proposals need the saved grant value to recognize a revocation.
    workflow = config.workflow.to_dict()
    balance = workflow["balance"]
    reachable = set(vendor_names(external))
    balance["weights"] = {name: weight for name, weight in balance["weights"].items() if name in reachable}
    if not any(balance["weights"].values()):
        balance["mode"] = "off"
    return workflow


def tracker_warnings(config: Config) -> list[str]:
    from .external_config import validate_connections
    problems = validate_connections(config)
    problems += config.workflow.validate(config.agents.external_apis) + config.agents.codex.validate() if config.workflow.enabled else []
    if config.tracker.enabled:
        if not config.tracker.provider:
            problems.append("No tracker provider selected; choose one with agent-box config or in the project configuration")
        else:
            if not config.tracker.connection().usable:
                problems.append("Tracker is enabled but its default connection needs a server URL and token")
            if config.tracker.provider not in IMPLEMENTED_TRACKERS:
                problems.append(f"Tracker provider {config.tracker.provider} is not implemented; choose "
                                + " or ".join(name.title() for name in IMPLEMENTED_TRACKERS))
    if config.workflow.enabled and not config.tracker.enabled:
        problems.append("Workflow needs an enabled tracker connection before tracked work")
    return problems


def _global_browser_enabled(config: Config) -> bool:
    saved = getattr(config, "_project_base", config)
    return getattr(saved, "_global_browser_enabled", saved.box.browser.enabled)


def browser_warnings(config: Config, agent: str) -> list[str]:
    if agent == "freehand" and config.box.browser.active() and not _global_browser_enabled(config):
        return ["Freehand browser unavailable. Enable box.browser.enabled globally and run "
                f"agent-box config apply on the host to register {browser.SERVER}."]
    return []


def information_invocation(agent, rest):
    """Keep image downloads out of diagnostics, including provider-specific help syntax."""
    if agent in BUNDLED_AGENTS:
        return BUNDLED_AGENTS[agent].invocation(rest).info
    if agent == "claude":
        flags = rest[:rest.index("--")] if "--" in rest else rest
        return bool(_CLAUDE_INFORMATION_FLAGS.intersection(flags)) or "-V" in flags
    if agent == "codex":
        tokens = list(codex_launch_tokens(rest))
        command = next((arg for arg in tokens if not arg.startswith("-")), None)
        return command == "help" or any(arg in {"--help", "-h", "--version", "-V"} for arg in tokens)
    return agent == "doctor"


def browser_invocation(agent, rest):
    if agent not in BROWSER_AGENTS:
        return False
    if agent == "claude":
        return is_claude_session_invocation(rest) and not information_invocation(agent, rest)
    # Freehand can also query the browser directly from a shell, without a turn.
    if agent == "freehand" and rest[:1] == ["mcp"]:
        return (rest[1:3] in (["tools", browser.SERVER], ["call", browser.SERVER])
                and not freehand.invocation(rest).info)
    return host_interactive_invocation(agent, rest, batch=True)


def browser_session_id(agent: str) -> str:
    """Do not reuse stale browser sockets/artifacts when the OS recycles a PID."""
    return f"{agent}-{os.getpid()}-{uuid.uuid4().hex[:8]}"


def browser_session_root(runtime_state: WorkspaceRuntimeState) -> Path:
    """Where every browser session of one workspace keeps its state."""
    return runtime_state.root / "browser"


BROWSER_MCP_SERVER_NAME = browser.SERVER
CLAUDE_SKILL_LINKS_ENV = "AGENT_BOX_CLAUDE_SKILL_LINKS"
IMAGE_TOOLS_ENV = "AGENT_BOX_TOOLS"
BROWSER_ENABLED_ENV = "AGENT_BOX_BROWSER"
BROWSER_SESSION_GRACE_SECONDS = 60

def browser_codex_overrides(session_dir: Path | None, server_command: list[str] | None = None, *, server_name=BROWSER_MCP_SERVER_NAME) -> list[str]:
    """``-c`` overrides registering the browser MCP for one Codex launch.

    An inline TOML table under ``mcp_servers.<name>``, which Codex merges into
    the servers from ``~/.codex/config.toml`` rather than replacing them --
    verified against codex-cli 0.152.1 with ``codex ... mcp list``. The user's
    host-backed ``~/.codex/config.toml`` is never written to; this is the same
    ephemeral mechanism :func:`codex_runtime_overrides` already uses to
    disable ChatGPT desktop MCP servers, and the two compose.
    """
    if session_dir is None:
        return []
    command, *args = server_command or browser.box_client(session_dir)
    table = (
        f"command={toml_string(command)}, "
        f"args=[{', '.join(toml_string(arg) for arg in args)}]"
    )
    return [f"mcp_servers.{server_name}={{{table}}}"]


def browser_claude_args(session_dir: Path | None, server_command: list[str] | None = None, *, server_name=BROWSER_MCP_SERVER_NAME) -> list[str]:
    """``--mcp-config`` for one Claude launch, after writing the file.

    Claude Code has no ``-c``-style inline override, but ``--mcp-config``
    takes a JSON file that applies to that invocation only; the user's
    host-backed Claude configuration is not touched. ``--strict-mcp-config``
    is deliberately *not* passed, so the servers the user already configured
    stay loaded alongside this one -- verified against Claude Code 2.1.258.

    The file is written under the workspace runtime state, which is already
    bind-mounted into the box at the same absolute path, so the path is valid
    on both sides without any new mount.
    """
    if session_dir is None:
        return []
    command, *args = server_command or browser.box_client(session_dir)
    config_path = session_dir / "mcp.json"
    atomic_write_json(config_path, {
        "mcpServers": {server_name: {"command": command, "args": args}},
    })
    return ["--mcp-config", str(config_path)]


#: A just-created session directory can only belong to a launch that is still
#: starting up -- one that has not created the workspace box yet, so the "no
#: box is running" test below would wrongly call it stale. Anything genuinely
#: abandoned is older than this by a wide margin.
BROWSER_SESSION_GRACE_SECONDS = 60


def remove_browser_sessions(runtime_state: WorkspaceRuntimeState) -> None:
    """After box removal, catch browsers started during shutdown before deleting their state."""
    root = browser_session_root(runtime_state)
    if root.exists():
        browser.stop(runtime_state.root.name, "workspace")
        shutil.rmtree(root)


def prune_stale_browser_sessions(runtime_state: WorkspaceRuntimeState, keep: str) -> None:
    """Drop browser state left behind by launches that are long gone.

    Only ever called while the workspace has no running container, under the
    workspace transition lock: with no box there is no agent session, so
    nothing can still be using these directories. That makes the rule exact
    rather than a timeout guess, and it is why a *detached* tmux session --
    which keeps its box alive -- can never have its browser state deleted out
    from under it.

    ``keep`` and the grace period cover the one gap in that argument: a
    concurrent launch that has created its own directory but has not yet
    created the box.
    """
    root = browser_session_root(runtime_state)
    if not root.is_dir():
        return
    cutoff = time.time() - BROWSER_SESSION_GRACE_SECONDS
    for entry in root.iterdir():
        if entry.name == keep:
            continue
        try:
            recent = entry.stat().st_mtime > cutoff
        except OSError:
            continue
        if not recent:
            shutil.rmtree(entry, ignore_errors=True)


def browser_session(
    config: Config, workspace: Workspace, runtime_state: WorkspaceRuntimeState, agent: str,
) -> Path | None:
    """This launch's private browser state directory, or ``None`` when off.

    Per launch, not per workspace: two concurrent Claude/Codex sessions in one
    box get separate directories, so neither the (in-memory) profile nor the
    output directory is ever shared by accident.

    A failure to prepare the directory is reported and degrades to "no
    browser" rather than aborting: a browser is an extra capability, and
    losing it is not a reason to refuse to start the agent.
    """
    if not config.box.browser.active() or agent not in BROWSER_AGENTS:
        return None
    session_id = browser_session_id(agent)
    try:
        with workspace_transition_lock(workspace):
            current = inspect_workspace_container(workspace_container_name(workspace))
            if current is None or current.get("State", {}).get("Status") != "running":
                prune_stale_browser_sessions(runtime_state, keep=session_id)
            session_dir = browser_session_root(runtime_state) / session_id
            (session_dir / "output").mkdir(parents=True, exist_ok=True)
    except (AgentBoxError, OSError) as exc:
        warn(f"browser integration is on but its session state could not be prepared: {exc}")
        return None
    return session_dir


def build_mounts(
    workspace: Workspace, extra_mounts: list[MountSpec], script_dir: Path,
    config: Config | None = None,
    runtime_state: WorkspaceRuntimeState | None = None,
) -> list[str]:
    return mount_flags(workspace_binds(workspace, extra_mounts, script_dir, config, runtime_state))


def mount_flags(binds):
    from .mounts import bind_mount_argument

    return [arg for dst, (src, ro) in binds.items()
            for arg in ("--mount", bind_mount_argument(src, dst, ro))]


def mcode_runtime_admitted(config: Config, agent: str | None = None) -> bool:
    """Protect the bundled executable when this session can use MiniMax."""
    agent = config.agents.default if agent is None else agent
    workflow = config.workflow
    return agent == "mcode" or (
        workflow.enabled and (workflow.review.final_reviewer.get("provider") == "mcode"
                              or any(spec.get("provider") == "mcode" for _, spec in workflow.candidates()))
    )


def agy_runtime_admitted(config: Config, agent: str | None = None) -> bool:
    selected = config.agents.default if agent is None else agent
    return selected == "agy"


def _inherited_project_file(workspace: Workspace) -> Path | None:
    from . import project_config

    local = project_config.project_path(workspace.cwd)
    source = project_config.effective_path(local.parent)
    # A bind would follow a symlink that the project loader refuses.
    if source != local and not source.is_symlink() and source.is_file():
        return source
    return None


def _replaced_bind(spec, path: Path) -> bool:
    """Saving a file replaces it, while a running box keeps the bound original."""
    try:
        verify_mounted_object(inspect_workspace_container(spec.admitted_id or spec.name) or {}, path, path)
    except ValueError:
        return True
    except OSError:
        return False  # Unverifiable: a restart might not help.
    return False


def workspace_binds(
    workspace: Workspace, extra_mounts: list[MountSpec], script_dir: Path,
    config: Config | None = None,
    runtime_state: WorkspaceRuntimeState | None = None, *, check_mcode: bool = False, check_agy: bool = False,
) -> dict[Path, tuple[Path, bool]]:
    """Choose the effective source and access mode at each bind destination.

    Everything the agent should see is mounted at the *same absolute path*
    it has on the host (see workspace.py's module docstring) -- there is no
    container-specific home or workspace root to translate to, because the
    container's user/home mirror the host's (agent_box.identity).

    This is deliberately a pure rendering step.  Call
    :func:`prepare_container_lifetime_state` before creating a new container
    so every bind source exists and mutable Git/GH source directories have
    been seeded without replacing roots of a live box.
    """
    from .mounts import MountSpec, plan_mounts

    mount_workspace_runtime_state = runtime_state is not None
    runtime_state = runtime_state or legacy_runtime_state(workspace)
    # The project root and any explicit --mount paths can legitimately
    # overlap (a --mount of a parent directory containing the project is
    # the documented way to expose sibling repos); plan_mounts collapses
    # that deterministically instead of issuing two overlapping podman
    # --mount flags for the same tree.
    requested = [MountSpec(workspace.host_root, False, "project root"), *extra_mounts]
    # A linked worktree keeps its repository elsewhere; neither Git nor settings
    # discovery works without it. It is writable like the project, as in a box of
    # the main checkout. A mount that already covers it keeps its access mode; the
    # read-only agent tree does not count, or work on its own repository would fail.
    common = linked_common_directory(workspace)
    if common and not any(common.is_relative_to(path)
                          for path in (*(mount.path for mount in requested), CODEX_HOME, CLAUDE_HOME)):
        requested.append(MountSpec(common, False, "Git metadata"))
    if common and (project_file := _inherited_project_file(workspace)) and not any(
            project_file.is_relative_to(mount.path) for mount in requested):
        requested.append(MountSpec(project_file, True, "inherited project configuration"))
    project_mounts = plan_mounts(requested)
    for mount in project_mounts:
        if freehand.overlaps(mount.path, paths.FREEHAND_HOME):
            raise AgentBoxError("A workspace mount overlaps the Freehand home. Choose a narrower project or mount.")
    kube_pairs = kubeconfigs.mounts(config, runtime_state.root.name)
    registry_pairs = registries.mounts(config, runtime_state.root.name)
    # Managed credential copies sit at standard tool paths. An explicit mount
    # at one of them would win the destination below, and one beneath them
    # would overlay it, replacing the filtered read-only copy (or the kubectl
    # cache overlay) with host data; refuse both. Parent mounts stay allowed:
    # the managed directory is layered over them.
    managed = [(dst, "forwarded kubeconfigs, k3s and kubectl cache", "kubeconfig forwarding and k3s")
               for _, dst, _ in kube_pairs]
    managed += [(dst, "forwarded registry logins", "registry forwarding") for _, dst, _ in registry_pairs]
    for mount in project_mounts:
        for dst, what, switch in managed:
            if mount.path.is_relative_to(dst):
                raise AgentBoxError(f"An explicit mount at {mount.path} conflicts with the managed {what} "
                                    f"in {dst}; remove that mount or disable {switch}")
    pairs: list[tuple[Path, Path, bool]] = [
        # Agent homes intentionally remain host-backed and shared: they hold
        # the user's provider authentication and durable agent settings. Git
        # and CLI configs below are different because their copied, writable config is
        # a snapshot owned by one workspace box lifetime.
        (CODEX_HOME, CODEX_HOME, False),
        (CLAUDE_HOME, CLAUDE_HOME, False),
    ]
    # Standalone Codex installs its host executable under ~/.codex/packages.
    # Keep that subtree read-only in boxes so containers use the image binary
    # and cannot overwrite a host Codex binary reserved by Herdr recovery.
    codex_packages = CODEX_HOME / "packages"
    if codex_packages.is_dir() and not codex_packages.is_symlink():
        pairs.append((codex_packages, codex_packages, True))
    pairs += [
        # Shared tool caches/state. uv/mise own their concurrency handling;
        # Rust gets standard in-container homes backed by agent-box-private
        # persistent storage rather than the host's real ~/.cargo/~/.rustup.
        (STATE_ROOT / "uv", HOST_HOME / ".local/share/uv", False),
        (STATE_ROOT / "mise", HOST_HOME / ".local/share/mise", False),
        (STATE_ROOT / "mise/state", HOST_HOME / ".local/state/mise", False),
        # `mise use -g` records its choice in the global config, not the data
        # directory; an installed tool without that choice is a dead shim. It
        # is the box's own, never the host's: the host's mise may name tools
        # and backends the image does not have.
        (STATE_ROOT / "mise-config", HOST_HOME / ".config/mise", False),
        (STATE_ROOT / "cargo", HOST_HOME / ".cargo", False),
        (STATE_ROOT / "rustup", HOST_HOME / ".rustup", False),
        (script_dir / "container-launcher", CONTAINER_LAUNCHER, True),
        (script_dir, CONTAINER_LAUNCHER_ROOT / "agent_box", True),
    ]
    if config is not None and config.box.persistent_cache:
        pairs += [(STATE_ROOT / "cache", XDG_CACHE_HOME, False),
                  (XDG_CACHE_HOME / "claude-code", XDG_CACHE_HOME / "claude-code", False),
                  (XDG_CACHE_HOME / "claude-cli-nodejs", XDG_CACHE_HOME / "claude-cli-nodejs", False)]
    if mount_workspace_runtime_state:
        # The keeper needs only this workspace's lifecycle lock and snapshots,
        # never another workspace's writable runtime state.
        pairs.append((runtime_state.root, runtime_state.root, False))
        if config is not None and config.box.k3s.enabled:
            # Read-only over the writable runtime root: the sidecar mounts
            # registries.yaml from here, and the box must not rewrite it.
            pairs.append((k3s_state_dir(runtime_state), k3s_state_dir(runtime_state), True))
    # Only default-home preferences live outside the mounted Claude tree.
    # A relocated home keeps its preferences inside that tree and must not
    # gain access to unrelated default or sibling sidecars.
    if CLAUDE_HOME == DEFAULT_CLAUDE_HOME and DEFAULT_CLAUDE_SIDECAR.is_file():
        pairs.append((DEFAULT_CLAUDE_SIDECAR, DEFAULT_CLAUDE_SIDECAR, False))

    # These directories are always mounted so Git and its CLIs work inside the
    # container. Their source contents are prepared separately at box
    # creation, never while merely calculating an attach spec.
    pairs += git_snapshot_mounts(runtime_state)
    pairs += agent_tree_mounts()
    pairs += tracker_mounts(config, runtime_state)
    pairs += registry_pairs
    pairs += kube_pairs
    if config.box.persistent_cache and kube_pairs:
        pairs.append((STATE_ROOT / "cache/kube", kubeconfigs.KUBECONFIG_DIR / "cache", False))
    pairs += cloud.mounts(config, runtime_state.root.name)
    if config.box.links.enabled:
        root = links.directory(runtime_state.root.name)
        pairs.append((root, root, True))

    if not config.box.persistent_cache:
        destinations = [mount.path for mount in project_mounts] + [dst for _, dst, _ in pairs]
        covering = next((dst for dst in destinations if XDG_CACHE_HOME.is_relative_to(dst)), None)
        if covering is not None:
            raise AgentBoxError(
                f"Host mount {covering} includes the disposable tool cache {XDG_CACHE_HOME}. "
                "Choose a different cache path or a more specific workspace/mount, "
                "or enable Workspace box > Keep tool cache between boxes")

    binds = {spec.path: (spec.path, spec.read_only) for spec in project_mounts}
    for src, dst, ro in pairs:
        binds.setdefault(dst, (src.resolve() if dst == CONTAINER_WORKFLOW_STATE else src, ro))
    if config.box.audio and (PULSE_DIR / "native").is_socket():
        # The directory keeps the endpoint reachable after an audio server restart.
        # A read-only bind prevents replacing the socket while allowing connections.
        binds[PULSE_DIR] = (PULSE_DIR, True)
    if check_mcode:
        mcode.check_image_mounts(binds)
    if check_agy:
        agy.check_image_mounts(binds)
    if mount_workspace_runtime_state:
        if any(dst.is_relative_to(CONTAINER_LAUNCH_ENV) or CONTAINER_LAUNCH_ENV.is_relative_to(dst) for dst in binds):
            raise AgentBoxError("A mount overlaps the private launch environment directory")
        binds[CONTAINER_LAUNCH_ENV] = (runtime_state.launch_env, False)
        if not inside_box():
            target = paths.CONTAINER_NOTIFY_EVENTS
            if target in binds:
                raise AgentBoxError("A mount overlaps the notification event directory")
            binds[target] = (runtime_state.notify_events, True)
    if mount_workspace_runtime_state:
        mcode_root = mcode_state_root(STATE_ROOT, runtime_state.root.name)
        for profile in mcode.forwarded_profiles(extra_profiles=_requested_mcode_profiles(config)):
            profile_target = paths.mcode_profile_home(profile)
            if any(dst.is_relative_to(profile_target) or profile_target.is_relative_to(dst) for dst in binds):
                raise AgentBoxError(f"A mount overlaps the managed MiniMax profile directory {profile_target}")
            binds[profile_target] = (mcode_root / profile, False)
            auth_src, _ = _mcode_auth_source(profile)
            if auth_src is not None:
                binds[profile_target / "auth"] = (auth_src, False)
        target = paths.CONTAINER_AGY_ROOT
        if any(dst.is_relative_to(target) or target.is_relative_to(dst) for dst in binds):
            raise AgentBoxError("A mount overlaps the managed Antigravity CLI state directory")
        binds[target] = (agy_state_root(STATE_ROOT, runtime_state.root.name), False)
    if mount_workspace_runtime_state and getattr(config, "_freehand_state", False):
        freehand.check_home()
        if paths.FREEHAND_HOME in binds:
            raise AgentBoxError("A managed mount conflicts with the Freehand home")
        binds[paths.FREEHAND_HOME] = (paths.FREEHAND_HOME, False)
    if config.agents.funes and not inside_box() and (shared := funes.mounts(config)):
        try:
            check_funes_sources((src.resolve() for src, ro in binds.values() if not ro),
                                [src.resolve() for src, _ in shared.values()])
        except (MountError, OSError, RuntimeError) as exc:
            raise AgentBoxError(f"Cannot share read-only Funes memory. {exc}") from exc
        for target, bind in shared.items():
            if any(dst.is_relative_to(target) or target.is_relative_to(dst) for dst in binds):
                raise AgentBoxError(f"A mount overlaps shared Funes memory at {target}")
            binds[target] = bind
    return binds


def box_workflow_seed(binds, workspace, config, *, scoped_handoffs=True):
    """Only fresh scoped launches impose an outside-checkout layout on existing box integrations."""
    from .repo_binding import NoWorktree, repository_root
    source, read_only = binds.get(CONTAINER_WORKFLOW_STATE, (None, True))
    if source is None:
        return None
    resolved = source.resolve()
    if scoped_handoffs:
        def worktree(environment):
            try:
                return repository_root(workspace.cwd, environ=environment, require_inside=True)
            except NoWorktree:
                return None
            except AgentBoxError:
                return workspace.host_root

        target = worktree(box_git_environment(config))
        if target is not None:
            roots = (target, worktree(os.environ))
            overlaps = any(root and (CONTAINER_WORKFLOW_STATE.is_relative_to(root) or resolved.is_relative_to(root))
                           for root in roots)
            if overlaps and bound_workflow_checkout(config, target):
                raise AgentBoxError("The box workflow mount must be outside the checkout; use a host session or another checkout path")
    return resolved if resolved == WORKFLOW_STATE.resolve() and not read_only else None


def workflow_mount_source(binds, cwd, checkout, *, environ=None):
    from .repo_binding import BINDING_FILE
    state = CONTAINER_WORKFLOW_STATE
    source, read_only = binds.get(state, (None, True))
    if read_only or source is None or not source.is_absolute() or checkout is None:
        return None
    root, *git_paths = checkout
    try:
        if state.is_relative_to(root) or not cwd.is_relative_to(root):
            return None
        metadata = root / ".git"
        if not metadata.exists():
            return None
        binding = root / BINDING_FILE
        paths = [cwd, metadata, metadata.resolve(), *(path.resolve() for path in git_paths)]
        if binding.exists():
            paths.extend((binding, binding.resolve()))
        for path in paths:
            mount = next((parent for parent in (path, *path.parents) if parent in binds), None)
            if mount is None or binds[mount][0] != mount:
                return None
    except (OSError, RuntimeError):
        return None
    children = [(dst, src, ro) for dst, (src, ro) in binds.items() if dst != state and dst.is_relative_to(state)
                and (ro or src != source / dst.relative_to(state))]
    if children:
        try:
            handoff, family = workflow_state.checkout_directories(root, common_dir=git_paths[-1], environ=environ)
        except (AgentBoxError, OSError, RuntimeError):
            return None
        handoffs = [state / handoff, state / family]
        locks = workflow_state.checkout_locks(state, root, managed=handoff.is_relative_to(family))
        for dst, src, ro in children:
            if any(dst.is_relative_to(path) or path.is_relative_to(dst) for path in handoffs):
                return None
            if src != source / dst.relative_to(state) and any(path.is_relative_to(dst) for path in locks):
                return None
    return source


def running_box_checkout(name, cwd, environment):
    """Read the worktree and its metadata using Git and the actual mounts in the admitted box."""
    git_settings = [f"--env={key}" for key in environment if key.startswith("GIT_")]
    # rev-parse has no NUL output mode. Keep each pathname intact, including a trailing newline.
    probe = r"""for field in --is-inside-work-tree --show-toplevel --git-dir --git-common-dir; do
    git rev-parse --path-format=absolute "$field" || exit 1
    printf '\000'
done"""
    try:
        result = subprocess.run(
            ["podman", "exec", f"--workdir={cwd}", *git_settings, name, "sh", "-c", probe],
            env=environment, capture_output=True, timeout=15,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    fields = result.stdout.split(b"\n\0")
    if result.returncode or len(fields) != 5 or fields[0] != b"true" or fields[-1]:
        return None
    paths = tuple(Path(os.fsdecode(field)) for field in fields[1:-1])
    return paths if all(path.is_absolute() for path in paths) and cwd.is_relative_to(paths[0]) else None


def box_workflow_storage(config, rest, spec, cwd, git_env):
    checkout = running_box_checkout(spec.name, cwd, git_env)
    source, _ = spec.binds.get(CONTAINER_WORKFLOW_STATE, (None, True))
    writable = workflow_mount_source(spec.binds, cwd, checkout, environ=git_env) is not None
    return codex_workflow_storage(config, rest, cwd, source, destination=CONTAINER_WORKFLOW_STATE,
                                  checkout=checkout[0] if checkout else None, common_dir=checkout[-1] if checkout else None,
                                  environ=git_env, writable=writable)


def agy_workflow_shell(environment, *, spec=None):
    """Restore safe creation permissions if agy resets its terminal's umask."""
    advice = "If the terminal reports umask 0000, run umask 0022 before each Git write."
    if ("BASH_ENV" in environment or "ENV" in environment
            or Path(environment.get("SHELL", "bash")).name != "bash"):
        warn(f"Antigravity keeps your shell and startup settings. {advice}")
        return {}
    package = CONTAINER_LAUNCHER_ROOT / "agent_box" if spec else paths.PACKAGE_ROOT
    source = spec.binds.get(package, (None,))[0] if spec else package
    startup = package / agy.WORKFLOW_STARTUP
    # Bash expands BASH_ENV, including command substitutions, before opening it.
    try:
        available = source and (source / startup.name).is_file() and os.access(source / startup.name, os.R_OK)
    except OSError:
        available = False
    if not available or not re.fullmatch(r"/[\w./ +@-]+", str(startup), re.ASCII):
        retry = " For an older box, run agent-box stop and relaunch." if spec else ""
        warn(f"Antigravity cannot use the packaged Bash startup file. {advice}{retry}")
        return {}
    # Reading /proc avoids changing the launcher's process-wide umask.
    try:
        match = re.search(rb"^Umask:\s*([0-7]{4})$", Path("/proc/self/status").read_bytes(), re.M)
    except OSError:
        match = None
    mask = int(match[1], 8) | 0o022 if match else 0o077
    return {"BASH_ENV": str(startup), agy.WORKFLOW_UMASK: f"{mask:04o}"}


def agy_workflow_git(config, cwd, environment, *, spec=None, box_shell=None):
    from .repo_binding import BINDING_FILE, repository_root

    admitted = None
    mounts = {}

    def visible(path):
        nonlocal admitted, mounts
        if spec is None:
            return True
        if admitted is None:
            admitted = inspect_workspace_container(spec.admitted_id or spec.name)
            if (not admitted or not re.fullmatch(r"[0-9a-f]{64}", admitted.get("Id", ""))
                    or spec.admitted_id and admitted["Id"] != spec.admitted_id
                    or not _container_belongs_to_workspace(admitted, spec.workspace_id)
                    or admitted.get("State", {}).get("Status") != "running"):
                return False
            mounts = {Path(mount["Destination"]): mount for mount in admitted.get("Mounts", [])
                      if mount.get("Destination")}
        covering = next((parent for parent in (path, *path.parents) if parent in mounts), None)
        if covering is None:
            return False
        mount = mounts[covering]
        if mount.get("Type") != "bind" or mount.get("Source") != str(covering) or mount.get("RW") is not True:
            return False
        verify_mounted_object(admitted, path, path)
        return True

    root = next((parent for parent in (cwd, *cwd.parents) if os.path.lexists(parent / ".git")), None)
    if root is None:
        return None
    if not (root / BINDING_FILE).is_file() and not getattr(config, "_launch", {}).keys() & {"tracker", "project"}:
        return None
    try:
        if not bound_workflow_checkout(config, root):
            return None
        directory = agy.linked_git_directory(root / ".git", environment, visible=visible)
        if directory is not None:
            if spec is not None:
                checkout = running_box_checkout(admitted["Id"], cwd, environment)
                verified = checkout is not None and checkout[0] == root and checkout[2] == directory
                verified = verified and not any(
                    target.is_relative_to(directory) and not visible(target) for target in mounts
                )
            else:
                verified = repository_root(cwd, environ=environment, require_inside=True) == root
            if not verified:
                raise AgentBoxError("Antigravity cannot verify linked-worktree Git metadata in the launch environment. "
                                    "Use an ordinary linked worktree with the common .git writable and visible.")
            if admitted is not None and box_shell is not None:
                # Both exec flags and the tmux pane overlay take precedence over the box's own startup.
                box_shell.update(item.split("=", 1) for item in admitted["Config"].get("Env") or ()
                                 if item.startswith(("SHELL=", "BASH_ENV=", "ENV=")))
        return directory
    except (AgentBoxError, OSError, ValueError) as exc:
        warn(str(exc))
        return None


@cache
def oci_runtime() -> str:
    """A failure is remembered too: both forms of one box's arguments must agree on the answer."""
    try:
        return nested_podman.host_info()["ociRuntime"]["name"]
    except (OSError, ValueError, KeyError, TypeError):
        return ""


def kvm_args(config: Config, enabled: bool = True) -> list[str]:
    """``/dev/kvm`` passthrough, when there is something in the box to use it.

    Tied to the ``virtualization`` tool group: without QEMU in the image the
    device is a bind with no consumer, and handing a container a device it has
    no use for is not a neutral default. ``--no-kvm`` withholds it for a launch.
    """
    if not config.box.tools.groups["virtualization"]:
        return []
    if not enabled or not Path("/dev/kvm").exists():
        return []
    if not os.access("/dev/kvm", os.R_OK | os.W_OK):
        warn("/dev/kvm exists but current user cannot access it; KVM disabled")
        return []
    args = ["--device=/dev/kvm"]
    runtime = oci_runtime()
    if runtime == "crun":
        args.append("--group-add=keep-groups")
    else:
        warn(f"OCI runtime is {runtime or 'unknown'}; /dev/kvm will be passed through without keep-groups")
    return args


PULSE_DIR = HOST_RUNTIME_DIR / "pulse"


def audio_warnings(config: Config) -> list[str]:
    socket = PULSE_DIR / "native"
    if config.box.audio and not socket.is_socket():
        return [f"Audio is enabled but {socket} is not a sound-server socket; workspace boxes start without sound"]
    return []


def github_enabled(config: Config) -> bool:
    """Whether a GitHub credential may reach the container at all.

    Being logged in to ``gh`` on the host is not consent, and neither is
    having ``GH_TOKEN`` exported in the launching shell -- an agent container
    is a different trust boundary from your interactive shell, and a variable
    that happens to be in the environment is not a decision about it. So the
    config switch gates *both* the host-derived token and any already-exported
    one; ``--[no-]gh-token`` sets that switch for one launch.
    """
    return config.credentials.github.token


def github_env(config: Config) -> list[str]:
    """``--env`` flags carrying a GitHub token, or nothing at all.

    A token read from ``gh auth token`` is placed in this short-lived launch
    process's environment, then forwarded by *name*. Podman inherits that
    environment when it is exec'd, while its argv contains only
    ``--env=GH_TOKEN``. This is deliberately different from putting the token
    after ``=`` in argv, which exposes it through process inspection.
    """
    if not github_enabled(config):
        return []
    existing = [n for n in ("GH_TOKEN", "GITHUB_TOKEN") if os.environ.get(n)]
    if existing:
        # Already in the environment and now permitted: forward by name, so
        # the value never appears in the container's argv.
        return [f"--env={name}" for name in existing]
    if not shutil.which("gh"):
        warn("GitHub token passthrough is enabled but 'gh' is not installed on the host")
        return []
    result = subprocess.run(["gh", "auth", "token"], text=True, capture_output=True)
    token = result.stdout.strip() if result.returncode == 0 else ""
    if not token:
        warn("GitHub token passthrough is enabled but the host has no token; run 'gh auth login'")
        return []
    os.environ["GH_TOKEN"] = token
    return ["--env=GH_TOKEN"]


#: Variables that *are* a provider credential. Off by default: Claude and
#: Codex authenticate through the mounted ~/.claude / ~/.codex directories,
#: so a container normally needs none of these.
PROVIDER_API_KEY_ENV = ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN")
AGY_API_KEY_ENV = agy.API_KEY_ENV
#: Endpoint and plumbing settings -- where requests go and how. Without them
#: a container behind a proxy or on a third-party endpoint cannot reach the
#: network at all, so these default on.
COMMON_TRANSPORT_ENV = (*AGENT_PROXY_VARIABLES, "ALL_PROXY", "all_proxy", "SSL_CERT_FILE", "NODE_EXTRA_CA_CERTS")
PROVIDER_TRANSPORT_ENV = (
    "ANTHROPIC_BASE_URL", "CLAUDE_CODE_USE_BEDROCK", "CLAUDE_CODE_USE_VERTEX", *COMMON_TRANSPORT_ENV,
)


def provider_transport_environment(config, inherited, root=None):
    """Apply launch transport policy without replaying unrelated session settings."""
    proxy = agent_proxy_environment(config, inherited, root)
    environment = dict(inherited)
    if environment.pop(AGENT_PROXY_ACTIVE, None) == "1":
        for name in AGENT_PROXY_VARIABLES:
            environment.pop(name, None)
    environment.pop(AGENT_PROXY_FILE, None)
    assignments = config.box.env.overlay(environ=inherited).set
    environment.update({name: assignments[name] for name in COMMON_TRANSPORT_ENV if name in assignments})
    environment.update(proxy)
    return paths.anchor_ca_paths(environment)


def strip_unforwarded_agy_credentials(config, environment, keys=(*PROVIDER_API_KEY_ENV, AGY_API_KEY_ENV)):
    """Bundled Antigravity and Freehand need an explicit grant for inherited API keys."""
    forwarded = set(config.box.env.forward) | set(getattr(config, "_env_forward", ()))
    for key in keys:
        if key not in forwarded:
            environment.pop(key, None)


def forwarded_user_values(config, environment):
    # A session keeps its project's assignments as names; one that is empty on purpose is still an assignment.
    assigned = personal_record(config).get("environment", ())
    return {key: environment[key] for key in config.box.env.forward
            if key not in config.box.env.set and (environment.get(key) or key in assigned and key in environment)}


def box_global_git_config():
    return str(HOST_HOME / ".config/git/config")


def box_git_environment(config):
    # The private tmux overlay and Git probe use the same per-invocation selection.
    selected = forwarded_user_values(config, os.environ) | config.box.env.set
    return ({k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
            | {"GIT_CONFIG_GLOBAL": box_global_git_config()}
            | {k: v for k, v in selected.items() if k.startswith("GIT_")})


def user_env(config: Config, *, environment=None) -> list[str]:
    """``--env`` flags for the variables the user asked agent-box to pass.

    Two spellings, matching the two halves of ``config.box.env``. A forwarded
    name becomes ``--env=NAME``, which tells Podman to inherit the value from
    the client process, so a secret never lands in an argv that ``/proc``
    exposes to other processes on the host; a name with no value in the
    current environment is skipped rather than defined as empty, because an
    empty variable and an absent one mean different things to most programs.
    An explicit assignment is represented here as ``--env=NAME=VALUE``.
    The exec renderer moves known credentials into the client environment.
    Use the forwarding list for arbitrary secrets.

    An explicit assignment wins over a forward of the same name: it is the
    more specific statement, and letting the shell silently override a value
    written in the config file would make the file a suggestion.
    """
    assignments = config.box.env.set
    environment = os.environ if environment is None else environment
    names = forwarded_user_values(config, environment)
    return [
        *(f"--env={name}" for name in names),
        *(f"--env={name}={value}" for name, value in sorted(assignments.items())),
    ]


def _provider_env_names(config: Config, agent: str) -> tuple[str, ...]:
    # Adding a launch target must not extend an existing provider credential grant.
    provider_access = agent in {"claude", "codex", "shell", "doctor"}
    transport = PROVIDER_TRANSPORT_ENV if provider_access else COMMON_TRANSPORT_ENV
    return (
        *(PROVIDER_API_KEY_ENV if provider_access and config.agents.host_env.api_keys else ()),
        *(transport if config.agents.host_env.transport else ()),
    )


def provider_env(config: Config, agent: str) -> list[str]:
    # --env=NAME (not NAME=value) so a secret never lands in the argv, which
    # is world-readable via /proc on most systems.
    return [f"--env={name}" for name in _provider_env_names(config, agent) if os.environ.get(name)]


def _workspace_speed_environment(config, agent, *, freehand_connection=""):
    """Check only Claude speed flags from this launch's resolved forwarding policy."""
    from .speed import CLAUDE_TRANSPORTS_WITHOUT_FAST
    names = (*CLAUDE_TRANSPORTS_WITHOUT_FAST, "CLAUDE_CODE_DISABLE_FAST_MODE")
    if freehand_connection:
        # Named Freehand drops provider selectors without a baseline for nested roles.
        from .external_launch import auth_name
        names = tuple(name for name in names if not auth_name(name))
    forwarded = {*_provider_env_names(config, agent), *config.box.env.forward}
    return {name: config.box.env.set.get(name, os.environ.get(name, "")) for name in names
            if name in config.box.env.set or name in forwarded}


def k3s_state_dir(runtime_state: WorkspaceRuntimeState) -> Path:
    """The kubeconfig and registries.yaml of this workspace's k3s sidecar."""
    return runtime_state.root / "k3s"


def network_arguments(config, api_port=None):
    errors = networking.problems(config.box.network, config.box.k3s)
    try:
        if errors:
            raise ValueError(errors[0])
        return networking.arguments(config.box.network, api_port)
    except ValueError as exc:
        raise AgentBoxError(str(exc)) from None


def prepare_network(config):
    api_forward = networking.forwards_k3s_api(config.box.network, config.box.k3s.enabled)
    if config.box.network.host_ports or api_forward:
        try:
            backend = nested_podman.host_info().get("rootlessNetworkCmd")
        except ValueError as exc:
            raise AgentBoxError(str(exc)) from None
        if backend != "pasta":
            if api_forward:
                raise AgentBoxError("k3s API forwarding requires host Podman's pasta backend")
            raise AgentBoxError("selected host-service forwarding requires host Podman's pasta backend; "
                                "clear --host-port with --no-host-ports or configure pasta")


def k3s_box_args(
    config: Config, workspace: Workspace, runtime_state: WorkspaceRuntimeState | None,
) -> list[str]:
    """The box's route to its cluster: pasta's loopback forward and the kubeconfig.

    The API is published on host loopback, which Podman's host alias does
    not reach, and publishing it on the LAN would expose a cluster-admin
    endpoint. ``-T`` forwards the box's own 127.0.0.1:PORT to the host's.
    Structural: the port is fixed when the sidecar is created, so a
    recreated sidecar recreates the box too.
    """
    if not config.box.k3s.enabled:
        return network_arguments(config)
    runtime_state = runtime_state or workspace_runtime_state(workspace)
    port = k3s.api_port(workspace_identity(workspace))
    return [*network_arguments(config, int(port)),
            f"--env=KUBECONFIG={kubeconfigs.CONTAINER_K3S_KUBECONFIG}"]


def prepare_k3s(config: Config, workspace: Workspace, runtime_state: WorkspaceRuntimeState, *,
                allow_pull=True) -> k3s.PreparedCluster | None:
    """Bring this workspace's cluster up. Only an admitted box can withdraw access.

    Before the box is specified, because the sidecar's published port is
    part of the box's identity; under the transition lock, so two launches
    do not create the sidecar twice.
    """
    kubeconfigs.validate(config)
    with host_k3s.admission_lock(), workspace_transition_lock(workspace):
        herdr.check_recovery_admission()
        host_k3s.verify(config, runtime_state.root)
        if config.box.k3s.enabled:
            workspace_id, state_dir = workspace_identity(workspace), k3s_state_dir(runtime_state)
            box = inspect_workspace_container(workspace_container_name(workspace))
            require_workspace_launchable(box)
            # Only the creation path calls this: a box found now won the
            # race and owns its cluster policy, even when its hash matches.
            if not workspace_box_recreatable(box):
                raise LaunchRaced("a workspace box appeared while this launch was starting")
            # Recreation will reject unreadable policy. Do so before touching
            # the sidecar and repeat under the later box creation lock.
            last_box_config(runtime_state, config, require_readable=True)
            checked = release_k3s(workspace, config, runtime_state, replacement=config.box.k3s, allow_pull=allow_pull)
            return k3s.ensure(workspace_id, config.box.k3s, state_dir, workspace.host_root,
                              allow_pull=allow_pull, checked_spec=checked)


def release_k3s(workspace: Workspace, config: Config | None = None,
                runtime_state: WorkspaceRuntimeState | None = None, *,
                failed_start: k3s.PreparedCluster | None = None, replacement: K3sConfig | None = None,
                allow_pull=True) -> str | None:
    """Stop the sidecar once no box uses it, unless the configuration keeps it.

    ``persistent`` keeps a running cluster between boxes. A cluster the
    configuration no longer asks for, or one bound to its box, stops as soon
    as agent-box sees the box gone. A box that ended on its own is only
    noticed by the next agent-box command for the workspace. On relaunch,
    return the spec checked before stopping so ensure can reuse the image.
    """
    runtime_state = runtime_state or workspace_runtime_state(workspace)
    state_dir = k3s_state_dir(runtime_state)
    # Creating a sidecar creates this directory and deleting its data removes
    # it: without one no sidecar exists here, and neither the configuration
    # nor Podman need be asked.
    if not state_dir.is_dir():
        return
    retained = host_k3s.load(runtime_state.root)
    if retained and retained["owners"] and (failed_start is None or retained["box"]["k3s"]["enabled"]):
        return
    if k3s.foreign_cluster_in_use(runtime_state.root):
        return
    recorded = (Config.from_dict({"box": retained["box"]}) if retained else
                last_box_config(runtime_state, config))
    if recorded is None and (failed_start is None or config is None):
        return
    settings = k3s.cleanup_policy(runtime_state.root, (recorded or config).box.k3s)
    workspace_id = workspace_identity(workspace)
    if failed_start is not None:
        # A failed plan may predate publication of its own box policy. It
        # owns this start, never the prior volume or a replacement cluster.
        if (not failed_start.rollback or not failed_start.still_pending(workspace_id)
                or k3s.running_instance(workspace_id, include_stopped=True) != failed_start.instance):
            return
        settings = replace(settings, enabled=True, lifetime="box", persistent_data=not failed_start.created_disposable)
    if settings.enabled and settings.lifetime != "box":
        return
    if not settings.enabled:
        # A disabled host environment owns no cluster to retire before a new start.
        if retained and replacement is not None:
            return
        # Switching the cluster off is not asking for its data to go.
        settings = replace(settings, persistent_data=True)
    if retained and (retained["box"]["k3s"]["enabled"] or replacement is not None):
        host_k3s.local_podman()
    box = inspect_workspace_container(workspace_container_name(workspace))
    if not workspace_box_recreatable(box):
        # Another profile may have won creation without a route to this
        # cluster. Only its immutable settings can rule it out as a consumer.
        if failed_start is None or not _container_belongs_to_workspace(box, workspace_id):
            return
        if box["Config"]["Labels"].get(WORKSPACE_CONTAINER_K3S_LABEL) != "false":
            return
    checked = None
    if replacement is not None:
        checked = k3s.check_replacement(runtime_state.root, replacement, workspace.host_root, allow_pull=allow_pull)
    if k3s.stop(workspace_id, settings, state_dir, rollback=failed_start is not None):
        print(f"agent-box: stopped the k3s cluster {k3s.name(workspace_id)}", file=sys.stderr)
    return checked


def box_policy_path(root: Path) -> Path:
    """One atomic publication slot per workspace. UUID order cannot establish recency."""
    records = list(root.glob("box-*.json"))
    if len(records) > 1:
        raise AgentBoxError("ambiguous workspace creation policies")
    return records[0] if records else root / "box-current.json"


def read_box_policy(root: Path, policy_id: str) -> dict:
    policy = migrations.BOX_POLICY.prepare(json.loads(read_owned_path(box_policy_path(root))))
    if policy.get("policy_id") != policy_id:
        raise AgentBoxError("running workspace box has a different creation policy; stop and relaunch")
    return policy


def last_box_config(runtime_state: WorkspaceRuntimeState, current: Config | None = None,
                    *, require_readable: bool = False) -> Config | None:
    """The configuration the workspace's latest box was created with; ``None`` when unreadable.

    Data a box used goes or stays by the policy that box was created with, as
    every session in it did: a setting changed since, or read by a command
    that never joined the box, must not delete what the box was told to keep,
    nor keep what it was told to discard. Without any box record ``current``
    (by default the current configuration) applies. Recreation requires every
    record to be readable and unambiguous before replacing it.
    """
    config = current or effective_config(runtime_config_base())
    try:
        policy = box_policy_path(runtime_state.root)
        if not policy.exists():
            return config
        return apply_box_policy(copy.deepcopy(config), json.loads(read_owned_path(policy)))
    except (OSError, ValueError, TypeError, KeyError, AttributeError, AgentBoxError):
        if require_readable:
            raise AgentBoxError("cannot recreate workspace: unreadable or unsupported creation policy; "
                                "preserve the existing policy files and resolve them before retrying") from None
        return None


def release_nested_podman(workspace: Workspace, config: Config | None = None) -> None:
    """Delete disposable nested Podman data once the workspace has no box.

    ``config`` is the gone box's own; without it the box's record decides,
    and an unreadable record keeps the data. An exited box that is still
    present keeps its volume mounted; the next box's creation decides for it.
    """
    config = config or last_box_config(workspace_runtime_state(workspace))
    if config is None or config.box.podman.persistent_data:
        return
    workspace_id = workspace_identity(workspace)
    # The volume first: most workspaces have none, and then Podman is asked once.
    if _nested_podman_volume_owner(workspace_id) is None:
        return
    if inspect_workspace_container(workspace_container_name(workspace)) is not None:
        return
    if remove_nested_podman_volume(workspace_id):
        print(f"agent-box: deleted the nested Podman data {nested_podman_volume(workspace_id)}", file=sys.stderr)


def confirm_k3s(spec: WorkspaceContainerSpec) -> None:
    """Refuse to start a box whose cluster moved after this launch prepared it.

    The sidecar is prepared under one hold of the transition lock and the box
    is created under a later one, so an ``agent-box stop`` in between would
    leave a box forwarding to no cluster. Checked under the creation lock
    instead of holding one lock from preparation to creation, which would
    put the whole launch path, session prompts included, inside it.
    """
    config = spec.creation_config
    if not config.box.k3s.enabled:
        return
    if spec.cluster_start and not spec.cluster_start.still_pending(spec.workspace_id):
        raise LaunchRaced("another launch took over the k3s cluster")
    running = k3s.matches_running(spec.workspace_id, config.box.k3s, k3s_state_dir(spec.runtime_state),
                                  Path(spec.workspace_path), spec.cluster_start)
    expected = network_arguments(config, int(k3s.api_port(spec.workspace_id))) if running else []
    if not running or any(arg not in spec.create_argv for arg in expected):
        raise LaunchRaced("the k3s cluster was stopped or recreated while this launch was starting")
    k3s.confirm_retention(spec.workspace_id, config.box.k3s)


BOX_HELPER = ["/usr/bin/python3", "-I", "-S", str(CONTAINER_LAUNCHER)]


def helper(container=None):
    """Keep launcher imports independent of the workspace and the previous tmux client."""
    if container is None:
        container = inside_box() and KEEPER_PATH.is_file()
    if container:
        return BOX_HELPER
    return [sys.executable, "-B", "-I", "-S", str(HOST_LAUNCHER)]


def helper_arguments(command, *, container):
    """Recognize only the exact launcher prefix used to build this command."""
    prefix = helper(container)
    return command[len(prefix):] if command[:len(prefix)] == prefix else []


def inside_box() -> bool:
    """Podman marks every container it starts; agent-box runs in one only as a nested launch."""
    return Path("/run/.containerenv").is_file()


#: Host-side capabilities a box started inside a workspace box does without.
NESTED_WITHHELD = {
    "k3s": "box.k3s is on, but a box started inside a workspace box gets no cluster of its own; "
           "the outer box has it",
    "links": "box.links is on, but a box started inside a workspace box gets no host link broker; "
             "its links are only displayed",
}


def withhold_from_nested_box(config: Config) -> list[str]:
    """A box started inside a workspace box gets no k3s cluster and no link broker.

    The session snapshot carries the outer box's settings, but both live on
    the host. A sidecar cannot start in nested Podman (crun may not mount
    sysfs there), and a cluster inside the box was rejected when k3s was
    designed; sharing the outer one would need pasta, which the image lacks.
    A nested broker would run inside the outer box, with no host desktop, and
    its callback listeners would sit on the outer box's loopback, not the
    workstation's. Turned off in the snapshot layer and in the inherited box
    policy too, which the snapshot carries and a nested session reapplies.
    """
    if not inside_box():
        return []
    warnings = [message for name, message in NESTED_WITHHELD.items() if getattr(config.box, name).enabled]
    withhold_box_features(config, NESTED_WITHHELD)
    return warnings


def withhold_box_features(config, names):
    # Every layer, even where a project switched one off: the snapshot
    # renders from the layer beneath the project, and replays the session's
    # launch flags over the box policy.
    for layer in (config, getattr(config, "_project_base", config)):
        policy = getattr(layer, "_box_policy", None)
        for name in names:
            setattr(layer.box, name, replace(getattr(layer.box, name), enabled=False))
            if policy is not None:
                policy["box"][name]["enabled"] = False
            if getattr(layer, "_launch", {}).get(name):
                layer._launch[name] = False


def nested_launch_options(options):
    """Host-only capabilities are withheld before nested box admission.

    Turned off before a running nested box is admitted, whose policy already
    records these capabilities off and would otherwise refuse the flag as a conflict.
    """
    withheld = [name for name in NESTED_WITHHELD if options.overrides.get(name)] if inside_box() else []
    if not withheld:
        return options, []
    return (replace(options, overrides={**options.overrides, **dict.fromkeys(withheld, False)}),
            [NESTED_WITHHELD[name] for name in withheld])


def k3s_warnings(config: Config) -> list[str]:
    if config.box.k3s.enabled and not config.box.tools.groups["kubernetes"]:
        return ["box.k3s is on but the kubernetes tool group is off: the box has no kubectl or helm"]
    return []


def tool_warnings(config: Config) -> list[str]:
    """Forwarded configuration whose tool group is off; one built but missing is the image drift warning's.

    The menu ticks the group when forwarding is turned on, so this is what
    ``config set`` or a one-session flag left behind.
    """
    return [f"{needer} need the {group} tool group, which is off: turn it on in agent-box config "
            f"(Workspace box > Image tools) and run 'agent-box build'"
            for group, needer in config.credentials.needed_tools().items() if not config.box.tools.groups[group]]


def claude_telegram_mask(home: Path) -> str | None:
    directory = home / "channels/telegram"
    if directory.is_dir():
        if ":" in str(directory):
            raise AgentBoxError("Claude Telegram credential path cannot be masked because it contains ':'")
        # Podman masks an existing directory with a read-only tmpfs without
        # creating a mount point in the writable Claude home.
        return f"--security-opt=mask={directory}"
    return None


def container_lifetime_args(
    workspace: Workspace, extra_mounts: list[MountSpec], script_dir: Path,
    config: Config | None = None,
    runtime_state: WorkspaceRuntimeState | None = None, kvm: bool = True, *, binds=None,
) -> list[str]:
    """Container-level arguments shared by workspace creation and legacy argv tests.

    ``HOST_HOME`` is the passwd-derived home (``paths.passwd_home``), the
    same value ``agent_box.identity`` builds the image's user with and the
    same value ``build_mounts`` binds host state from. ``$HOME`` is never
    consulted, so a poisoned ``$HOME`` cannot move the container's home,
    PATH, or any bind mount.
    """
    config = effective_config(runtime_config_base()) if config is None else config
    runtime_state = runtime_state or legacy_runtime_state(workspace)
    if binds is None:
        binds = workspace_binds(workspace, extra_mounts, script_dir, config, runtime_state)
    pulse = PULSE_DIR / "native"
    audio_env = [f"--env=PULSE_SERVER=unix:{pulse}"] if config.box.audio and PULSE_DIR in binds and pulse.is_socket() else []
    home = HOST_HOME
    args = [
        # Otherwise Podman pins the creator's proxy credentials and bypass
        # list in the environment of every later exec, even after opt-out.
        "--http-proxy=false",
        "--userns=keep-id", *kvm_args(config, kvm), *audio_env,
        "--cap-drop=all", "--security-opt=no-new-privileges", "--hostname=agent-box", "--tz=local",
        *nested_podman_args(config, workspace),
        f"--env=HOME={home}",
        f"--env=PATH={CONTAINER_RUNTIME_PATH}",
        f"--env=CODEX_HOME={CODEX_HOME}",
        # A whole-home mount may expose host ~/.gitconfig. Pin the private
        # standard XDG snapshot for both Git reads and atomic global writes.
        f"--env=GIT_CONFIG_GLOBAL={box_global_git_config()}",
        f"--env=XDG_CACHE_HOME={XDG_CACHE_HOME}",
        f"--env=UV_CACHE_DIR={XDG_CACHE_HOME}/uv",
        f"--env=MISE_DATA_DIR={home}/.local/share/mise",
        "--env=DISABLE_AUTOUPDATER=1",
        *mount_flags(binds),
        # The Vikunja server URL is not passed as an environment variable: it
        # is rendered into the credential directory mounted just above, so
        # the address and the token have one source instead of two that can
        # disagree. Only the host mapping is structural, because it is a
        # container-creation flag rather than file content.
        *tracker_host_args(config),
        *k3s_box_args(config, workspace, runtime_state),
    ]
    if mask := claude_telegram_mask(CLAUDE_HOME):
        args.append(mask)
    if not config.box.persistent_cache and kubeconfigs.mounts(config, runtime_state.root.name):
        # A writable child keeps kubectl's default cache usable without allowing
        # edits to forwarded credentials or retaining disposable downloads.
        # Podman refuses tmpfs uid=/gid= options; U chowns it to the box user.
        args.append(f"--tmpfs={kubeconfigs.KUBECONFIG_DIR / 'cache'}:rw,mode=0700,U")
    if config.box.links.enabled:
        link_state = runtime_state or legacy_runtime_state(workspace)
        policy = hashlib.sha256(json.dumps(config.box.links.to_dict(), sort_keys=True).encode()).hexdigest()[:16]
        args += [f"--env={links.SOCKET_ENV}={links.endpoint(link_state.root.name)}",
                 f"--env=AGENT_BOX_LINKS_POLICY={policy}"]
    # A host that relocates Claude Code's config directory must have the
    # container agree: CLAUDE_HOME is already bind-mounted at its host path,
    # but `claude` inside the container would still look in $HOME/.claude
    # without this. Forwarded as the resolved value (not the raw variable) so
    # a tilde or relative setting means the same thing on both sides.
    if os.environ.get("CLAUDE_CONFIG_DIR", "").strip():
        args.append(f"--env=CLAUDE_CONFIG_DIR={CLAUDE_HOME}")
    if AGENTS_DIR != DEFAULT_AGENTS_DIR and AGENTS_DIR.is_dir():
        args.append(f"--env=AGENT_BOX_AGENTS_DIR={AGENTS_DIR.absolute()}")
    return args


def base_podman_args(
    workspace: Workspace, extra_mounts: list[MountSpec], script_dir: Path,
    config: Config | None = None, *, agent: str | None = None,
) -> list[str]:
    """Legacy disposable-run argv builder retained for compatibility tests.

    New launches use :func:`ensure_workspace_container` and ``podman exec``.
    Keeping this helper preserves a single source for visibility/hardening and
    avoids changing callers that only inspect the old command construction.
    """
    config = effective_config(runtime_config_base()) if config is None else config
    runtime_state = legacy_runtime_state(workspace)
    binds = workspace_binds(workspace, extra_mounts, script_dir, config,
                            check_mcode=mcode_runtime_admitted(config, agent), check_agy=agy_runtime_admitted(config, agent))
    protect_mounts(binds)
    prepare_container_lifetime_state(
        config, runtime_state=runtime_state,
        workflow_seed=box_workflow_seed(binds, workspace, config),
    )
    args = ["run", "--rm", "--interactive", f"--workdir={workspace.container_cwd}"]
    args += container_lifetime_args(
        workspace, extra_mounts, script_dir, config, binds=binds,
    )
    return args


def container_argv(
    workspace: Workspace, extra_mounts: list[MountSpec], script_dir: Path,
    command: list[str], config: Config | None = None, extra_env: list[str] | None = None,
) -> list[str]:
    """Full ``["podman", ...]`` argv for one disposable container run."""
    config = effective_config(runtime_config_base()) if config is None else config
    agent = Path(command[0]).name if command else None
    args = base_podman_args(workspace, extra_mounts, script_dir, config, agent=agent)
    args += github_env(config)
    args += provider_env(config, agent or "")
    args += [f"--env={pair}" for pair in (extra_env or [])
             if pair.partition("=")[0] not in notify_module.PRIVATE_KEYS]
    if sys.stdin.isatty() and sys.stdout.isatty():
        args.append("--tty")
    return ["podman", *args, IMAGE, *command]


# -- workspace container lifecycle -----------------------------------------

def workspace_identity(workspace: Workspace) -> str:
    """Stable opaque identity for a resolved workspace root."""
    return hashlib.sha256(os.fsencode(workspace.host_root.resolve())).hexdigest()[:16]


def workspace_container_name(workspace: Workspace) -> str:
    """A readable, Podman-safe name that cannot collide on a basename alone."""
    readable = re.sub(r"[^a-z0-9_.-]+", "-", workspace.host_root.name.lower()).strip(".-")
    readable = readable or "workspace"
    return f"agent-box-{readable[:36]}-{workspace_identity(workspace)}"


@dataclass(frozen=True)
class WorkspaceContainerSpec:
    name: str
    workspace_id: str
    base_config_hash: str
    extra_mounts_hash: str
    mounts_explicit: bool
    create_argv: list[str]
    creation_config: Config = field(repr=False, compare=False)
    runtime_state: WorkspaceRuntimeState
    policy_id: str = field(default_factory=lambda: uuid.uuid4().hex)
    admitted_id: str = ""
    image: str = ""
    workspace_path: str = ""
    browser_mounts: list[MountSpec] = field(default_factory=list)
    binds: dict = field(default_factory=dict, repr=False)
    workflow_seed: Path | None = None
    recovery_config_hash: str = ""
    cluster_start: k3s.PreparedCluster | None = field(default=None, repr=False, compare=False)
    joined_cluster: tuple[str, str, int] | None = None
    check_mcode: bool = False
    check_agy: bool = False
    setup_agy: bool = False
    requires_agy_profile: bool = False
    agy_conversation: bool = False
    profile_env: dict[str, str] = field(default_factory=dict, repr=False)
    mount_inspection: dict = field(default_factory=dict, repr=False, compare=False)

    @property
    def freehand_state(self):
        return freehand.has_state(self.binds)


def explicit_mounts_hash(mounts):
    return hashlib.sha256(json.dumps([
        (str(mount.path), mount.read_only) for mount in plan_mounts(mounts)
    ], separators=(",", ":")).encode()).hexdigest()[:16]


def workspace_container_spec(
    workspace: Workspace, extra_mounts: list[MountSpec], script_dir: Path, config: Config,
    kvm: bool = True, *, image: str = "", scoped_handoffs=True, binds=None,
    cluster_start: k3s.PreparedCluster | None = None, check_mcode: bool | None = None, check_agy: bool | None = None,
) -> WorkspaceContainerSpec:
    """Plan the immutable box and carry the current launch's mount admission policy."""
    image = image or IMAGE
    runtime_state = workspace_runtime_state(workspace)
    if check_mcode is None:
        check_mcode = mcode_runtime_admitted(config)
    if check_agy is None:
        check_agy = agy_runtime_admitted(config)
    if binds is None:
        binds = workspace_binds(workspace, extra_mounts, script_dir, config, runtime_state,
                                check_mcode=check_mcode, check_agy=check_agy)
    lifetime = container_lifetime_args(
        workspace, extra_mounts, script_dir, config, runtime_state=runtime_state, kvm=kvm, binds=binds,
    )
    base_lifetime = container_lifetime_args(
        workspace, [], script_dir, config, runtime_state=runtime_state, kvm=kvm,
    )
    extra_mounts_hash = explicit_mounts_hash(extra_mounts)
    # Extra binds are the only structural setting that an omitted later
    # --mount may deliberately inherit. Derive the base identity from an
    # independently rendered no-extra box rather than subtracting flags from
    # the flattened argv: an explicit parent mount can subsume the project
    # mount during Podman mount planning.
    base_structural = {
        "schema": WORKSPACE_CONTAINER_SCHEMA,
        "workspace": str(workspace.host_root.resolve()),
        "image": image,
        "args": base_lifetime,
    }

    def fingerprint(shape):
        encoded = json.dumps(shape, separators=(",", ":"), sort_keys=True).encode()
        return hashlib.sha256(encoded).hexdigest()[:16]

    base_config_hash = fingerprint(base_structural)
    recovery_config_hash = base_config_hash
    if config.box.k3s.enabled:
        # A newly created sidecar can get a different local API port. Keep
        # the configured network forwards, publications and other box args.
        stable_args = [arg for arg in base_lifetime if not arg.startswith("--network=")]
        stable_args.extend(arg for arg in network_arguments(config) if arg.startswith("--network="))
        recovery_config_hash = fingerprint({**base_structural, "args": stable_args})
    name = workspace_container_name(workspace)
    policy_id = uuid.uuid4().hex
    labels = [
        f"--label={WORKSPACE_CONTAINER_LABEL}=true",
        f"--label={WORKSPACE_RUNTIME_LABEL}={runtime_bundle.identity(script_dir)}",
        f"--label={WORKSPACE_CONTAINER_WORKSPACE_LABEL}={workspace_identity(workspace)}",
        f"--label={WORKSPACE_PATH_LABEL}={workspace.host_root.resolve()}",
        f"--label={WORKSPACE_CONTAINER_SCHEMA_LABEL}={WORKSPACE_CONTAINER_SCHEMA}",
        f"--label={WORKSPACE_CONTAINER_K3S_LABEL}={str(config.box.k3s.enabled).lower()}",
        f"--label={WORKSPACE_CONTAINER_BASE_CONFIG_LABEL}={base_config_hash}",
        f"--label={WORKSPACE_CONTAINER_RECOVERY_CONFIG_LABEL}={recovery_config_hash}",
        f"--label={WORKSPACE_CONTAINER_EXTRA_MOUNTS_LABEL}={extra_mounts_hash}",
        f"--label={WORKSPACE_CONTAINER_POLICY_LABEL}={policy_id}",
    ]
    return WorkspaceContainerSpec(
        name=name,
        cluster_start=cluster_start,
        workspace_id=workspace_identity(workspace),
        base_config_hash=base_config_hash,
        extra_mounts_hash=extra_mounts_hash,
        mounts_explicit=bool(extra_mounts),
        browser_mounts=plan_mounts(extra_mounts),
        binds=binds,
        check_mcode=check_mcode,
        check_agy=check_agy,
        workflow_seed=box_workflow_seed(binds, workspace, config, scoped_handoffs=scoped_handoffs),
        create_argv=[
            "podman", "create", "--name", name, "--rm", "--init", "--pull=never", *labels, *lifetime,
            image, "bash", str(KEEPER_PATH), str(workspace_lock_path(workspace)),
        ],
        creation_config=config,
        runtime_state=runtime_state,
        policy_id=policy_id,
        image=image,
        workspace_path=str(workspace.host_root.resolve()),
        recovery_config_hash=recovery_config_hash,
    )


def workspace_transition_lock(workspace: Workspace):
    return workspace_transition_at(workspace_runtime_state(workspace).root)


@contextmanager
def workspace_transition_at(root: Path):
    """Serialize host resource changes across profiles and keep the box's keeper excluded."""
    from .paths import shared_workspace_lock_path
    with host_coordination_lock(shared_workspace_lock_path(root.name)), transition_lock_at(root / WORKSPACE_LOCK_FILE):
        yield


@contextmanager
def host_coordination_lock(lock_path: Path, *, shared: bool = False, timeout=None):
    """Open the user-wide locks in a verified private directory on the runtime filesystem."""
    directory = lock_path.parent
    try:
        directory.mkdir(mode=0o700, exist_ok=True)
        descriptor = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    except OSError as exc:
        raise AgentBoxError(f"could not open host lock directory {directory}: {exc}") from exc
    try:
        info = os.fstat(descriptor)
        if info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) != 0o700:
            raise AgentBoxError(f"unsafe host lock directory: {directory}")
        with transition_lock_at(lock_path, shared=shared, timeout=timeout, directory_fd=descriptor):
            yield
    finally:
        os.close(descriptor)


@contextmanager
def transition_lock_at(lock_path: Path, *, shared: bool = False, timeout=None, directory_fd=None):
    """The transition lock by its file, for a workspace known only by its id."""
    flags = os.O_CREAT | os.O_RDWR
    if directory_fd is None:
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(lock_path, flags, 0o600)
    else:
        try:
            fd = os.open(lock_path.name, flags | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600, dir_fd=directory_fd)
        except OSError as exc:
            raise AgentBoxError(f"could not open host lock {lock_path}: {exc}") from exc
    try:
        if directory_fd is not None:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_nlink != 1:
                raise AgentBoxError(f"unsafe host lock file: {lock_path}")
        mode = fcntl.LOCK_SH if shared else fcntl.LOCK_EX
        if timeout is None:
            fcntl.flock(fd, mode)
        else:
            deadline = time.monotonic() + timeout
            while True:
                try:
                    fcntl.flock(fd, mode | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    if time.monotonic() >= deadline:
                        raise TimeoutError(f"timed out waiting for {lock_path}") from None
                    time.sleep(0.05)
        try:
            yield
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        os.close(fd)


def mount_admission_lock(*, shared=True, timeout=None):
    from .paths import mount_admission_lock_path
    return host_coordination_lock(mount_admission_lock_path(), shared=shared, timeout=timeout)


@contextmanager
def keep_mount_reservations(read_sources):
    """Keep existing writable-mount exclusions alive for an operation after revocation."""
    from .paths import HOST_LOCK_ROOT
    with ExitStack() as held:
        with mount_admission_lock(shared=False, timeout=5):
            sources = sorted(set(map(str, read_sources())))
            if sources:
                fd, name = tempfile.mkstemp(prefix=".mount-reservation-", dir=HOST_LOCK_ROOT)
                staged = Path(name)
                reservation = staged.with_name(staged.name[1:])
                file = held.enter_context(os.fdopen(fd, "w"))
                held.callback(staged.unlink, missing_ok=True)
                fcntl.flock(file, fcntl.LOCK_EX)
                json.dump(sources, file)
                file.flush()
                os.replace(staged, reservation)
                held.callback(reservation.unlink, missing_ok=True)
        yield


def read_mount_reservation(stream):
    values = json.loads(stream.read() or b"[]")
    if not isinstance(values, list) or not all(
            isinstance(value, str) and "\0" not in value and Path(value).is_absolute() for value in values):
        raise ValueError("invalid dependency list")
    return map(Path, values)


def active_mount_reservations(*, prune=True):
    from .paths import HOST_LOCK_ROOT
    for path in HOST_LOCK_ROOT.glob("mount-reservation-*"):
        try:
            fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
            with os.fdopen(fd, "rb") as stream:
                if not stat.S_ISREG(os.fstat(fd).st_mode):
                    raise ValueError("expected a regular reservation file")
                try:
                    fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
                except BlockingIOError:
                    yield from read_mount_reservation(stream)
                else:
                    # A killed owner cannot remove its file, but no longer holds its lock.
                    if prune:
                        path.unlink(missing_ok=True)
        except FileNotFoundError:
            continue
        except (OSError, ValueError) as exc:
            raise AgentBoxError(f"could not verify mount reservation {path}: {exc}") from exc


def _mount_boundary_policy(*, prune=True):
    from .paths import HOST_LOCK_ROOT, HOST_PRIVATE_STATE_ROOT
    sources, destinations = herdr.host_mount_boundaries()
    reservations = dict(herdr.recovery_reservations())
    return (
        sources.union((
            HOST_LOCK_ROOT, HOST_PRIVATE_STATE_ROOT, paths.CONFIG_FILE, CONFIG_ROOT / "config.json",
            CONFIG_ROOT / "projects",
            NOTIFY_CREDENTIALS, paths.DEFAULT_HOST_CONFIG_FILE, paths.DEFAULT_HOST_CONFIG_FILE.parent / "projects",
        )),
        destinations,
        reservations,
        (*reservations, *active_mount_reservations(prune=prune)),
    )


def protect_mounts(binds, *, notify_workspace_source=None, freehand_state=False):
    freehand.check_state_mounts(binds, allow_home=freehand_state)
    protected, destinations, reservations, writable = _mount_boundary_policy()
    try:
        check_mount_boundaries(
            binds,
            protected_sources=protected,
            reserved_destinations=destinations,
            protected_writable_sources=writable,
            notify_workspace_source=notify_workspace_source,
        )
    except RecoveryOverlap as exc:
        raise AgentBoxError(f"{exc}. {herdr.reservation_hint(reservations, exc.dependency)}") from exc
    except MountError as exc:
        raise AgentBoxError(str(exc)) from exc


def inspected_notify_workspace_source(container, binds):
    if str(paths.CONTAINER_NOTIFY_EVENTS) not in binds:
        return None
    labels = container.get("Config", {}).get("Labels") or {}
    workspace_id = labels.get(WORKSPACE_CONTAINER_WORKSPACE_LABEL, "")
    state = workspace_box_state(container)
    if (state and isinstance(workspace_id, str) and re.fullmatch(r"[0-9a-f]{16}", workspace_id)
            and _container_belongs_to_workspace(container, workspace_id)):
        return paths.workspace_notify_events_root(state, workspace_id)
    return None


def protect_container_mounts(container, *, check_mcode: bool = False, check_agy: bool = False):
    config = container.get("Config", {})
    home = CLAUDE_HOME
    if environment := config.get("Env"):
        home = next((Path(item.partition("=")[2]) for item in environment
                     if item.startswith("CLAUDE_CONFIG_DIR=")), DEFAULT_CLAUDE_HOME)
    mask = claude_telegram_mask(home)
    if mask and mask not in (config.get("CreateCommand") or ()):
        raise AgentBoxError("running workspace box lacks the Claude Telegram credential mask; "
                            "end it with agent-box stop and rerun")
    binds = inspected_bind_mounts(container)
    if check_mcode:
        mcode.check_image_mounts(binds)
    if check_agy:
        agy.check_image_mounts(binds)
    protect_mounts(binds, notify_workspace_source=inspected_notify_workspace_source(container, binds),
                   freehand_state=True)


@contextmanager
def private_host_state(*, protected_writable_sources=()):
    """Keep a newly created host path outside existing and concurrent container binds."""
    from .paths import HOST_LOCK_ROOT, HOST_PRIVATE_STATE_ROOT
    executable = host_podman.mount_inspector()
    if not executable:
        # A launch from another shell may still have a live writable mount.
        raise AgentBoxError("could not verify existing container mounts: Podman is unavailable")
    with mount_admission_lock(shared=False, timeout=5):
        deadline = time.monotonic() + 5
        mounts = []
        try:
            names = [name for label in (WORKSPACE_CONTAINER_LABEL, browser.LABEL)
                     for name in managed_container_names(label=label, strict=True, executable=executable,
                                                         local=True,
                                                         timeout=max(0, deadline - time.monotonic()))]
            if names:
                result = subprocess.run([executable, "--remote=false", "container", "inspect", *names],
                                        capture_output=True, text=True, env=host_podman.local_environment(),
                                        timeout=max(0, deadline - time.monotonic()))
                if result.returncode:
                    raise AgentBoxError(f"could not verify existing container mounts: {result.stderr.strip()}")
                containers = json.loads(result.stdout)
                if not isinstance(containers, list) or len(containers) != len(names):
                    raise AgentBoxError("could not verify existing container mounts: unexpected response from Podman")
                for name, current in zip(names, containers):
                    try:
                        binds = inspected_bind_mounts(current)
                        check_mount_boundaries(binds,
                                               protected_sources=(HOST_LOCK_ROOT, HOST_PRIVATE_STATE_ROOT),
                                               reserved_destinations=(),
                                               protected_writable_sources=protected_writable_sources,
                                               notify_workspace_source=inspected_notify_workspace_source(current, binds))
                    except MountError as exc:
                        raise AgentBoxError(f"container {name}: {exc}") from exc
                    mounts.extend(current.get("Mounts", []))
        except subprocess.TimeoutExpired as exc:
            raise AgentBoxError("timed out checking existing container mounts") from exc
        except (ValueError, AttributeError, TypeError) as exc:
            raise AgentBoxError("could not verify existing container mounts: invalid response from Podman") from exc
        yield mounts


WORKSPACE_LOCK_FILE = "lifecycle.lock"


def workspace_lock_path(workspace: Workspace) -> Path:
    return workspace_runtime_state(workspace).root / WORKSPACE_LOCK_FILE


def workspace_box_state(container):
    if not container:
        return None
    command = container.get("Config", {}).get("CreateCommand")
    if (not isinstance(command, list) or len(command) < 2 or command[-2] != str(KEEPER_PATH)
            or any(not isinstance(arg, str) or "\0" in arg for arg in command)):
        return None
    lock = Path(command[-1])
    if not lock.is_absolute() or lock.name != WORKSPACE_LOCK_FILE or len(lock.parents) < 4:
        return None
    if lock.parent.parent.name == "workspaces" and lock.parents[2].name == "runtime":
        try:
            return lock.parents[3].resolve()
        except (OSError, RuntimeError, ValueError):
            return None
    return None


def require_workspace_state(container):
    """The box's keeper and host commands must share the same lifecycle state."""
    state = workspace_box_state(container)
    if state is not None and state != STATE_ROOT.resolve():
        raise AgentBoxError("this workspace box belongs to another state profile; rerun with "
                            f"AGENT_BOX_STATE_DIR={shlex.quote(str(state))}")


def workspace_box_recreatable(box):
    """A failed start may leave a box that cannot use its sidecars yet."""
    return box is None or box.get("State", {}).get("Status") in {"exited", "stopped", "created", "initialized"}


def require_workspace_launchable(box):
    if not workspace_box_recreatable(box):
        state = host_podman.settled_status(box, "workspace box")
        if state == "running":
            return
        # Pausing is someone's deliberate act: unpausing would resume their sessions.
        if state == "paused":
            raise AgentBoxError(f"workspace box is paused; run 'podman unpause {box.get('Name', 'NAME')}' and retry")
        raise AgentBoxError(f"workspace box is {state or 'in an unknown state'}; resume it or wait before retrying")


def workspace_box_policy(spec: WorkspaceContainerSpec) -> dict:
    """Persist only shared choices, never an agent's workflow or credential values."""
    config = spec.creation_config
    groups = image_tool_groups(spec.image or None)
    tools = config.box.tools.to_dict() if groups is None else {
        name: name in groups for name in config.box.tools.groups
    }
    tools["podman"] = tools["podman"] and "--device=/dev/net/tun" in spec.create_argv
    source, destination, read_only = tracker_mounts(config, spec.runtime_state)[0]
    policy = {
        "format_version": migrations.BOX_POLICY.version,
        "policy_id": spec.policy_id,
        "box": {"tools": tools, "k3s": config.box.k3s.to_dict(),
                "network": config.box.network.to_dict(),
                # Whichever session leaves last deletes or keeps the data by this.
                "podman": config.box.podman.to_dict(),
                "persistent_cache": config.box.persistent_cache,
                "audio": any(arg.startswith("--env=PULSE_SERVER=") for arg in spec.create_argv),
                "links": config.box.links.to_dict()},
        "credentials": {"git": config.credentials.git.to_dict(),
                        "github": {"config": config.credentials.github.config},
                        "gitlab": config.credentials.gitlab.to_dict(),
                        "registries": config.credentials.registries.to_dict(),
                        "kubernetes": config.credentials.kubernetes.to_dict(),
                        "cloud": config.credentials.cloud.to_dict()},
        "workflow_mount": config.tracker.enabled or config.workflow.enabled,
        "agy_mount": paths.CONTAINER_AGY_ROOT in spec.binds,
        "session_mount": [str(source), str(destination), read_only],
        "browser_mounts": [[str(m.path), m.read_only] for m in spec.browser_mounts],
    }
    if missing := getattr(config, "_missing_snapshots", ()):
        policy["missing_snapshots"] = missing
        for key in CREDENTIAL_SNAPSHOTS.keys() & missing:
            section, setting = CREDENTIAL_SNAPSHOTS[key]
            policy["credentials"][section][setting] = False
    return policy


def workspace_access_hash(policy):
    """Bind shared access to Podman because the box can edit its copy of the policy."""
    box = policy["box"]
    access = [policy["credentials"], policy.get("missing_snapshots", []),
              box["k3s"], box["links"], box["network"]["mode"]]
    return hashlib.sha256(json.dumps(access, sort_keys=True).encode()).hexdigest()


def verified_workspace_policy(root: Path, labels: dict) -> dict:
    policy_id = labels.get(WORKSPACE_CONTAINER_POLICY_LABEL, "")
    if (labels.get(WORKSPACE_CONTAINER_SCHEMA_LABEL) != WORKSPACE_CONTAINER_SCHEMA
            or not re.fullmatch(r"[0-9a-f]{32}", policy_id)):
        raise AgentBoxError("running workspace box has no current creation policy; end it with agent-box stop and rerun")
    policy = read_box_policy(root, policy_id)
    if labels.get(WORKSPACE_CONTAINER_ACCESS_LABEL) != workspace_access_hash(policy):
        raise AgentBoxError("workspace access differs from its creation policy; end it with agent-box stop and rerun")
    return policy


def joined_cluster_endpoint(workspace_id: str) -> tuple[str, str, int]:
    """Recheck both the sidecar start and its port without renewing a running box's policy."""
    instance = k3s.running_instance(workspace_id)
    if not instance:
        raise AgentBoxError("running workspace box's k3s sidecar is unavailable; end it with agent-box stop and rerun")
    return (*instance, int(k3s.api_port(workspace_id)))


def _credential_selection(section, selection):
    """Compare what a refresh forwards without changing the saved or rendered order."""
    if not selection.active:
        return None
    if section == "registries":
        return set(map(registries.registry_host, selection.hosts)), set(selection.helm_repositories)
    if section == "kubernetes":
        return set(selection.files)
    # yc uses the first available profile when the host's current one isn't forwarded.
    return selection.yc, set(selection.aws)


def existing_workspace_spec(workspace: Workspace, options: LaunchOptions, package: Path = PACKAGE_ROOT, *,
                            plain_launch=False) -> WorkspaceContainerSpec | None:
    """Read a live box under the keeper lock; recheck its ID when admitting exec."""
    name = workspace_container_name(workspace)
    state = workspace_runtime_state(workspace)
    with workspace_transition_lock(workspace):
        current = inspect_workspace_container(name)
        if current is None:
            return None
        labels = current.get("Config", {}).get("Labels", {}) or {}
        owned = (labels.get(WORKSPACE_CONTAINER_LABEL) == "true"
                 and labels.get(WORKSPACE_CONTAINER_WORKSPACE_LABEL) == workspace_identity(workspace))
        if not owned:
            raise AgentBoxError("workspace container name is occupied by a foreign container; resolve the name collision first")
        require_workspace_state(current)
        current = _wait_for_exiting_keeper(name, current)
        require_workspace_launchable(current)
        if workspace_box_recreatable(current):
            return None
        if labels.get(WORKSPACE_RUNTIME_LABEL) != runtime_bundle.identity(package):
            raise AgentBoxError("running workspace box uses a different agent-box runtime; end it with agent-box stop and rerun")
        try:
            policy = verified_workspace_policy(state.root, labels)
            shared = apply_box_policy(Config(), policy)
            source, destination, read_only = policy["session_mount"]
            if not isinstance(source, str) or not isinstance(destination, str) or not isinstance(read_only, bool):
                raise ValueError()
        except (OSError, ValueError, TypeError, KeyError, AttributeError):
            raise AgentBoxError("cannot read the running workspace box's creation policy; end it with agent-box stop and rerun") from None
        groups = image_tool_groups(current["Image"])
        if groups is not None:
            policy["box"]["tools"] = {name: name in groups for name in shared.box.tools.groups}
            # Rootless Podman may omit --device bindings from HostConfig.Devices.
            # Its recorded creation command still identifies the device agent-box requested.
            create_command = current.get("Config", {}).get("CreateCommand") or ()
            tun_configured = "--device=/dev/net/tun" in create_command or any(
                device.get("PathOnHost") == "/dev/net/tun"
                for device in current.get("HostConfig", {}).get("Devices", []) or []
            )
            policy["box"]["tools"]["podman"] = "podman" in groups and tun_configured
            apply_box_policy(shared, policy)
        if not any(item.get("Source") == source and item.get("Destination") == destination
                   for item in current.get("Mounts", [])):
            raise AgentBoxError("running workspace box lacks its session snapshot mount; end it with agent-box stop and rerun")
        saved = effective_config(runtime_config_base())
        desired_network = requested_network(shared.box.network, options)
        authorized_network = requested_network(saved.box.network, options)
        try:
            desired = networking.identity(desired_network)
            running = networking.identity(shared.box.network)
            authorized = networking.identity(authorized_network)
            if shared.box.k3s.enabled:
                published, wanted = (set(networking.ports(item.box.k3s.ports)) for item in (shared, saved))
                # Like box ports: only access the settings no longer allow stops the join.
                if any(not ipaddress.ip_address(port.address).is_loopback for port in published - wanted):
                    raise AgentBoxError("the running workspace publishes k3s ports the settings no longer allow; "
                                        "end it with agent-box stop and rerun")
                if published != wanted:
                    warn("the running workspace keeps its k3s published ports; "
                         "agent-box stop applies the saved ones on the next launch")
        except ValueError as exc:
            raise AgentBoxError(f"invalid workspace network policy: {exc}") from None
        if options.network is None and running[0] == "host" and authorized[0] != "host":
            raise AgentBoxError("The running workspace uses host network access. Pass --network host to authorize "
                                "that access or end it with agent-box stop and start an isolated box")
        if options.host_ports is None and set(running[2]) - set(authorized[2]):
            raise AgentBoxError("The running workspace forwards host services. Repeat its --host-port options "
                                "or end it with agent-box stop before changing access")
        if options.publish is None and any(not ipaddress.ip_address(port.address).is_loopback
                                           for port in set(running[1]) - set(authorized[1])):
            raise AgentBoxError("The running workspace publishes ports beyond localhost. Repeat its --publish "
                                "options or end it with agent-box stop before changing access")
        cluster = joined_cluster_endpoint(workspace_identity(workspace)) if shared.box.k3s.enabled else None
        api_port = cluster[2] if cluster else None
        problem = networking.inspection_problem(shared.box.network, current, api_port)
        if problem:
            raise AgentBoxError(f"running workspace network: {problem}; end it with agent-box stop and rerun")
        shared_flags = {"k3s": shared.box.k3s.enabled, "links": shared.box.links.enabled}
        for key, (section, setting) in CREDENTIAL_SNAPSHOTS.items():
            shared_flags[key] = getattr(getattr(shared.credentials, section), setting)
        for key, value in options.overrides.items():
            if key in CREDENTIAL_SELECTIONS:
                section = CREDENTIAL_SELECTIONS[key]
                actual = getattr(shared.credentials, section)
                requested = replace(getattr(saved.credentials, section), enabled=value)
                if _credential_selection(section, requested) == _credential_selection(section, actual):
                    continue
            elif key not in shared_flags or value == shared_flags[key]:
                continue
            elif value and key in CREDENTIAL_SNAPSHOTS and key in policy.get("missing_snapshots", ()):
                warn(f"This box has no forwarded {key.removesuffix('-config')} configuration. "
                     f"Check the host configuration, run agent-box stop and relaunch with --{key}")
                continue
            elif value and key == "links":
                warn("This box has no host link forwarding. Open displayed links manually, or run agent-box stop "
                     "and relaunch with --links")
                continue
            flag = f"--{key}" if value else f"--no-{key}"
            raise AgentBoxError(f"{flag} conflicts with the running workspace box's shared {key} access; "
                                "end it with agent-box stop and rerun with that option")
        if not options.kvm and any(device.get("PathOnHost") == "/dev/kvm"
                                   for device in current.get("HostConfig", {}).get("Devices", []) or []):
            raise AgentBoxError("--no-kvm conflicts with the running workspace box's /dev/kvm device; "
                                "end it with agent-box stop and rerun with --no-kvm")
        if options.mounts:
            from .mounts import parse_mount_arg
            requested = plan_mounts([parse_mount_arg(mount) for mount in options.mounts])
            for mount in requested:
                covering = [item for item in current.get("Mounts", [])
                            if mount.path.is_relative_to(Path(item["Destination"]))]
                actual = max(covering, key=lambda item: len(Path(item["Destination"]).parts), default=None)
                if (actual is None or bool(actual.get("RW")) == mount.read_only
                        or Path(actual["Source"]) / mount.path.relative_to(actual["Destination"]) != mount.path):
                    access = "read-only" if mount.read_only else "writable"
                    current_access = ("absent" if actual is None else "writable" if actual.get("RW") else "read-only")
                    raise AgentBoxError(f"--mount {mount.path} requests a {access} bind; the running workspace's "
                                        f"covering mount is {current_access} or has a different source. "
                                        "End it with agent-box stop and rerun with the requested mount")
        browser_mounts = verified_browser_mounts(policy, current)
        if desired != running:
            publish = "--publish" if options.publish else "--no-publish"
            forward = "--host-port" if options.host_ports else "--no-host-ports"
            conflicts = [label for label, wanted, actual in zip(("--network", publish, forward), desired, running)
                         if wanted != actual]
            # Omitting a request for broader access may safely join the more
            # isolated box. Never suggest dropping an isolation requirement.
            retry = (" Run plain agent-box to join the existing box." if plain_launch
                     and [option.name for option in options.given()] == ["network"]
                     and running[0] == "default" and desired[0] == "host"
                     and saved.agents.default in {"claude", "codex"}
                     else "")
            raise AgentBoxError(f"{', '.join(conflicts)} conflicts with the running workspace network. "
                                "To change it, end the box with agent-box stop and rerun." + retry)
        spec = WorkspaceContainerSpec(
            name, workspace_identity(workspace), labels.get(WORKSPACE_CONTAINER_BASE_CONFIG_LABEL, ""),
            labels.get(WORKSPACE_CONTAINER_EXTRA_MOUNTS_LABEL, ""), bool(options.mounts), [], shared, state,
            policy["policy_id"], current["Id"], current["Image"],
            joined_cluster=cluster,
            recovery_config_hash=labels.get(WORKSPACE_CONTAINER_RECOVERY_CONFIG_LABEL, ""),
            browser_mounts=browser_mounts,
            profile_env=dict(item.split("=", 1) for item in current.get("Config", {}).get("Env") or ()
                             if item.startswith(("CODEX_HOME=", "CLAUDE_CONFIG_DIR="))),
            mount_inspection={"State": {"Pid": current["State"].get("Pid")}},
            binds={
                Path(m["Destination"]): (Path(m["Source"]) if m.get("Type") in {"bind", "volume"} and m.get("Source") else None,
                                         not m.get("RW")) for m in current.get("Mounts", []) if m.get("Destination")
            },
        )
        return spec


def verified_browser_mounts(policy, container):
    """Saved sharing choices need a matching actual bind before reaching the sibling."""
    selected = []
    for path, read_only in policy.get("browser_mounts", []):
        target = Path(path)
        if not target.is_absolute() or type(read_only) is not bool:
            raise AgentBoxError("invalid saved browser mount; stop and relaunch the workspace")
        selected.append(MountSpec(target, read_only))
    for mount in selected:
        target, read_only = mount.path, mount.read_only
        covering = [item for item in container.get("Mounts", [])
                    if target.is_relative_to(Path(item["Destination"]))]
        actual = max(covering, key=lambda item: len(Path(item["Destination"]).parts), default=None)
        if (actual is None or bool(actual.get("RW")) == read_only
                or Path(actual["Source"]) / target.relative_to(actual["Destination"]) != target):
            raise AgentBoxError("saved browser mounts differ from the workspace; stop and relaunch it")
    expected = container.get("Config", {}).get("Labels", {}).get(WORKSPACE_CONTAINER_EXTRA_MOUNTS_LABEL)
    if explicit_mounts_hash(selected) != expected:
        raise AgentBoxError("saved browser mounts differ from the explicit workspace mounts; stop and relaunch it")
    return selected


def workspace_container_exists(name: str) -> bool:
    """Return a definite Podman container-exists answer, or fail closed.

    ``podman container exists`` reserves exit status 1 for a missing
    container and 125 for a storage/runtime failure.  Only the former can
    authorize replacing this workspace's Git/GH bind-source roots.
    """
    command = ["podman", "container", "exists", name]
    try:
        result = subprocess.run(command, text=True, capture_output=True)
    except OSError as exc:
        raise AgentBoxError(
            f"could not determine workspace container state: {' '.join(command)} failed: {exc}"
        ) from exc
    if result.returncode == 0:
        return True
    if result.returncode == 1:
        return False
    detail = result.stderr.strip() or result.stdout.strip() or "no diagnostic from podman"
    raise AgentBoxError(
        f"could not determine workspace container state: {' '.join(command)} "
        f"failed with exit {result.returncode}: {detail}"
    )


def inspect_workspace_container(name: str) -> dict | None:
    """Inspect a box, returning ``None`` only after confirmed absence.

    An inspect can race a container's normal removal.  Rechecking explicit
    existence makes that race safe; every other inspect failure is ambiguous
    and therefore raises instead of looking like a missing container.
    """
    if not workspace_container_exists(name):
        return None
    command = ["podman", "container", "inspect", name]
    try:
        result = subprocess.run(command, text=True, capture_output=True)
    except OSError as exc:
        raise AgentBoxError(
            f"could not inspect workspace container: {' '.join(command)} failed: {exc}"
        ) from exc
    if result.returncode:
        # The keeper may have just exited and Podman may have removed the box
        # between the explicit exists and inspect calls.  Re-evaluate only
        # that narrow race; a still-existing box means inspect was ambiguous.
        if not workspace_container_exists(name):
            return None
        detail = result.stderr.strip() or result.stdout.strip() or "no diagnostic from podman"
        raise AgentBoxError(
            f"could not inspect workspace container: {' '.join(command)} "
            f"failed with exit {result.returncode}: {detail}"
        )
    try:
        payload = json.loads(result.stdout)
    except json.JSONDecodeError as exc:
        raise AgentBoxError("could not inspect workspace container: invalid JSON from podman") from exc
    if isinstance(payload, list) and payload and isinstance(payload[0], dict):
        return payload[0]
    raise AgentBoxError("could not inspect workspace container: unexpected response from podman")


def stop_workspace_browser(workspace_id: str) -> None:
    if re.fullmatch(r"[0-9a-f]{16}", workspace_id) and (workspace_state_root(workspace_id) / "browser").exists():
        browser.stop(workspace_id, "workspace")


def remove_workspace_container_then_confirm_absent(name: str, *, workspace_id=None, browser_errors=None) -> None:
    """Remove a stale box and establish that its bind mounts are no longer live."""
    try:
        stop_workspace_browser(workspace_id or name.rsplit("-", 1)[-1])
    except (AgentBoxError, OSError, subprocess.SubprocessError) as exc:
        # Only explicit stop can report a partial failure after independent cleanup.
        if browser_errors is None:
            raise
        browser_errors.append(str(exc))
    command = ["podman", "rm", "-f", name]
    try:
        result = subprocess.run(command, text=True, capture_output=True)
    except OSError as exc:
        raise AgentBoxError(f"could not remove workspace container: {' '.join(command)} failed: {exc}") from exc
    current = inspect_workspace_container(name)
    if current is None:
        return
    detail = (
        (result.stderr.strip() or result.stdout.strip() or "no diagnostic from podman")
        if result.returncode else "container still exists after removal"
    )
    raise AgentBoxError(f"could not remove workspace container: {' '.join(command)} failed: {detail}")


def _container_matches(container: dict, spec: WorkspaceContainerSpec) -> bool:
    return (_container_belongs_to_workspace(container, spec.workspace_id)
            and container["Config"]["Labels"].get(WORKSPACE_CONTAINER_BASE_CONFIG_LABEL) == spec.base_config_hash)


def _container_belongs_to_workspace(container: dict, workspace_id: str) -> bool:
    labels = container.get("Config", {}).get("Labels", {})
    return isinstance(labels, dict) and (
        labels.get(WORKSPACE_CONTAINER_LABEL) == "true"
        and labels.get(WORKSPACE_CONTAINER_WORKSPACE_LABEL) == workspace_id
        and labels.get(WORKSPACE_CONTAINER_SCHEMA_LABEL) == WORKSPACE_CONTAINER_SCHEMA
    )


def _container_is_managed_workspace(container: dict, spec: WorkspaceContainerSpec) -> bool:
    labels = container.get("Config", {}).get("Labels", {})
    return isinstance(labels, dict) and (
        labels.get(WORKSPACE_CONTAINER_LABEL) == "true"
        and labels.get(WORKSPACE_CONTAINER_WORKSPACE_LABEL) == spec.workspace_id
    )


def _container_mounts_match(container: dict, spec: WorkspaceContainerSpec) -> bool:
    labels = container.get("Config", {}).get("Labels", {})
    return isinstance(labels, dict) and labels.get(WORKSPACE_CONTAINER_EXTRA_MOUNTS_LABEL) == spec.extra_mounts_hash


def _confirm_creation_policy(container: dict, spec: WorkspaceContainerSpec) -> None:
    """Equal mounts cannot authorize refreshing another launch's credential selection."""
    if container.get("Config", {}).get("Labels", {}).get(WORKSPACE_CONTAINER_POLICY_LABEL) != spec.policy_id:
        raise LaunchRaced("a workspace box appeared while this launch was starting")


def ensure_workspace_container(spec: WorkspaceContainerSpec) -> None:
    """Create a workspace box or confirm the admitted box is still running."""
    current = inspect_workspace_container(spec.name)
    require_workspace_state(current)
    if current is not None:
        current = _wait_for_exiting_keeper(spec.name, current)
    require_workspace_launchable(current)
    if current and current.get("State", {}).get("Status") == "running":
        protect_container_mounts(current, check_mcode=spec.check_mcode, check_agy=spec.check_agy)
    if spec.admitted_id:
        if (current is None or current.get("Id") != spec.admitted_id
                or current.get("State", {}).get("Status") != "running"
                or not _container_belongs_to_workspace(current, spec.workspace_id)):
            raise LaunchRaced("the workspace box ended or changed while this launch was starting")
        return
    previous = None
    if current is None or current.get("State", {}).get("Status") != "running":
        previous = last_box_config(spec.runtime_state, spec.creation_config, require_readable=True)
    if current is not None:
        if not _container_belongs_to_workspace(current, spec.workspace_id):
            if (
                _container_is_managed_workspace(current, spec)
                and current.get("State", {}).get("Status") != "running"
            ):
                remove_workspace_container_then_confirm_absent(spec.name)
                current = None
            else:
                raise AgentBoxError("workspace container name is occupied by an incompatible container")
        if current is None:
            pass
        elif not _container_matches(current, spec):
            state = str(current.get("State", {}).get("Status", "unknown"))
            if state == "running":
                # The lookup saw no running box: a fresh attempt joins this one or names the conflict.
                raise LaunchRaced(
                    "workspace container is already running with incompatible container-level configuration"
                )
            remove_workspace_container_then_confirm_absent(spec.name)
            current = None
        elif not _container_mounts_match(current, spec):
            state = str(current.get("State", {}).get("Status", "unknown"))
            # Omitting --mount means join an existing box, even if it was
            # originally created with extra paths. Explicit mounts are exact.
            if state == "running" and spec.mounts_explicit:
                raise LaunchRaced("workspace container is already running with different mount configuration")
            if state == "running":
                _confirm_creation_policy(current, spec)
                return
            remove_workspace_container_then_confirm_absent(spec.name)
            current = None
        elif current.get("State", {}).get("Status") == "running":
            _confirm_creation_policy(current, spec)
            return
        else:
            # A stopped container can hold stale state from a crash or an old
            # image. Recreate rather than guessing whether it is safe to resume.
            remove_workspace_container_then_confirm_absent(spec.name)
            current = None
    published = box_policy_path(spec.runtime_state.root)
    if current is None:
        # ``inspect_workspace_container`` returns None only after Podman's
        # explicit exists query confirmed absence (including after removal).
        # This is the safety boundary: do not reseed live Git/GH bind roots.
        # The gone box's record is replaced below, so its disposal policy is
        # applied first; a disposable new box starts empty as well.
        if spec.check_mcode:
            mcode.check_image_mounts(spec.binds)
        if spec.check_agy:
            agy.check_image_mounts(spec.binds)
        event_directory = spec.runtime_state.notify_events if paths.CONTAINER_NOTIFY_EVENTS in spec.binds else None
        protect_mounts(spec.binds, notify_workspace_source=event_directory,
                       freehand_state=getattr(spec.creation_config, "_freehand_state", False))
        if previous is not None and not (previous.box.podman.persistent_data
                                         and spec.creation_config.box.podman.persistent_data):
            remove_nested_podman_volume(spec.workspace_id)
        retire_workspace_launch_files(spec.runtime_state)
        spec.runtime_state.launch_env.mkdir(mode=0o700, parents=True, exist_ok=True)
        if event_directory is not None:
            notify_service.prepare_workspace_event_directory(event_directory)
        prepare_container_lifetime_state(
            spec.creation_config, runtime_state=spec.runtime_state, workflow_seed=spec.workflow_seed,
        )
        policy = workspace_box_policy(spec)
        spec.runtime_state.root.mkdir(mode=0o700, parents=True, exist_ok=True)
        spec.runtime_state.root.chmod(0o700)
        record_workspace_path(spec.workspace_id, spec.workspace_path)
        if spec.creation_config.box.tools.groups["podman"]:
            ensure_nested_podman_volume(spec.workspace_id, spec.workspace_path)
            volume = nested_podman_volume(spec.workspace_id)
            info = subprocess.run(["podman", "volume", "inspect", "--format", "{{.Mountpoint}}", volume],
                                  text=True, capture_output=True)
            source = Path(info.stdout.strip())
            if info.returncode or not source.is_absolute():
                raise AgentBoxError("Could not verify the nested Podman volume mount")
            protect_mounts({HOST_HOME / ".local/share/containers": (source, False)})
        # The outcome of Git and CLI snapshots is known only after seeding.
        label = f"--label={WORKSPACE_CONTAINER_ACCESS_LABEL}={workspace_access_hash(policy)}"
        created = subprocess.run([*spec.create_argv[:2], label, *spec.create_argv[2:]], text=True, capture_output=True)
        if created.returncode:
            # Podman's name uniqueness is the final arbiter when two first
            # launches race (including across different agent-box versions).
            winner = inspect_workspace_container(spec.name)
            if winner is None or not _container_matches(winner, spec):
                detail = created.stderr.strip() or "podman could not create workspace container"
                raise (AgentBoxError if winner is None else LaunchRaced)(detail)
            _confirm_creation_policy(winner, spec)
            running = winner.get("State", {}).get("Status") == "running"
            if running or spec.check_mcode or spec.check_agy:
                protect_container_mounts(winner, check_mcode=spec.check_mcode, check_agy=spec.check_agy)
            if running:
                return
    started = subprocess.run(["podman", "start", spec.name], text=True, capture_output=True)
    if started.returncode:
        detail = started.stderr.strip() or "podman could not start workspace container"
        raise AgentBoxError(detail)
    # Joiners take the same lock and verify the container label against the
    # record. A crash before publication leaves the new box unjoinable.
    try:
        migrations.write(published, policy, migrations.BOX_POLICY)
    except BaseException:
        # No client can have joined this new keeper under the transition
        # lock. Remove only our instance before the caller rolls back k3s.
        try:
            failed = inspect_workspace_container(spec.name)
            if failed and failed.get("Id") and _container_matches(failed, spec):
                _confirm_creation_policy(failed, spec)
                remove_workspace_container_then_confirm_absent(failed["Id"], workspace_id=spec.workspace_id)
        except (AgentBoxError, OSError, subprocess.SubprocessError) as exc:
            warn(f"could not remove the unpublished workspace box: {exc}")
        raise


def exec_argv(name: str, workspace: Workspace, command: list[str], extra_env: list[str], *, tty=True) -> list[str]:
    args = ["podman", "exec", "--interactive", f"--workdir={workspace.container_cwd}"]
    if tty and sys.stdin.isatty() and sys.stdout.isatty():
        args.append("--tty")
    args += [f"--env={pair}" for pair in extra_env]
    return [*args, name, *command]


# -- detachable sessions ---------------------------------------------------
#
# A `podman exec` session cannot be re-attached: when the client dies (a
# closed terminal, a dropped ssh connection) the process inside the box keeps
# running with nobody on the other end of its pty, and Podman offers no way
# back in -- `podman attach` only ever reaches the container's main process,
# which here is the keeper. So agent-box runs interactive agent sessions
# under a tmux server *inside* the box. The exec client then owns nothing but
# a tmux client: losing it detaches the session instead of orphaning it.
#
# A detached session is still a workload for the keeper, so its box stays up
# until the session ends or `agent-box stop` removes it.


def tmux_enabled(agent: str, allowed: bool = True) -> bool:
    """Whether this launch gets a detachable session.

    Only a real terminal is wrapped.  A piped or captured run (``claude -p``,
    CI, a redirected ``agent-box shell -c``) must keep writing straight to the
    caller's stdout, where that output is the entire point, and has no
    terminal to be detached from in the first place. ``--no-tmux`` clears
    ``allowed``.
    """
    if agent not in TMUX_AGENTS or not allowed:
        return False
    return sys.stdin.isatty() and sys.stdout.isatty()


@dataclass(frozen=True)
class TmuxSession:
    """One launch's detachable session, and the file it reports its status in.

    Every launch gets its own session: two ``agent-box claude`` commands in
    one workspace remain two independent Claude sessions, exactly as they
    were before tmux existed here.
    """

    name: str
    status_path: Path
    workspace_id: str = ""

    def wrap(self, command: list[str], *, host_root: Path | None = None,
             cwd: Path | None = None, shell: str = "bash", environment=()) -> list[str]:
        # tmux reports its own exit status, not the wrapped program's, and
        # returns 0 for a detach as well as for a finished session. The inner
        # shell records the real status in the workspace's runtime state --
        # which is bind-mounted at the same path on both sides -- so a
        # launcher that is still alive can exit with it. Its absence is how
        # `finish` tells a detached session from a finished one.
        recorder = 'status=$1; shift; "$@"; printf %s "$?" >"$status"'
        if desktop_session(self.name):
            prefix = helper(container=not host_root)
            scope = ["--host-scope", str(herdr.workspace_recovery_scope(self.workspace_id, True, self.name))] if host_root else []
            run = [*prefix, "_herdr-record", *scope, str(self.status_path), *command]
        else:
            # A shared server may pass another client's BASH_ENV, imported
            # functions or PATH to the recorder before the private runner.
            interpreter = ["/bin/bash", "-p"] if not host_root else [shell]
            run = [*interpreter, "-c", recorder, "agent-box-session", str(self.status_path), *command]
        return tmux_argv(
            "new-session", "-s", self.name, *(arg for value in environment for arg in ("-e", value)),
            *(["-c", str(cwd)] if cwd is not None else []), "--",
            *run, host_root=host_root, desktop=desktop_session(self.name),
        )

    def reserve_attachment(self, stack: ExitStack) -> ExitStack:
        """Keep the original client from consuming our status during takeover."""
        reservation = stack.enter_context(ExitStack())
        try:
            reservation.enter_context(exit_status(self.status_path, reserve=True))
        except (OSError, ValueError) as exc:
            raise AgentBoxError(f"Could not reserve exit status for {self.name}: {exc}") from exc
        return reservation

    def recorded_status(self, *, host=False, strict=False, workspace_root="", reservation=None,
                        api_provider=None) -> int | None:
        with ExitStack() as stack:
            try:
                rc, opened = stack.enter_context(exit_status(self.status_path))
            except (OSError, ValueError):
                if strict:
                    raise
                return None
            if rc is None:
                return None
            if reservation is not None:
                reservation.close()
            if desktop_session(self.name):
                # Preserve the record across finalization while a cold plan can still inspect it.
                scope = herdr.workspace_recovery_scope(self.workspace_id, host, self.name) if self.workspace_id else None
                if not herdr.retire_after_exit(*self.name.split("-", 1), rc, host=host, scope=scope,
                                               workspace=workspace_root, api_provider=api_provider):
                    return rc
            elif rc:
                diagnostic = herdr.startup_diagnostic(host, workspace_root, self.name.partition("-")[0], api_provider)
                warn(f"Session '{self.name}' exited with status {rc}. {diagnostic}")
            try:
                discard_status(self.status_path, opened, host=host)
            except (AgentBoxError, OSError) as exc:
                warn(f"could not clean up session exit status: {exc}")
            return rc

    def finish(self, container: str | None, rc: int, *, host_root: Path | None = None,
               workspace_root: str = "", reservation=None, api_provider: str | None = None) -> int:
        """Translate the tmux client's exit into the launch's own exit."""
        host, desktop = host_root is not None, desktop_session(self.name)
        recorded = self.recorded_status(host=host, workspace_root=workspace_root, reservation=reservation,
                                        api_provider=api_provider)
        exists = False
        if recorded is None:
            if rc in {126, 127}:
                warn("tmux could not start on the host" if host else
                     "this workspace image has no tmux; run 'agent-box build'")
                return rc
            exists = (tmux_session_exists(container, self.name, host_root=host_root) if host else
                      tmux_session_exists(container, self.name))
            if desktop and not exists:
                # The recorder can finish between the first read and the pane lookup.
                recorded = self.recorded_status(host=host, workspace_root=workspace_root, api_provider=api_provider)
                if recorded is None:
                    diagnostic = herdr.startup_diagnostic(host, workspace_root, self.name.partition("-")[0], api_provider)
                    status = f" Tmux client status {rc}." if rc else ""
                    warn(f"Could not determine the provider exit status for Desktop session '{self.name}'.{status} "
                         f"{diagnostic}")
                    return rc or 1
        if recorded is not None:
            return recorded
        if exists:
            location = "on the host" if host else "in this workspace's box"
            if desktop:
                attach = herdr.launcher_hint(host, workspace_root, "attach", self.name)
            else:
                attach = "agent-box --host attach" if host else "agent-box attach"
            print(
                f"agent-box: session '{self.name}' is still running {location}. "
                f"Return to it using {attach}.",
                file=sys.stderr,
            )
        return rc


def tmux_session_name(agent: str, key: str | None = None) -> str:
    # Detached status files outlive launcher PIDs. Desktop keys use all 32 hex digits.
    return f"{agent}-{key or uuid.uuid4().hex[:12]}"


def ordinary_session(name: str, directory: Path) -> TmuxSession | None:
    # Private tmux servers can also contain unrelated user-created sessions.
    agent, _, key = name.partition("-")
    if agent in TMUX_AGENTS and re.fullmatch(r"[0-9a-f]{12}", key):
        return TmuxSession(name, directory / f"{name}.status")
    return None


def tmux_session(agent: str, runtime_state: WorkspaceRuntimeState, *, key=None) -> TmuxSession:
    sessions = runtime_state.root / "sessions"
    sessions.mkdir(parents=True, exist_ok=True)
    name = tmux_session_name(agent, key)
    return TmuxSession(name=name, status_path=sessions / f"{name}.status", workspace_id=runtime_state.root.name)


def stop_detachable_session(name: str, directory: Path, *, container: str | None = None) -> None:
    """Stop the named pane, signaling its recorder if tmux cannot answer."""
    command = tmux_argv("kill-session", "-t", "=" + name,
                        host_root=directory if container is None else None, desktop=desktop_session(name))
    if container is not None:
        command = ["podman", "exec", container, *command]
        # The recorded pane can consume the marker even when Podman times
        # out or refuses exec while its original container is paused.
        with suppress(AgentBoxError, OSError):
            if request_pane_stop(directory, name) and recorder_active(directory / (name + ".status")):
                return
    with suppress(OSError, subprocess.SubprocessError):
        if not subprocess.run(command, env=host_tmux_env(), timeout=8).returncode:
            return
    if container is None:
        request_pane_stop(directory, name)


def session_environment_path(session: TmuxSession | str, directory: Path) -> Path:
    pid = os.getpid()
    identity = browser.process_identity(pid) or "0"
    # Direct handoffs use the same decimal launcher ID that the idle keeper retires.
    name = f"{session}-{pid}" if isinstance(session, str) else session.name
    return directory / f"{name}.{pid}.{identity}.env.json"


def write_session_environment(path: Path, environment: dict[str, str]) -> None:
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    # The pane starts only after this file is closed, so no staging file is needed.
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, "w") as stream:
            json.dump(environment, stream, ensure_ascii=True)
    except BaseException:
        path.unlink(missing_ok=True)
        raise


SESSION_ENV_FILE = re.compile(r"([a-z]+-[0-9a-f]+)\.(\d+)\.(\d+)\.env\.json")


def retire_session_environments(directory: Path, *, stopped_sessions=(), active_sessions=()) -> None:
    """Retire handoffs after a confirmed stop or when neither launcher nor pane is live."""
    for path in directory.glob("*.env.json"):
        match = SESSION_ENV_FILE.fullmatch(path.name)
        if match is None:
            continue
        name, pid, identity = match.groups()
        if name.partition("-")[0] in TMUX_AGENTS and (
                name in stopped_sessions or (
                    name not in active_sessions and browser.process_identity(int(pid)) != identity)):
            path.unlink(missing_ok=True)


def retire_abandoned_host_environments():
    """Uninstall can discard private handoffs left behind by an interrupted launch."""
    root = private_host_launch_root()
    failures = []
    try:
        directories = list(root.iterdir())
    except FileNotFoundError:
        return failures
    except OSError as exc:
        return [f"could not inspect host launch environments at {root} ({exc})"]
    for directory in directories:
        if not re.fullmatch(r"[0-9a-f]{16}", directory.name) or directory.is_symlink():
            continue
        try:
            if not any(path.name.endswith(".env.json") for path in directory.iterdir()):
                continue
            active = tmux_sessions(None, host_root=HOST_SESSIONS_ROOT / directory.name, strict=True)
            retire_session_environments(directory, active_sessions=active)
        except (AgentBoxError, OSError) as exc:
            failures.append(f"could not retire abandoned host launch environments at {directory} ({exc})")
    return failures


def workspace_launch_files(directory: Path):
    """Direct and pane handoffs use launcher IDs. Shell proxy files use a UUID."""
    try:
        for path in directory.iterdir():
            if (SESSION_ENV_FILE.fullmatch(path.name) and path.name.partition("-")[0] in TMUX_AGENTS
                    or re.fullmatch(r"[0-9a-f]{32}\.env\.json", path.name)):
                yield path
    except FileNotFoundError:
        return


def retire_workspace_launch_files(runtime_state: WorkspaceRuntimeState) -> None:
    """The transition lock excludes new writers and the previous box is gone."""
    for path in workspace_launch_files(runtime_state.launch_env):
        path.unlink(missing_ok=True)


def workspace_has_box_state(root: Path) -> bool:
    """An empty launch directory can still be mounted between invocations."""
    return (any(path.exists() for path in workspace_private_mounts(root.name).values())
            or mcode_state_root(STATE_ROOT, root.name).exists()
            or (root / "k3s").exists() or any(root.glob("box-*.json")))


def uninstall_workspace_mounts():
    """Account and launch mounts survive consumption of the last handoff."""
    for target, root in workspace_private_mounts("").items():
        try:
            directories = list(root.iterdir())
        except FileNotFoundError:
            continue
        for directory in directories:
            if not re.fullmatch(r"[0-9a-f]{16}", directory.name):
                continue
            if not paths.is_workspace_private_root(directory, directory.resolve(), target):
                kind = "launch" if target == CONTAINER_LAUNCH_ENV else paths.workspace_private_kind(target)
                raise AgentBoxError(f"cannot verify workspace {kind} directory: {directory}")
            yield directory, target
    mcode_root = mcode_state_root(STATE_ROOT, "")
    try:
        directories = list(mcode_root.iterdir())
    except FileNotFoundError:
        return
    for directory in directories:
        if not re.fullmatch(r"[0-9a-f]{16}", directory.name):
            continue
        if not paths.is_workspace_mcode_root(directory, directory.resolve()):
            raise AgentBoxError(f"cannot verify workspace mcode directory: {directory}")
        yield directory, "mcode"


def retire_finished_handoff(path: Path, session: TmuxSession, container: str | None,
                            *, host_root: Path | None = None, process=None) -> None:
    # A detached client can exit before its pane opens the file. Inspection
    # failures leave the handoff for the pane or for confirmed shutdown.
    with suppress(AgentBoxError, OSError):
        if not path.exists():
            return
        if container is not None and inspect_workspace_container(container) is None:
            path.unlink(missing_ok=True)
            return
        # Losing the host Podman client can leave its exec starting inside a
        # live box. Only a successful exec confirms tmux received the command.
        if process is not None and process.poll() != 0:
            return
        if session.name not in tmux_sessions(container, host_root=host_root, desktop=desktop_session(session.name),
                                             strict=True):
            path.unlink(missing_ok=True)


def announce_existing_sessions(container: str) -> None:
    """Say what this workspace's box already holds before adding to it.

    A closed terminal leaves no trace on the host, so without this a second
    launch silently starts a second agent beside the one still running there.
    """
    try:
        if inspect_workspace_container(container) is None:
            return
        existing = tmux_sessions(container, on_partial=warn)
    except AgentBoxError:
        return
    if existing:
        print(
            f"agent-box: this workspace's box already holds {len(existing)} session(s) "
            f"({', '.join(existing)}); 'agent-box attach' returns to one",
            file=sys.stderr,
        )


def _is_podman_pause(args: str) -> bool:
    """Whether a process is rootless Podman's pause process, ``catatonit -P``.

    One nested ``podman`` call starts it to hold the user namespace, and it
    never exits by itself. It runs nothing, so excluding the exact pause-mode
    argv cannot hide work; ``catatonit`` as an init for a real command can.
    Unlike ``pause.pid``, whose directory depends on the environment of the
    exec that first ran podman, the argv is visible to ``podman top`` too.
    """
    argv = args.split()
    return len(argv) == 2 and argv[0].rsplit("/", 1)[-1] == "catatonit" and argv[1] == "-P"


def parse_top_workloads(output: str) -> list[tuple[int, str]]:
    """Return processes outside the init/keeper process subtree.

    The keeper occasionally needs helper children (for example ``flock`` or a
    delay). Excluding its *tree* is structural and cannot hide an unrelated
    user ``sleep``/daemon merely because it has a familiar command name. The
    one argv-based exclusion is Podman's pause process, which runs nothing.
    """
    processes: dict[int, tuple[int, str]] = {}
    for line in output.splitlines()[1:]:  # first line is Podman's header
        fields = line.strip().split(None, 2)
        if len(fields) < 3:
            continue
        try:
            pid, parent = int(fields[0]), int(fields[1])
        except ValueError:
            continue
        processes[pid] = (parent, fields[2])

    # PID 1 is catatonit, but user daemons can be re-parented directly to it;
    # only descendants of the keeper (PID 2) are internal.
    internal = {2}
    changed = True
    while changed:
        changed = False
        for pid, (parent, _args) in processes.items():
            if parent in internal and pid not in internal:
                internal.add(pid)
                changed = True
    return [(pid, args) for pid, (_parent, args) in processes.items()
            if pid not in internal and pid != 1 and not _is_podman_pause(args)]


def container_has_keeper(name: str) -> bool | None:
    result = subprocess.run(["podman", "top", name, "pid,ppid,args"], text=True, capture_output=True)
    if result.returncode:
        return None
    for line in result.stdout.splitlines()[1:]:
        fields = line.strip().split(None, 2)
        if len(fields) >= 2:
            try:
                if int(fields[0]) == 2 and int(fields[1]) == 1:
                    return True
            except ValueError:
                continue
    return False


def _wait_for_exiting_keeper(name: str, current: dict) -> dict | None:
    """Wait out the brief state-reporting lag after a keeper exits.

    The caller holds the shared transition lock. If the keeper is gone, no
    exec is admitted until Podman reports the old box stopped/removed.
    """
    if current.get("State", {}).get("Status") != "running":
        return current
    keeper = container_has_keeper(name)
    if keeper is True:
        return current
    deadline = time.monotonic() + 2
    while time.monotonic() < deadline:
        time.sleep(0.02)
        current = inspect_workspace_container(name)
        if current is None or current.get("State", {}).get("Status") != "running":
            return current
        # ``podman top`` also fails on a box that exits between the two questions.
        keeper = container_has_keeper(name)
        if keeper is True:
            return current
    if keeper is None:
        raise AgentBoxError("could not determine workspace keeper state")
    # Never admit an exec to a box whose keeper has already gone away.  Podman
    # normally removes this state immediately; if it does not, failing is safer
    # than allowing a side-effecting provider command to start in a box that is
    # in the middle of disappearing.
    raise LaunchRaced("workspace container is shutting down")


def container_has_workloads(name: str) -> bool | None:
    result = subprocess.run(["podman", "top", name, "pid,ppid,args"], text=True, capture_output=True)
    if result.returncode:
        return None
    return bool(parse_top_workloads(result.stdout))


def cleanup_workspace_container_if_idle(name: str, runtime_state: WorkspaceRuntimeState) -> bool:
    """Report confirmed absence, removing a verified idle container if needed."""
    current = inspect_workspace_container(name)
    if current is not None:
        state = current.get("State", {}).get("Status")
        if state not in {"exited", "stopped"} and (state != "running" or container_has_workloads(name) is not False):
            return False
        remove_workspace_container_then_confirm_absent(name, workspace_id=runtime_state.root.name)
    else:
        stop_workspace_browser(runtime_state.root.name)
    retire_workspace_launch_files(runtime_state)
    return True


def refresh_workspace_links(workspace_id, name, *, box=None, creating=False, current=None) -> None:
    """Only creation can rule out a previous remote session after context loss."""
    try:
        if box is None:
            labels = current.get("Config", {}).get("Labels") or {}
            policy = verified_workspace_policy(workspace_state_root(workspace_id), labels)
            box = BoxConfig.from_dict(policy["box"])
        if box.links.enabled and (creating or not links.reattach(workspace_id, name)):
            links.ensure(workspace_id, name, box.links, host_network=box.network.mode == "host", allow_desktop=creating)
    except (AgentBoxError, OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError) as exc:
        if not creating:
            try:
                links.withdraw_stale_desktop(workspace_id)
            except (OSError, ValueError) as failure:
                raise AgentBoxError(f"Cannot disable automatic opening in the host browser ({failure}). "
                                    "Restore access to the link settings or run agent-box stop and relaunch") from failure
        warn(f"host link forwarding is unavailable: {exc}; open displayed links manually")


def launch_in_workspace_container(
    spec: WorkspaceContainerSpec, workspace: Workspace, command: list[str] | None = None, extra_env: list[str] | None = None,
    process_env: dict[str, str] | None = None, *, clipboard_input: bool = False,
    pane_env: tuple[Path, TmuxSession | None, dict[str, str]] | None = None,
    shell_proxy: tuple[Path, dict[str, str]] | None = None, prepare_invocation=None, on_started=None, cancel_start=None,
    image_probe=None, tty=True, prepare_notifications=None, sync_logins: bool = False, check_candidates=None,
) -> int:
    """Start one exec under the transition lock, then clean up after it exits."""
    process = None
    target = spec.name

    def finish_launch(error_type, _error, _traceback):
        # Before exec, admission still owns cleanup. After an interruption a
        # client may be starting a pane unless its grant can be cancelled.
        if error_type is not None and process is not None and cancel_start is None:
            return
        if error_type is not None and cancel_start is not None:
            # Drop the pending provider grant before checking for an idle box.
            # Both the collector and the tmux startup client are workloads.
            try:
                cancel_start()
            except (AgentBoxError, OSError, subprocess.SubprocessError) as exc:
                warn(f"could not cancel workspace pane startup: {exc}")
            # The clipboard launcher has already closed and reaped its child.
            if process is not None and not clipboard_input:
                with suppress(OSError, subprocess.TimeoutExpired):
                    process.wait(timeout=5)
        if target is None:
            return
        try:
            with workspace_transition_lock(workspace):
                original = inspect_workspace_container(spec.name) if target != spec.name else None
                if original is not None and original.get("Id") != target:
                    return
                gone = cleanup_workspace_container_if_idle(target, spec.runtime_state)
                if gone and pane_env is not None:
                    pane_env[0].unlink(missing_ok=True)
                release_k3s(workspace, spec.creation_config, spec.runtime_state)
                release_nested_podman(workspace, spec.creation_config)
        except (AgentBoxError, OSError, subprocess.SubprocessError) as exc:
            # Preserve the provider status or admission error on best-effort cleanup.
            warn(f"could not clean up workspace container: {exc}")

    # Read the host keyring before taking launch locks so a slow bus never holds them.
    host_agy_login = agy.read_host_login() if sync_logins else None
    # Per-invocation terminal eligibility, never a saved configuration choice.
    with ExitStack() as cleanup, ExitStack() as handoffs, ExitStack() as client:
        with host_k3s.admission_lock(), workspace_transition_lock(workspace):
            if on_started:
                herdr.check_recovery_admission()
            host_k3s.verify(spec.creation_config, spec.runtime_state.root)
            if not spec.admitted_id:
                confirm_k3s(spec)
            with mount_admission_lock():
                ensure_workspace_container(spec)
            cleanup.push(finish_launch)
            if sync_logins:
                agy_root = agy_state_root(STATE_ROOT, spec.runtime_state.root.name)
                mcode_root = mcode_state_root(STATE_ROOT, spec.runtime_state.root.name)
                agy_status = agy.sync_host_login(agy_root, host_login=host_agy_login)
                mcode.sync_region_preferences(mcode_root, extra_profiles=_requested_mcode_profiles(spec.creation_config))
                candidate_problems = (
                    check_candidates(agy_status, agy_root, mcode_root)
                    if check_candidates is not None else []
                )
                if agy_status == "locked" and not any("keyring is locked" in line for line in candidate_problems):
                    warn("The host keyring is locked, so Antigravity login could not be forwarded. "
                         "Unlock the keyring and relaunch, or run agy login inside the box.")
                for problem in candidate_problems:
                    warn(problem)
            if spec.setup_agy or spec.requires_agy_profile:
                for line in prepare_agy_box_profile(spec, reconcile=spec.setup_agy):
                    warn(line)
            if clipboard_input or spec.freehand_state is True:
                target = None
                admitted = inspect_workspace_container(spec.name)
                require_workspace_launchable(admitted)
                if workspace_box_recreatable(admitted) or not admitted.get("Id"):
                    raise LaunchRaced("workspace box disappeared before session access")
                if not _container_belongs_to_workspace(admitted, spec.workspace_id) or (
                        spec.admitted_id and admitted["Id"] != spec.admitted_id):
                    raise LaunchRaced("workspace box changed before session access")
                _confirm_creation_policy(admitted, spec)
                target = admitted["Id"]
                if spec.freehand_state is True:
                    freehand.verify_container(admitted)
            if spec.admitted_id and spec.creation_config.box.k3s.enabled:
                if joined_cluster_endpoint(spec.workspace_id) != spec.joined_cluster:
                    raise LaunchRaced("the k3s sidecar changed during workspace join")
            if not spec.admitted_id or spec.creation_config.box.k3s.enabled:
                host_k3s.record_box(spec.creation_config, spec.runtime_state.root)
            refresh_workspace_links(spec.workspace_id, spec.name, box=spec.creation_config.box,
                                    creating=not spec.admitted_id)
            # Only now does the box match this launch: a launch refused for
            # mounting differently must not rewrite a running box's logins.
            for problem in [*registries.sync(spec.creation_config, spec.runtime_state.root.name),
                            *kubeconfigs.sync(spec.creation_config, spec.runtime_state.root.name,
                                              k3s_config=k3s.kubeconfig_path(k3s_state_dir(spec.runtime_state))
                                              if spec.creation_config.box.k3s.enabled else None),
                            *cloud.sync(spec.creation_config, spec.runtime_state.root.name)]:
                warn(problem)
            if prepare_notifications is not None:
                admitted = inspect_workspace_container(spec.name)
                require_workspace_launchable(admitted)
                if (not admitted or not admitted.get("Id") or not _container_belongs_to_workspace(admitted, spec.workspace_id)
                        or spec.admitted_id and admitted["Id"] != spec.admitted_id):
                    raise LaunchRaced("workspace box changed before notification registration")
                target = admitted["Id"]
                event_destination = paths.CONTAINER_NOTIFY_EVENTS
                source = spec.runtime_state.notify_events
                try:
                    if inspected_bind_mounts(admitted).get(str(event_destination)) != (str(source), True):
                        raise ValueError("the running box lacks the workspace event mount")
                    verify_mounted_object(admitted, source, event_destination)
                except (OSError, ValueError):
                    warn("This workspace box has a missing or stale notification event mount. "
                         "Stop it and relaunch to enable Telegram notices.")
                else:
                    handoffs.enter_context(prepare_notifications(target))
            if prepare_invocation is not None:
                command, extra_env, process_env, pane_env = prepare_invocation()
            if image_probe:
                target = spec.admitted_id or target
                baseline = image_probe(target, workspace.container_cwd)
                if pane_env and pane_env[1] is not None:
                    path, session, settings = pane_env
                    pane_env = (path, session, baseline | settings)
            argv = exec_argv(target, workspace, command, extra_env, tty=tty)
            start = client.enter_context(clipboard.launcher(target if clipboard_input else ""))
            written = []
            try:
                if shell_proxy is not None:
                    write_session_environment(*shell_proxy)
                    written.append(shell_proxy[0])
                if pane_env is not None:
                    path, session, environment = pane_env
                    write_session_environment(path, environment)
                    written.append(path)
                process = start(argv, env=process_env)
                if on_started:
                    on_started(process)
            except (OSError, subprocess.SubprocessError):
                for written_path in written:
                    written_path.unlink(missing_ok=True)
                raise
            if pane_env is not None:
                # After submission a direct exec may outlive its Podman client.
                # The runner consumes its file; the idle keeper retires leftovers.
                if session is not None:
                    handoffs.callback(retire_finished_handoff, path, session, spec.name, process=process)
            # The keeper takes this same advisory lock before it makes its final
            # idle-to-exit decision. Holding it until a real non-keeper process is
            # visible makes admission and shutdown mutually exclusive.
            while process.poll() is None:
                if container_has_workloads(target) is True:
                    break
                time.sleep(0.01)
        rc = process.wait()
    # Never retry an exec command: after Popen starts, its provider command
    # may already have performed side effects even if Podman returns 125.
    return rc


# Claude Code kills background shells, whole process tree included, on a
# 150 ms-in-2 s cgroup PSI spike once the user has been idle for 30 minutes.
# That spike is not memory exhaustion, and it killed managed reviews that must
# run in the background because they outlast the foreground command limit.
# The kernel OOM killer still applies.
PRESSURE_REAP_OPT_OUT = "CLAUDE_CODE_DISABLE_BG_SHELL_PRESSURE_REAP"


def notification_opt_out(config, environment):
    off = notify_module.NOTIFY_OFF_ENV
    return (getattr(config, "_launch", {}).get("notify") is False
            or bool(config.box.env.set.get(off, environment.get(off))))


def check_codex_remote_notifications(agent, rest, config, env):
    if agent != "codex":
        return
    off = notification_opt_out(config, env)
    if not off and not getattr(config, "_launch", {}).get("notify"):
        return
    if host_interactive_invocation(agent, rest) and any(
        arg.partition("=")[0] == "--remote" for arg in codex_launch_tokens(rest)
    ):
        reason = "Codex --remote runs Stop hooks in the existing server's environment."
        if off:
            raise AgentBoxError(f"{reason} Replies could still reach Telegram. Turn notices off on the server "
                                "and drop --no-notify or unset AGENT_BOX_NOTIFY_OFF, or omit --remote.")
        warn(f"{reason} --notify does not reach the server")


def codex_notification_session(config, rest, env, *, granted):
    """Codex Stop hooks inherit the shared server's first client environment."""
    return interactive_terminal("codex", rest) and (
        granted or config.host.notifications.usable or notification_opt_out(config, env)
    )


def codex_control_credentials(credentials, command=()):
    # A shared daemon may run a later client's hook with the first client's route.
    if credentials and "--no-daemon" not in codex_launch_tokens(command[1:]):
        return credentials[:2]
    return credentials


def notification_invocation(config, agent, rest, env):
    if agent not in NOTIFICATION_AGENTS or notification_opt_out(config, env):
        return False
    if agent == "codex" and any(arg.partition("=")[0] == "--remote" for arg in codex_launch_tokens(rest)):
        return False
    return (is_claude_session_invocation(rest) if agent == "claude"
            else host_interactive_invocation(agent, rest, batch=True))


def session_notifications(config, agent, rest, *, host_env=None):
    """Select the host destination and transport before any child overlay."""
    env = os.environ if host_env is None else host_env
    if inside_box() or not notification_invocation(config, agent, rest, env):
        return None, ""
    # Rendered settings omit host notification and agent proxy settings.
    if env.get("AGENT_BOX_RUNTIME_CONFIG"):
        config = saved_host_settings(config)
    settings = config.host.notifications
    credentials = notify_module.configured_credentials(settings)
    if credentials and interactive_terminal(agent, rest) and (user := settings.control_user):
        credentials = (*credentials, user)
    return credentials, notify_module.telegram_proxy(config.agents.proxy, env) if credentials else ""


def notification_origin(workspace, agent, session=None, *, host_root=None, container="", executable="",
                        provider_remote=False):
    return notify_service.Origin(
        agent, notify_module.notify_project(str(workspace.host_root)), workspace_identity(workspace),
        target=session.name if session else "", desktop=bool(session and desktop_session(session.name)),
        host_root=str(host_root.resolve()) if session and host_root else "", container=container, executable=executable,
        provider_remote=provider_remote,
    )


def invocation_env(config: Config, agent: str, *, proxy: dict[str, str] | None = None,
                   tmux: bool = False, inherited_proxy: dict[str, str] | None = None) -> tuple[list[str], dict[str, str]]:
    """Per-exec env flags and the host environment from which named values flow.

    Secret values are placed in Popen's environment and forwarded by *name*,
    never embedded in the Podman argv or a persistent container label/env.
    Processes inside one shared workspace box are nevertheless one trust
    boundary: same-UID peers can inspect each other's /proc environment on
    ordinary Linux/Podman setups.
    """
    forwarded = [*github_env(config), *provider_env(config, agent)]
    # github_env may obtain a token from `gh auth token` and add it to the
    # current process environment. Snapshot only after that deliberate
    # discovery so podman exec can inherit the name it forwards.
    env = dict(os.environ)
    if inherited_proxy:
        env.update({name: inherited_proxy[name] for name in config.box.env.forward if name in inherited_proxy})
    # MiniMax consumes literal assignments inside the box. In particular a
    # project PATH must never participate in resolving the host Podman client.
    for name in notify_module.PRIVATE_KEYS:
        env.pop(name, None)
        env.pop(ENV_PREFIX + name, None)
    if agent == "mcode":
        forwarded.extend(f"--env={name}" for name in forwarded_user_values(config, env))
    else:
        forwarded.extend(user_env(config, environment=env))
    # Shell and doctor can also be launched from a Freehand session.
    private = SESSION_ENV if agent in LAUNCH_AGENTS else {browser.FREEHAND_SOCKET}
    for name in private:
        env.pop(name, None)
    forwarded = [item for item in forwarded if item[6:].partition("=")[0] not in private]
    if agent == "agy":
        forwarded = [item for item in forwarded if item[6:].partition("=")[0] != "HOME"]
        forwarded.append(f"--env=HOME={HOST_HOME}")
    if agent == "freehand":
        env["FREEHAND_HOME"] = str(paths.FREEHAND_HOME)
        forwarded = [item for item in forwarded if item[6:].partition("=")[0] != "FREEHAND_HOME"]
        forwarded.append("--env=FREEHAND_HOME")
    named_assignments = (*AGENT_PROXY_VARIABLES, *PROVIDER_API_KEY_ENV, *freehand.API_KEY_ENV)
    for index, item in enumerate(forwarded):
        name, sep, value = item[6:].partition("=")
        if sep and (name in named_assignments or agy.api_environment_name(name)):
            env[name] = value
            forwarded[index] = f"--env={name}"
    if proxy and not tmux:
        forwarded = [item for item in forwarded if item[6:].partition("=")[0] not in proxy]
        env.update(proxy)
        forwarded.extend(f"--env={name}" for name in proxy)
    forwarded = [item for item in forwarded if item[6:].partition("=")[0] not in notify_module.PRIVATE_KEYS]
    # `--env=NAME` means inherit NAME from the local podman client. Convert
    # the existing helpers' argv spelling into exec_argv's compact form.
    # Other agents may also run managed Claude children.
    # Listed before user flags so an explicit box.env.set still wins.
    display = ["NO_COLOR"] if "NO_COLOR" in env else []
    return [f"TERM={env.get('TERM', 'xterm-256color')}", f"{PRESSURE_REAP_OPT_OUT}=1",
            *display, *(item[6:] for item in forwarded)], env


DOCTOR_SCRIPT = r'''
set -u
printf "%-20s %s\n" "image:" "${AGENT_BOX_IMAGE:-unknown}"
printf "%-20s %s\n" "architecture:" "$(uname -m)"
printf "%-20s %s\n" "user:" "$(id)"
printf "%-20s %s\n" "workdir:" "$PWD"
printf "%-20s %s\n" "claude:" "$(claude --version)"
printf "%-20s %s\n" "codex:" "$(codex --version)"
mcode_version=$(/usr/bin/env -i /usr/bin/python3 -IB - ''' + shlex.quote(str(KEEPER_PATH.parent.parent)) + r''' <<'PY'
import sys

sys.path.insert(0, sys.argv[1])
try:
    from agent_box import mcode
    from agent_box.errors import AgentBoxError
    from agent_box.mcode import probe_image
except ImportError:
    print("missing runtime support (save active sessions, run agent-box stop and relaunch)")
    sys.exit(0)

try:
    mcode.check_local_image_mounts()
except AgentBoxError as exc:
    print(f"blocked ({exc})")
    sys.exit(0)

try:
    version, _ = probe_image()
    mounted = mcode.profile_mounted("default")
    print(version, "(forwarded login)" if mounted else "(no forwarded login)")
except AgentBoxError as exc:
    print(exc)
PY
) || mcode_version="blocked (could not verify workspace mounts)"
printf "%-20s %s\n" "mcode:" "$mcode_version"
agy_report=$(/usr/bin/env -i /usr/bin/python3 -IB - ''' + shlex.quote(str(KEEPER_PATH.parent.parent)) + r''' "${AGENT_BOX_AGY_STATE:-0}" <<'PY'
import sys

sys.path.insert(0, sys.argv[1])
try:
    from agent_box import agy
    from agent_box.errors import AgentBoxError
except ImportError:
    print("missing runtime support (run agent-box update and restart the box)")
    sys.exit(0)

try:
    agy.check_local_image_mounts()
    version, _ = agy.probe_image()
    has_state = sys.argv[2] == "1" and agy.state_mounted()
    print(version, "(persistent workspace state)" if has_state else "(no workspace state)")
except AgentBoxError as exc:
    print(exc)
PY
)
printf "%-20s %s\n" "agy:" "$agy_report"
printf "%-20s %s\n" "bun:" "$(bun --version)"
printf "%-20s %s\n" "python:" "$(python --version 2>&1)"
printf "%-20s %s\n" "uv:" "$(uv --version)"
printf "%-20s %s\n" "mise:" "$(mise --version)"
printf "%-20s %s\n" "git:" "$(git --version)"
printf "%-20s %s\n" "git user:" "$(git config --global user.name) <$(git config --global user.email)>"
printf "%-20s %s\n" "gh:" "$(gh --version | head -1)"
printf "%-20s %s\n" "glab:" "$(glab version | head -1)"
printf "%-20s %s\n" "gh account:" "$(gh api user --jq .login 2>/dev/null || echo "not authenticated")"
# Only the tool groups this configuration asked for are checked. A group left
# out is a choice, and reporting it as missing would turn every deliberate
# omission into a fault.
has_group() { case ",${AGENT_BOX_TOOLS:-}," in *",$1,"*) return 0;; *) return 1;; esac; }

printf "%-20s %s\n" "tool groups:" "${AGENT_BOX_TOOLS:-(none)}"
python3 ''' + shlex.quote(str(KEEPER_PATH.with_name("podman_doctor.py"))) + r'''
if has_group freehand; then
  freehand_report=$(/usr/bin/env -i /usr/bin/python3 -IB - ''' + shlex.quote(str(KEEPER_PATH.parent.parent)) + r''' <<'PY'
import sys

sys.path.insert(0, sys.argv[1])
from agent_box import freehand
from agent_box.errors import AgentBoxError

try:
    freehand.check_image()
    print(freehand.IMAGE_VERSION)
except AgentBoxError as exc:
    print(exc)
PY
  ) || freehand_report="could not verify workspace Freehand"
  printf "%-20s %s\n" "freehand:" "$freehand_report"
fi
if has_group analysis; then
  printf "%-20s %s\n" "shellcheck:" "$(shellcheck --version | sed -n 's/^version: //p')"
  printf "%-20s %s\n" "jscpd:" "$(jscpd --version 2>/dev/null || echo MISSING)"
fi
if has_group kubernetes; then
  printf "%-20s %s\n" "yq:" "$(yq --version)"
  printf "%-20s %s\n" "kubectl:" "$(kubectl version --client 2>/dev/null | head -1)"
  printf "%-20s %s\n" "helm:" "$(helm version --short)"
fi
if has_group skopeo; then
  printf "%-20s %s\n" "skopeo:" "$(skopeo --version)"
fi
if has_group aws; then
  printf "%-20s %s\n" "aws:" "$(aws --version)"
fi
echo
if has_group virtualization; then
  printf "%-20s %s\n" "qemu-x86:" "$(qemu-system-x86_64 --version | head -1)"
  printf "%-20s %s\n" "qemu-arm64:" "$(qemu-system-aarch64 --version | head -1)"
  if [[ -r /dev/kvm && -w /dev/kvm ]]; then
    echo "KVM device:          usable"
    rc=0; timeout 2 qemu-system-x86_64 -accel kvm -machine none -nodefaults -display none >/dev/null 2>&1 || rc=$?
    [[ "${rc}" -eq 124 ]] && echo "amd64 KVM:           OK" || echo "amd64 KVM:           FAILED (rc=${rc})"
  else
    echo "KVM device:          unavailable"
  fi
  rc=0; timeout 2 qemu-system-aarch64 -accel tcg -machine virt -cpu max -S -nodefaults -display none >/dev/null 2>&1 || rc=$?
  [[ "${rc}" -eq 124 ]] && echo "arm64 TCG:           OK" || echo "arm64 TCG:           FAILED (rc=${rc})"
  echo
fi
# Honors CLAUDE_CONFIG_DIR the same way agent_box.paths.CLAUDE_HOME does, so
# doctor inspects the directory Claude actually uses rather than assuming
# $HOME/.claude.
claude_home="${CLAUDE_CONFIG_DIR:-$HOME/.claude}"
printf "%-20s %s\n" "claude config:" "${claude_home}"
printf "%-20s %s\n" "codex home:" "${CODEX_HOME:-$HOME/.codex}"
echo
agent_skills="${AGENT_BOX_AGENTS_DIR:-$HOME/.agents}/skills"
if [[ -d "${agent_skills}" ]]; then
  broken=0; shared=0
  while IFS= read -r -d "" link; do
    if [[ ! -e "${link}" ]]; then echo "BROKEN agent skill: ${link} -> $(readlink "${link}")"; broken=1; fi
  done < <(find -H "${agent_skills}" -maxdepth 1 -type l -print0)
  # Claude's copies are only expected when the configuration asks for them;
  # an unlinked tree is a deliberate answer, not a fault.
  if [[ "${AGENT_BOX_CLAUDE_SKILL_LINKS:-1}" == "1" ]]; then
    while IFS= read -r -d "" skill; do
      [[ -f "${skill}/SKILL.md" ]] || continue
      name="$(basename -- "${skill}")"; claude_skill="${claude_home}/skills/${name}"
      if [[ ! -f "${claude_skill}/SKILL.md" ]]; then echo "MISSING Claude skill: ${claude_skill}"; broken=1; continue; fi
      agent_real="$(readlink -f -- "${skill}")"; claude_real="$(readlink -f -- "${claude_skill}")"
      if [[ "${agent_real}" != "${claude_real}" ]]; then echo "MISMATCH Claude skill: ${claude_skill} -> ${claude_real} (expected ${agent_real})"; broken=1; continue; fi
      shared=$((shared + 1))
    done < <(find -H "${agent_skills}" -mindepth 1 -maxdepth 1 -print0)
    [[ "${broken}" -eq 0 ]] && echo "shared agent skills: OK (${shared})"
  else
    [[ "${broken}" -eq 0 ]] && echo "shared agent skills: not linked into Claude (turned off in 'agent-box config')"
  fi
fi
echo
# The Vikunja integration is off by default, so "not exposed" is a normal
# answer here, not a fault. When it is on, the interesting question is not
# "is the file mounted" but "does a call actually reach the server", because
# The tracker command reads only the rendered, enabled connection subset.
if [[ -n "${AGENT_BOX_RUNTIME_CONFIG:-}" ]]; then
  agent-box tracker status || true
else
  echo "tracker:             not exposed (enable it with 'agent-box config')"
fi
echo
# Checked from inside the box, through the same kubeconfig and loopback
# forward an agent uses, so "OK" means kubectl here really reaches the cluster.
if [[ "${AGENT_BOX_K3S:-0}" == "1" ]]; then
  if ! command -v kubectl >/dev/null 2>&1; then
    echo "k3s cluster:         kubectl MISSING (turn on the kubernetes tool group and run 'agent-box build')"
  elif nodes="$(timeout 15 kubectl get nodes --no-headers 2>&1)"; then
    printf "%-20s %s\n" "k3s cluster:" "OK (${nodes//$'\n'/; })"
  else
    echo "k3s cluster:         FAILED"
    printf "  %s\n" "${nodes}"
  fi
elif [[ "${AGENT_BOX_K3S:-0}" == "nested" ]]; then
  echo "k3s cluster:         none in a nested box (k3s runs beside a box started on the host)"
else
  echo "k3s cluster:         disabled (turn on box.k3s in 'agent-box config')"
fi
'''


CLAUDE_MANAGEMENT_COMMANDS = frozenset({
    "agents", "attach", "auth", "auto-mode", "daemon", "doctor", "gateway", "install",
    "kill", "logs", "mcp", "plugin", "plugins", "project", "remote-control", "rc",
    "respawn", "rm",
    "self-hosted-runner", "setup-token", "stop", "ultrareview", "update", "upgrade",
})

# Claude 2.1.240 accepts a leading ``--model`` for these commands.  It does
# not do so for every command above: ``claude --model opus daemon status`` and
# ``claude --model opus logs ID`` start a session instead.  Keep this explicit
# rather than attempting to clone Claude's complete argument parser.
_CLAUDE_MODEL_PREFIX_MANAGEMENT_COMMANDS = frozenset({
    "agents", "auth", "auto-mode", "doctor", "gateway", "install", "mcp", "plugin",
    "plugins", "project", "remote-control", "rc", "setup-token", "ultrareview", "update",
    "upgrade",
})

_CLAUDE_INFORMATION_FLAGS = frozenset({"--help", "-h", "--version", "-v"})
_CLAUDE_BACKGROUND_FLAGS = frozenset({"--bg", "--background"})
CLAUDE_SAFE_MODE_ENV = "AGENT_BOX_CLAUDE_SAFE_MODE"


def is_claude_non_session_flag_invocation(rest: list[str]) -> bool:
    """Whether verified flag-only syntax dispatches without a Claude session.

    Only inspect arguments before ``--`` so a prompt such as ``--init-only``
    remains session input.  This intentionally covers only documented forms:
    information flags, ``--init-only``, and ``--bg/--background --exec``.
    """
    try:
        before_separator = rest[:rest.index("--")]
    except ValueError:
        before_separator = rest
    flags = frozenset(before_separator)
    if flags & _CLAUDE_INFORMATION_FLAGS or "--init-only" in flags:
        return True
    return bool(flags & _CLAUDE_BACKGROUND_FLAGS) and any(
        arg == "--exec" or arg.startswith("--exec=") for arg in before_separator
    )


def is_claude_session_invocation(rest: list[str]) -> bool:
    """Whether Claude will dispatch this argv to a session.

    This is deliberately a small dispatch table verified against Claude Code,
    not a reimplementation of its option parser.  ``import`` is excluded from
    the management set because supported builds start an interactive session
    which runs ``/import``.  A feature-disabled build exits before that session
    starts, but its invocation form remains session-oriented.
    """
    if not rest:
        return True
    if is_claude_non_session_flag_invocation(rest):
        return False
    first = rest[0]
    if first == "--":
        return True
    if not first.startswith("-"):
        return first not in CLAUDE_MANAGEMENT_COMMANDS

    # Claude documents this daemon-specific exception for aliases that put a
    # permission flag first.  No other leading option is inferred here.
    permission_flags = {
        "--dangerously-skip-permissions",
        "--allow-dangerously-skip-permissions",
    }
    if first in permission_flags:
        return not (len(rest) > 1 and rest[1] == "daemon")

    if first == "--model":
        command = rest[2] if len(rest) > 2 else ""
        return command not in _CLAUDE_MODEL_PREFIX_MANAGEMENT_COMMANDS
    if first.startswith("--model="):
        command = rest[1] if len(rest) > 1 else ""
        return command not in _CLAUDE_MODEL_PREFIX_MANAGEMENT_COMMANDS
    return True


def claude_batch_invocation(flags: list[str]) -> bool:
    return any(arg in {"-p", "--print", "--dry-run", "--yes"} or
               arg.startswith(("--print=", "--yes=")) for arg in flags)


def claude_safe_mode_invocation(agent: str, rest: list[str]) -> bool:
    if agent != "claude":
        return False
    flags = rest[:rest.index("--")] if "--" in rest else rest
    return "--safe-mode" in flags and is_claude_session_invocation(rest)


def claude_session_args(rest: list[str], browser: list[str], *, config, profiles, host_env=None) -> list[str]:
    """Insert variadic MCP options after the prompt and before any option separator."""
    separator = rest.index("--") if "--" in rest else len(rest)
    args = rest[:separator]
    if profiles and config.host.claude_skill_links:
        # CLAUDE_CODE_SIMPLE selects the same minimal session as --bare.
        env = host_env if host_env is not None else forwarded_user_values(config, os.environ)
        simple = config.box.env.set.get("CLAUDE_CODE_SIMPLE", env.get("CLAUDE_CODE_SIMPLE", ""))
        if simple.lower() not in {"1", "true", "yes", "on"}:
            args = funes.claude_arguments(args, profiles)
    return [*args, *browser, *rest[separator:]]


@contextmanager
def separate_agent_proxy():
    """Keep inherited CLI credentials out of Podman's implicit container environment."""
    names = (AGENT_PROXY_FILE,)
    if os.environ.get(AGENT_PROXY_ACTIVE) == "1":
        names += (*AGENT_PROXY_VARIABLES, AGENT_PROXY_ACTIVE)
    inherited = {name: os.environ.pop(name) for name in names if name in os.environ}
    try:
        yield inherited
    finally:
        os.environ.update(inherited)


def runtime_main(args: list[str], script_dir: Path, options: LaunchOptions | None = None,
                 *, api_provider: str = "", before_launch=None) -> None:
    with separate_agent_proxy() as inherited_proxy:
        def attempt():
            try:
                _runtime_main(args, script_dir, options, api_provider=api_provider, inherited_proxy=inherited_proxy,
                              before_launch=before_launch)
            except HerdrStateUnavailable as exc:
                if herdr.recovering():
                    raise
                warn(f"{exc}; starting an ordinary tmux session")
                _runtime_main(args, script_dir, options, api_provider=api_provider, inherited_proxy=inherited_proxy,
                              desktop_recovery=False)

        # A lost race is raised before any provider starts, so the launch can simply start over.
        retried(attempt, LaunchRaced, warn)


def freehand_arguments(config, connection, call, rest, cwd, *, container=False):
    """Refuse a mismatched account before handing a key to Podman or tmux."""
    if call.resume is None or call.info:
        return rest
    route = None
    if connection:
        route = freehand.external_route(config.agents.external_apis[connection])
        if container and config.box.network.mode != "host":
            route.url = container_tracker_url(route.url)
    return freehand.resume_arguments(call, name=connection, route=route, cwd=cwd, original=rest)


def _runtime_main(
    args: list[str], script_dir: Path, options: LaunchOptions | None = None,
    *, api_provider: str, inherited_proxy: dict[str, str], desktop_recovery: bool = True,
    before_launch=None,
) -> None:
    from .mounts import MountError, parse_mount_arg, plan_mounts

    options = options or LaunchOptions()
    host_podman.require()
    if not (script_dir / "Containerfile").is_file():
        raise AgentBoxError(f"Containerfile not found: {script_dir / 'Containerfile'}")
    if not shutil.which("git"):
        # Not fatal, but the failure it causes is invisible: workspace
        # resolution falls back to the current directory, so the box quietly
        # gets a subdirectory of the project instead of the repository root.
        warn("git not found on the host: the workspace root falls back to the "
             "current directory instead of the repository root")
    workspace = resolved_workspace(options.workspace)
    try:
        extra_mounts = plan_mounts([parse_mount_arg(spec) for spec in options.mounts])
    except MountError as exc:
        raise AgentBoxError(str(exc)) from exc

    options, requested = nested_launch_options(options)
    existing = existing_workspace_spec(workspace, options, script_dir,
                                       plain_launch=not args and not api_provider)
    config = launch_config(options, box_policy=existing.creation_config._box_policy if existing else None)
    agent, rest = config.agents.default, args
    if args and args[0] in BOX_COMMANDS:
        agent, rest = args[0], args[1:]
    if agent not in BOX_COMMANDS:
        raise AgentBoxError(f"unsupported agent '{agent}'; expected {', '.join(LAUNCH_AGENTS)}")
    check_codex_remote_notifications(agent, rest, config, os.environ)
    if api_provider:
        from .external_launch import selected_model
        selected_model(config, api_provider, agent, rest)
    runtime_state = workspace_runtime_state(workspace)
    requested_mcode_profile = None
    if agent == "mcode":
        mcode.check_lifetime(rest)
        mcode.check_bundled_command(rest)
        # Reject invalid profiles before preparing any box-scoped resources.
        literals = {k: v for k, v in config.box.env.set.items()
                    if k not in herdr.PRIVATE_ENV and k not in notify_module.PRIVATE_KEYS and k not in SESSION_ENV}
        settings = forwarded_user_values(config, os.environ) | literals
        data = {} if api_provider else mcode.workspace_environment(rest, settings, cwd=workspace.container_cwd,
                                           explicit=mcode_explicit_env(config, options))
        literals.pop("MAVIS_DATA_DIR", None)
        literals.pop("__MAVIS_RUNTIME_MANAGED", None)
        if mcode.PROFILE_DIR_ENV in data:
            requested_mcode_profile = paths.mcode_profile_name(Path(data[mcode.PROFILE_DIR_ENV]))
    if options.freehand_state and agent not in {"freehand", "shell"}:
        warn("--freehand-state ignored: it applies only to freehand or shell")
        options = replace(options, freehand_state=False)
    freehand_call = freehand.check_command(rest) if agent == "freehand" else None
    requested_freehand = options.freehand_state or bool(freehand_call and not freehand_call.info)
    if requested_freehand and inside_box() and KEEPER_PATH.is_file():
        if getattr(config, "_freehand_state_mounted", False) is not True:
            raise AgentBoxError(freehand.STATE_UNAVAILABLE)
        freehand.check_local_mounts(require_state=True)
    has_freehand = requested_freehand if existing is None else existing.freehand_state
    if has_freehand and agent not in {"freehand", "shell", "doctor"}:
        raise AgentBoxError("This box shares the Freehand home. Save active sessions and run agent-box stop "
                            "before launching another agent.")
    if requested_freehand and not has_freehand:
        raise AgentBoxError(freehand.STATE_UNAVAILABLE)
    if (freehand_call or requested_freehand) and not config.box.tools.groups["freehand"]:
        raise AgentBoxError(freehand.ENABLE_HINT)
    freehand_connection = api_provider if freehand_call else ""
    if freehand_call:
        rest = freehand_arguments(config, freehand_connection, freehand_call, rest, workspace.container_cwd,
                                  container=True)
    config._freehand_state = requested_freehand
    config._freehand_state_mounted = has_freehand
    config._mcode_profile = requested_mcode_profile if agent == "mcode" else None
    agy_call = agy.invocation(rest) if agent == "agy" else None
    if agy_call:
        agy.check_bundled_command(rest)
    if existing is not None:
        has_agy_state = (
            paths.CONTAINER_AGY_ROOT in existing.binds
            and existing.binds[paths.CONTAINER_AGY_ROOT] == (agy_state_root(STATE_ROOT, runtime_state.root.name), False)
        )
    else:
        has_agy_state = True
    config._agy_state_mounted = has_agy_state
    admits_mcode = mcode_runtime_admitted(config, agent)
    admits_agy = agy_runtime_admitted(config, agent)
    if existing is not None:
        if admits_agy:
            agy.check_image_mounts(existing.binds)
        if admits_mcode:
            mcode.check_image_mounts(existing.binds)
        if not information_invocation(agent, rest):
            def profile_missing(profile):
                profile_target = paths.mcode_profile_home(profile)
                auth_src, _ = _mcode_auth_source(profile)
                return (existing.binds.get(profile_target) != (mcode_root / profile, False)
                        or (auth_src is not None and existing.binds.get(profile_target / "auth") != (auth_src, False)))

            mcode_root = mcode_state_root(STATE_ROOT, runtime_state.root.name)
            missing_state = []
            if not has_agy_state:
                missing_state.append("Antigravity state")
            default_missing = profile_missing("default")
            if default_missing:
                missing_state.append("MiniMax profile default")
            named_missing = (
                requested_mcode_profile
                if (agent == "mcode" and requested_mcode_profile and requested_mcode_profile != "default"
                    and profile_missing(requested_mcode_profile))
                else None
            )
            if missing_state or named_missing:
                workspace_arg = str(workspace.host_root) if options.workspace else ""
                stop = herdr.launcher_command(False, workspace_arg, "stop")
                relaunch_args = (
                    (agent, "--profile", named_missing)
                    if agent == "mcode" and named_missing
                    else (agent,)
                )
                relaunch = herdr.launcher_command(False, workspace_arg, *relaunch_args)
                required = (
                    (agent == "agy" and not has_agy_state)
                    or (agent == "mcode" and requested_mcode_profile == "default" and default_missing)
                    or named_missing is not None
                )
                if missing_state:
                    details = [*missing_state, *([f"MiniMax profile {named_missing}"] if named_missing else [])]
                    message = (
                        f"This box lacks forwarded login mounts ({', '.join(details)}). "
                        f"Save active sessions, run `{stop}`, then relaunch with `{relaunch}`."
                    )
                else:
                    message = (
                        f"This box does not mount MiniMax profile {named_missing!r}. "
                        f"Save active sessions, run `{stop}`, then relaunch with `{relaunch}`."
                    )
                if required:
                    raise AgentBoxError(message)
                warn(message)
    fresh_codex = agent == "codex" and host_interactive_invocation("codex", herdr.codex_storage_args(rest), fresh=True)
    remote = (remote_control_invocation(agent, rest, options, api_provider=api_provider)
              and getattr(config.agents, agent).remote_control)
    codex_remote = agent == "codex" and remote
    scoped_git = fresh_codex and config.workflow.enabled
    with workspace_transition_lock(workspace):
        host_k3s.inherit(config, options, runtime_state.root)
        if existing is None:
            host_k3s.verify(config, runtime_state.root)
            herdr.restrict_recovery_snapshots(config)
        herdr.check_admitted_access(config)
    nested = list(dict.fromkeys(requested + withhold_from_nested_box(config)))
    errors = config.box.validate()
    if errors:
        raise AgentBoxError(errors[0])
    if existing is None:
        if config.box.links.enabled:
            # The socket directory is part of the box's mounts, so forwarding is settled before they are planned.
            try:
                links.prepare_directory(workspace_identity(workspace))
            except (OSError, ValueError) as exc:
                withhold_box_features(config, ("links",))
                config._missing_snapshots = ["links"]
                nested.append(f"this box starts without host link forwarding: {exc}; open displayed links manually")
        # Creation repeats this under its lock; an unreadable record is known now.
        last_box_config(runtime_state, config, require_readable=True)
        prepare_network(config)
        if config.box.k3s.enabled:
            k3s.check_start(runtime_state.root, config.box.k3s, workspace.host_root)
            if port := host_k3s.kept_api_port(runtime_state.root, config.box.k3s, workspace.host_root):
                network_arguments(config, port)

    def render_binds(launcher):
        return workspace_binds(workspace, extra_mounts, launcher, config, runtime_state,
                               check_mcode=admits_mcode, check_agy=admits_agy)

    def admit_binds(binds):
        event_directory = runtime_state.notify_events if paths.CONTAINER_NOTIFY_EVENTS in binds else None
        if freehand_call or has_freehand:
            freehand.check_image_mounts(binds)
        protect_mounts(binds, notify_workspace_source=event_directory, freehand_state=has_freehand)
        if existing is None:
            box_workflow_seed(binds, workspace, config, scoped_handoffs=scoped_git and not codex_remote)

    admit_binds(existing.binds if existing is not None else render_binds(script_dir))
    if before_launch:
        before_launch()
    ensure_state_dirs()
    ensure_refresh_token()
    proxy = agent_proxy_environment(config, inherited_proxy) if agent != "doctor" else {}
    if desktop_recovery:  # A retry already prepared repository guidance.
        prepare_repository_guidance(config, workspace, agent, rest)
    # Reserve private host paths even before Desktop or a sibling container starts.
    if existing is None:
        bundle = runtime_bundle.prepare(script_dir, STATE_ROOT / "runtime/launcher", managed=True)
        # Integrations written since the first check decide some of these mounts.
        binds = render_binds(bundle)
    else:
        binds = existing.binds
        if common := linked_common_directory(workspace):
            required = ((common, "this worktree's Git metadata"),
                        (_inherited_project_file(workspace), "the current inherited project settings and tracker binding"))
            for path, description in required:
                if path is None:
                    continue
                covering = next((parent for parent in (path, *path.parents) if parent in binds), None)
                if covering is None or binds[covering][0] != covering or covering.is_file() and _replaced_bind(existing, covering):
                    warn(f"the running box does not see {description} at {path}. Leave its sessions, run "
                         f"'{shlex.join(['agent-box', '--workspace', str(workspace.host_root), 'stop'])}' and start again.")
                    break
    admit_binds(binds)
    # Joining a running workspace never consults or replaces its image.
    information = information_invocation(agent, rest)
    profiles = None
    if config.agents.funes or paths.CONTAINER_FUNES in binds:
        ordinary = agent in LAUNCH_AGENTS and not information and host_interactive_invocation(agent, rest, batch=True)
        if config.agents.funes and ordinary:
            lifetime = existing.profile_env if existing else {"CODEX_HOME": str(CODEX_HOME), "CLAUDE_CONFIG_DIR": str(CLAUDE_HOME)}
            profiles = funes.profile_paths(workspace.container_cwd, lifetime, forwarded_user_values(config, os.environ),
                                           config.box.env.set)
        for problem in funes.launch(config.agents.funes, agent if ordinary else None, binds=binds, profiles=profiles,
                                    settings=config, running=existing.mount_inspection if existing else None):
            warn(problem)
    selected_image = (existing.image if existing is not None else
                      ensure_workspace_image(script_dir, config, allow_pull=not information))
    if (config.box.network.mode != "default" or config.box.network.ports or config.box.network.host_ports
            or config.box.k3s.enabled and config.box.k3s.ports):
        for line in networking.summary(config.box.network, config.box.k3s):
            print("agent-box: " + line, file=sys.stderr)
    # Every launch, not only box creation: joining a running box with the
    # switch on and no socket leaves box identity unchanged and would say nothing.
    from .external_config import model_warnings
    mcode_auth_warnings = []
    if not inside_box() and not information:
        for profile in mcode.forwarded_profiles(extra_profiles=_requested_mcode_profiles(config)):
            auth_src, auth_reason = _mcode_auth_source(profile)
            if auth_src is None and auth_reason:
                auth_path = paths.mcode_profile_home(profile) / "auth"
                mcode_auth_warnings.append(
                    f"MiniMax profile {profile!r} auth directory {auth_path} was not forwarded: {auth_reason}"
                )
    session = bool(os.environ.get("AGENT_BOX_RUNTIME_CONFIG"))
    for problem in (ineffective(config, options.overrides, session=session) + audio_warnings(config) + nested
                    + k3s_warnings(config) + tool_warnings(config) + model_warnings(config) + mcode_auth_warnings):
        warn(problem)

    desktop_created = desktop_launch(config, agent, rest) if desktop_recovery else None
    # A failed admission can indicate a writable launcher bundle. Retrying
    # must use the ordinary provider path without loading any Desktop helper.
    herdr_terminal = bool(desktop_created)
    if herdr_terminal and not options.tmux:
        warn(herdr.direct_notice(agent, False, api_provider, str(workspace.host_root), rest,
                                 options=options, environment=(settings | data) if agent == "mcode" else None,
                                 mounts=existing.browser_mounts if existing else extra_mounts))
    herdr_key = uuid.uuid4().hex if desktop_created and options.tmux else None
    detachable = options.tmux and (agent not in {"mcode", "agy", "freehand"} or host_interactive_invocation(agent, rest))
    session = tmux_session(agent, runtime_state, key=herdr_key) if tmux_enabled(agent, detachable) else None
    if session is None:
        herdr_key = None
        herdr.require_recovery_terminal()
    # The session directory is already mounted; browser choice is per invocation.
    session_tools = browser_invocation(agent, rest)
    browser_problems = browser_warnings(config, agent) if session_tools else []
    for problem in browser_problems:
        warn(problem)
    browser_dir = (browser_session(config, workspace, runtime_state, agent)
                   if session_tools and config.box.browser.active() and not browser_problems else None)
    if browser_dir is not None:
        try:
            inherited = existing.browser_mounts if existing is not None else extra_mounts
            browser.prepare(browser_dir, workspace.host_root, workspace.cwd, inherited,
                            container=workspace_container_name(workspace), workspace=workspace_identity(workspace),
                            session=session.name if session else "")
        except (AgentBoxError, OSError) as exc:
            warn(f"browser unavailable: {exc}; starting without it")
            browser_dir = None
    personal_dir = None
    if session_tools and config.host.personal_browser.enabled and agent != "freehand":
        try:
            desktop, notice = personal_browser.prepare(config.host.personal_browser)
            print(f"agent-box: personal browser: {notice}", file=sys.stderr)
            personal_dir = browser_session_root(runtime_state) / browser_session_id(agent)
            inherited = existing.browser_mounts if existing is not None else extra_mounts
            browser.prepare(personal_dir, workspace.host_root, workspace.cwd, inherited,
                            container=workspace_container_name(workspace), workspace=workspace_identity(workspace),
                            session=session.name if session else "", desktop=desktop)
        except (AgentBoxError, OSError) as exc:
            warn(f"personal browser unavailable: {exc}")
            personal_dir = None
    extra_env = []
    off = notify_module.NOTIFY_OFF_ENV
    if getattr(config, "_launch", {}).get("notify") is False:
        extra_env.append(f"{off}=1")
    elif agent == "codex" and off not in config.box.env.set and (inherited_off := os.environ.get(off)):
        extra_env.append(f"{off}={inherited_off}")
    snapshot = session_runtime(config, runtime_state=runtime_state, freehand_connection=freehand_connection,
                               binds=binds, workspace=workspace)
    snapshot_root, snapshot_destination, _ = tracker_mounts(config, runtime_state)[0]
    snapshot_target = snapshot_destination / snapshot.relative_to(snapshot_root)
    workflow_env = [f"AGENT_BOX_RUNTIME_CONFIG={snapshot_target}"]
    if config.tracker.enabled or config.workflow.enabled:
        workflow_env.append(f"AGENT_BOX_WORKFLOW_STATE={CONTAINER_WORKFLOW_STATE}")

    agy_git = (agent == "agy" and not os.environ.get("AGENT_BOX_RUNTIME_CONFIG")
               and config.workflow.enabled
               and config.agents.agy.workflow_permissions and agy.workflow_git_candidate(rest))
    # Read native rules only after the admitted workspace profile has been reconciled.
    agy_reads = agent == "agy" and not api_provider and agy_settings.session_candidate(config, rest)
    pane_git = session is not None and agent == "codex" and config.workflow.enabled
    herdr_rollback = ExitStack()
    started_cluster = None
    shell_proxy = None
    if agent == "shell" and proxy:
        path = runtime_state.launch_env / f"{snapshot.parent.name}.env.json"
        shell_proxy = (path, proxy)
        proxy = {AGENT_PROXY_FILE: str(CONTAINER_LAUNCH_ENV / path.name)}
    try:
        credentials, notification_proxy = session_notifications(config, agent, rest) if session_tools else (None, "")
        notification_env = {}
        codex_no_daemon = agent == "codex" and (
            herdr_terminal or codex_notification_session(config, rest, os.environ, granted=bool(credentials))
        )
        probe_local_codex = codex_no_daemon and not (codex_remote or api_provider)
        if agent == "codex" and not (probe_local_codex or codex_remote):
            credentials = codex_control_credentials(credentials)
        if agent == "shell":
            command = ["bash", "--login", *rest]
        elif agent == "doctor":
            print(browser.diagnose() if config.box.browser.active() else
                  "browser: disabled (enable Workspace box > Browser in agent-box config)", flush=True)
            # Pass host-verified launch details to the script inside the box.
            extra_env = [
                *extra_env,
                f"{BROWSER_ENABLED_ENV}={'1' if config.box.browser.active() else '0'}",
                # A joined nested box already carries k3s off in its policy.
                f"AGENT_BOX_K3S={'nested' if inside_box() else '1' if config.box.k3s.enabled else '0'}",
                f"{CLAUDE_SKILL_LINKS_ENV}={'1' if config.host.claude_skill_links else '0'}",
                f"{IMAGE_TOOLS_ENV}={','.join(config.box.tools.enabled_groups())}",
                f"AGENT_BOX_IMAGE={existing.image if existing else IMAGE}",
                f"AGENT_BOX_AGY_STATE={'1' if has_agy_state else '0'}",
            ]
            command = ["bash", "-c", DOCTOR_SCRIPT]
        elif agent == "claude":
            if is_claude_session_invocation(rest):
                browser_args = browser_claude_args(browser_dir)
                browser_args += browser_claude_args(personal_dir, server_name=personal_browser.SERVER)
                command = ["claude", *claude_session_args(permission_args(agent, rest, config), browser_args,
                                                          config=config, profiles=profiles if not inside_box() else None)]
            else:
                command = ["claude", *rest]
        elif agent == "mcode":
            browsers = {name: browser.box_client(directory) for name, directory in
                        ((BROWSER_MCP_SERVER_NAME, browser_dir), (personal_browser.SERVER, personal_dir)) if directory}
            command = mcode_bridge.command([mcode.BINARY, *permission_args(agent, rest, config)], browsers,
                                            container=True, notifications=bool(credentials),
                                            desktop=bool(herdr_key),
                                            skills=mcode_bridge.shared_skills() if session_tools else None)
        elif agent == "freehand":
            warn(freehand.BOX_NOTICE)
            command = [freehand.BINARY, *rest]
        elif agent == "agy":
            command = [agy.BINARY, *permission_args(agent, rest, config)]
        elif agent == "codex":
            command = codex_command(rest, config, browser_dir, api_provider=api_provider)
            command[1:1] = [arg for override in browser_codex_overrides(
                personal_dir, server_name=personal_browser.SERVER) for arg in ("-c", override)]
        else:
            raise AgentBoxError(f"No workspace command for {agent}")
        if existing is None:
            # The sidecar port enters the box identity, but its bind plan is already final.
            started_cluster = prepare_k3s(config, workspace, runtime_state, allow_pull=not information)
            spec = workspace_container_spec(workspace, extra_mounts, bundle, config, options.kvm, image=selected_image,
                                            scoped_handoffs=scoped_git and not codex_remote, binds=binds,
                                            cluster_start=started_cluster, check_mcode=admits_mcode, check_agy=admits_agy)
        else:
            spec = replace(existing, check_mcode=admits_mcode, check_agy=admits_agy)
        # Herdr must compare the original native policy before setup can change it.
        setup_agy = (not herdr.recovering() and has_agy_state
                     and not (agy_call and agy_call.read_only))
        if not information and (setup_agy or (agy_call and not agy_call.info)):
            spec = replace(spec, setup_agy=setup_agy,
                           requires_agy_profile=bool(agy_call and not agy_call.info),
                           agy_conversation=bool(agy_call and agy_call.conversation))
        if herdr_terminal:
            herdr.validate_shape(spec)
        git_env = box_git_environment(config) if scoped_git or pane_git else {}

        provider_gate = None
        launch_command = command
        codex_environment = None
        ordinary_tmux = session is not None and not herdr_key

        def prepare_local_codex(container_id=None):
            nonlocal launch_command, codex_environment, credentials
            if not probe_local_codex or codex_environment is not None:
                return
            codex_environment = invocation_env(config, agent, proxy=proxy, tmux=ordinary_tmux,
                                               inherited_proxy=inherited_proxy)
            invocation, process_env = codex_environment
            # Use the admitted box and the same PATH override as the pane.
            path_flags = [f"--env={item}" for item in invocation if item.partition("=")[0] == "PATH"]
            launch_command = herdr.codex_args(launch_command, env=process_env, probe_prefix=[
                "podman", "exec", f"--workdir={workspace.container_cwd}", *path_flags, container_id or spec.admitted_id or spec.name,
            ])
            credentials = codex_control_credentials(credentials, launch_command)

        @contextmanager
        def prepare_notifications(container_id):
            prepare_local_codex(container_id)
            executable = shutil.which("podman")
            origin = notification_origin(workspace, agent, session, container=container_id,
                                         executable=str(Path(executable).resolve()) if executable else "",
                                         provider_remote=remote or native_remote_control_flag(agent, rest))
            with notify_service.launch(origin, credentials, proxy=notification_proxy) as grant:
                notification_env.update(grant)
                yield

        def box_invocation():
            nonlocal provider_gate
            roots = box_workflow_storage(config, rest, spec, workspace.cwd, git_env) if scoped_git else []
            box_shell = {}
            agy_dir = (agy_workflow_git(config, workspace.cwd, box_git_environment(config), spec=spec, box_shell=box_shell)
                       if agy_git else None)
            prepare_local_codex()
            command = launch_command
            pane_env = None
            if roots and not codex_remote:
                command = [command[0], *(arg for path in roots for arg in ("--add-dir", str(path))), *command[1:]]
            if agent == "agy":
                if agy_dir is not None:
                    command = [command[0], *agy.workflow_git_args(command[1:], agy_dir)]
                browsers = {name: browser.box_client(directory) for name, directory in
                            ((BROWSER_MCP_SERVER_NAME, browser_dir), (personal_browser.SERVER, personal_dir)) if directory}
                settings_path = None
                if agy_reads:
                    report = []
                    settings_path = agy_settings.session_settings(config, rest, snapshot, spec=spec,
                                                                  target=snapshot_target, report=report)
                    for problem in report:
                        warn(problem)
                command = agy_bridge.command(command, browsers, container=True, settings=settings_path, remote=remote)
                if config.box.links.enabled and agy_call.command == "login" and not agy_call.read_only:
                    command = [*BOX_HELPER, "_session", "agy", "--login-links", *command]
            prefix = []
            if api_provider:
                # Restore pane or direct settings before resolving the named
                # connection so a user overlay cannot replace its account.
                command = external_command(command, agent, api_provider, container=True, codex_no_daemon=codex_no_daemon)
            elif remote:
                prefix = remote_control_command([], agent, config, container=True, fallback_roots=roots,
                                                codex_no_daemon=codex_no_daemon,
                                                wait_for_connection=options.overrides.get("remote-control") is True)
            if agent == "agy" and notification_env and interactive_terminal(agent, rest) and not (prefix or herdr_key):
                prefix = [*BOX_HELPER, "_session", "agy", "--notify-only"]
            handoff_dir = roots[0] if roots and not codex_remote else ""
            pane_workflow = [*workflow_env, f"{workflow_state.HANDOFF_DIR_ENV}={handoff_dir}"]
            invocation, process_env = codex_environment or invocation_env(
                config, agent, proxy=proxy, tmux=ordinary_tmux, inherited_proxy=inherited_proxy,
            )
            if freehand_connection:
                invocation = [item for item in invocation if not freehand.provider_key(item.partition("=")[0])]
                freehand_key = freehand.bind_key(config, freehand_connection, process_env)
                invocation.append(freehand_key)
            if agent == "freehand" and browser_dir is not None:
                process_env[browser.FREEHAND_SOCKET] = str(browser_dir / "mcp.sock")
                invocation.append(browser.FREEHAND_SOCKET)
            process_env.update(notification_env)
            invocation = [*invocation, *notification_env]
            if agy_dir is not None:
                selected = box_shell | forwarded_user_values(config, process_env) | config.box.env.set
                shell = agy_workflow_shell(selected, spec=spec)
                invocation.extend(f"{name}={value}" for name, value in shell.items())
            # The first client seeds the shared server. Only TERM belongs
            # there. Deliver the rest to this pane after tmux starts it.
            terminal_env = [item for item in invocation if item.startswith("TERM=")]
            if agent == "mcode":
                invocation = [item for item in invocation if item not in data
                              and item not in {"MAVIS_DATA_DIR", "__MAVIS_RUNTIME_MANAGED"}]
                if not session:
                    process_env.update(data)
                    invocation.extend(data)
                    owned = {item.partition("=")[0] for item in [*extra_env, *pane_workflow]}
                    owned.update(data)
                    owned.update(proxy)
                    overlay = {k: v for k, v in literals.items() if k not in owned}
                    if overlay:
                        path = session_environment_path(agent, runtime_state.launch_env)
                        pane_env = (path, None, overlay)
                        runner = CONTAINER_LAUNCHER_ROOT / "agent_box" / HOST_SESSION_RUNNER.name
                        command = ["/usr/bin/python3", "-I", "-S", str(runner), "--overlay-direct",
                                   str(CONTAINER_LAUNCH_ENV / path.name), *command]
            # Notification and workflow settings are per invocation.
            policy = [*extra_env, *pane_workflow]
            if herdr_terminal and os.environ.get("TERM_PROGRAM") == "ghostty":
                policy.append("TERM_PROGRAM=ghostty")
            invocation = [item for item in invocation + policy if item.partition("=")[0] not in herdr.PRIVATE_ENV]
            command = [*prefix, *command]
            if claude_safe_mode_invocation(agent, rest):
                marker = f"{CLAUDE_SAFE_MODE_ENV}=1"
                if session is None:
                    invocation.append(marker)
                else:
                    # The shared tmux server keeps its first client's environment.
                    command = ["env", marker, *command]
            if session is not None:
                announce_existing_sessions(spec.name)
                if pane_git:
                    selected_git = {k: v for k, v in git_env.items() if k.startswith("GIT_")}
                    process_env = {**process_env, **selected_git}
                    invocation = [item for item in invocation if not item.startswith("GIT_")] + list(selected_git)
                route_env = {}
                for item in invocation:
                    key, sep, val = item.partition("=")
                    if sep or key in process_env:
                        route_env[key] = val if sep else process_env[key]
                if freehand_connection:
                    process_env.pop(freehand_key)
                if agent == "mcode":
                    route_env.update(literals | data)
                if agent != "shell":
                    route_env.update(proxy)
                route_env.update(item.split("=", 1) for item in policy if "=" in item)
                invocation = terminal_env
                if herdr_key:
                    if not api_provider:
                        route_env[herdr.RUN_ENV] = f"{agent}/{herdr_key}"
                    provider_gate = herdr.start_record(herdr_key, agent, workspace, config, options, rest, api_provider,
                                                       created_ms=desktop_created, spec=spec,
                                                       workflow_dirs=(agy_dir,) if agy_dir else roots if not codex_remote else (),
                                                       route_env=route_env)
                    herdr_rollback.callback(herdr.cancel_box_start, provider_gate)
                    herdr_rollback.callback(herdr.retire, agent, herdr_key)
                    command = [*BOX_HELPER, "_herdr-start", agent, herdr_key, *command]
                    command = [*BOX_HELPER, "_herdr-pane", agent, herdr_key, *command]
                else:
                    if agent == "shell":
                        command = ["env", "-u", AGENT_PROXY_ACTIVE, "-u", AGENT_PROXY_FILE,
                                   *(f"{name}={value}" for name, value in proxy.items()), *command]
                    path = session_environment_path(session, runtime_state.launch_env)
                    source = str(CONTAINER_LAUNCH_ENV / path.name)
                    pane_env = (path, session, route_env)
                    runner = CONTAINER_LAUNCHER_ROOT / "agent_box" / HOST_SESSION_RUNNER.name
                    # Their image probes provide the baseline instead of the shared tmux server.
                    mode = [] if agent in {"mcode", "agy", "freehand"} else ["--overlay-git" if pane_git else "--overlay"]
                    command = ["/usr/bin/python3", "-I", "-S", str(runner), *mode, source, *command]
                command = session.wrap(command, environment=() if herdr_key else pane_workflow)
                notify_service.mark_pane(command, session.name, credentials, notification_env)
            return command, invocation, process_env, pane_env

        bridge = not inside_box() and interactive_terminal(agent, rest)
        launch_args = {"clipboard_input": True} if bridge else {}
        if not inside_box() and not information:
            launch_args["sync_logins"] = True
            if config.workflow.enabled:
                def check_candidates(agy_status, agy_root, mcode_root=None):
                    from . import workflow
                    return workflow.candidate_warnings(
                        config, agy_login_status=agy_status, agy_state_root=agy_root, mcode_state_root=mcode_root,
                        speed_environment=_workspace_speed_environment(
                            config, agent, freehand_connection=freehand_connection),
                    )
                launch_args["check_candidates"] = check_candidates
        bundled = BUNDLED_AGENTS.get(agent)
        if bundled:
            launch_args["image_probe"] = bundled.check_image
            launch_args["tty"] = bundled.use_tty(rest, stderr_terminal=sys.stderr.isatty())
        if herdr_key:
            def box_started(_process):
                herdr.admit_box_provider(provider_gate, herdr_key, workspace.cwd)
                herdr.confirmed_start(agent, herdr_rollback)
                if not herdr.recovering():
                    herdr.publish_initial(herdr_key, agent, workspace, options)
            launch_args["on_started"] = box_started
            launch_args["cancel_start"] = herdr_rollback.close
        if shell_proxy is not None:
            launch_args["shell_proxy"] = shell_proxy
        if fresh_codex and not scoped_git:
            source, _ = spec.binds.get(CONTAINER_WORKFLOW_STATE, (None, True))
            codex_workflow_storage(config, rest, workspace.cwd, source, destination=CONTAINER_WORKFLOW_STATE, writable=False)
        if credentials:
            if spec.binds.get(paths.CONTAINER_NOTIFY_EVENTS) == (spec.runtime_state.notify_events, True):
                launch_args["prepare_notifications"] = prepare_notifications
            else:
                warn("This workspace box has no notification event socket. Stop it and relaunch to enable Telegram notices.")
        if scoped_git or agy_git or agy_reads or herdr_terminal or probe_local_codex or "prepare_notifications" in launch_args:
            try:
                rc = launch_in_workspace_container(spec, workspace, prepare_invocation=box_invocation, **launch_args)
            finally:
                if herdr_terminal:
                    herdr.clear_status()
        else:
            command, invocation, process_env, pane_env = box_invocation()
            if pane_env is not None:
                launch_args["pane_env"] = pane_env
            rc = launch_in_workspace_container(spec, workspace, command, invocation, process_env, **launch_args)
        if session is not None:
            crashed = herdr_key and herdr.recorded_exit(session.status_path)
            if herdr_key and crashed is None:
                # A lost exec or a destroyed box cannot leave a provider exit code.
                current = inspect_workspace_container(spec.name)
                crashed = (rc != 0 or not current or current.get("State", {}).get("Status") != "running"
                           or session.name not in tmux_sessions(spec.name, strict=True, desktop=True))
            rc = session.finish(spec.name, rc, workspace_root=str(workspace.host_root), api_provider=api_provider)
    except BaseException as exc:
        herdr_rollback.close()
        if started_cluster is not None and started_cluster.rollback:
            # Planning can refuse a replacement after the port and sidecar
            # were prepared, before there is a box for exec cleanup to own.
            try:
                with workspace_transition_lock(workspace):
                    release_k3s(workspace, config, runtime_state, failed_start=started_cluster)
            except (AgentBoxError, OSError, subprocess.SubprocessError) as cleanup_error:
                warn(f"could not release the workspace cluster: {cleanup_error}")
        # plan_mounts rejects contradictory --mount requests here; that is a
        # user error and must print as one, not as a traceback.
        if isinstance(exc, MountError):
            raise AgentBoxError(str(exc)) from exc
        raise
    if session is not None and crashed:
        rc = herdr.recover_crash(herdr_key, rc)
    raise SystemExit(shell_status(rc))


def resolved_workspace(override: str = "") -> Workspace:
    try:
        return resolve_workspace(override=override)
    except (NotADirectoryError, ValueError) as exc:
        raise AgentBoxError(str(exc)) from exc


def running_workspace_container(workspace: Workspace, *, container_id=None) -> str:
    name = container_id or workspace_container_name(workspace)
    current = inspect_workspace_container(name)
    require_workspace_launchable(current)
    if workspace_box_recreatable(current) or not current.get("Id") or (container_id and current["Id"] != container_id):
        raise AgentBoxError("no running agent-box container for this workspace")
    return current["Id"]


def choose_session(sessions: list[str], wanted: str | None, *, location: str = "this workspace's box") -> str:
    if not sessions:
        raise AgentBoxError(f"{location} has no detachable sessions")
    if wanted is not None:
        if wanted not in sessions:
            raise AgentBoxError(f"no session '{wanted}' in {location}")
        return wanted
    if len(sessions) == 1:
        return sessions[0]
    listing = "\n".join(f"  {name}" for name in sessions)
    raise AgentBoxError(f"{location} holds several sessions; name one:\n" + listing)


def attach_main(args: list[str], workspace_root: str = "", *, observe_desktop=True, container_id=None,
                recovery_scope=None) -> int:
    """``agent-box attach [session]``: take back a session from a dead terminal."""
    return retried(lambda: _attach(args, workspace_root, observe_desktop, container_id, recovery_scope),
                   LaunchRaced, warn)


def _attach(args, workspace_root, observe_desktop, container_id, recovery_scope) -> int:
    if len(args) > 1:
        raise AgentBoxError("usage: agent-box attach [session]")
    host_podman.require()
    if not (sys.stdin.isatty() and sys.stdout.isatty()):
        raise AgentBoxError("agent-box attach needs a terminal")
    workspace = resolved_workspace(workspace_root)
    workspace_name = workspace_container_name(workspace)
    try:
        name = running_workspace_container(workspace, container_id=container_id)
    except AgentBoxError:
        # No box to attach to: a sidecar bound to the box it outlived stops now.
        try:
            with workspace_transition_lock(workspace):
                release_k3s(workspace)
                release_nested_podman(workspace)
        except (AgentBoxError, OSError, subprocess.SubprocessError) as exc:
            warn(f"could not clean up workspace container: {exc}")
        raise
    with ExitStack() as attachment:
        with (host_k3s.admission_lock() if recovery_scope is not None else nullcontext()), workspace_transition_lock(workspace):
            if recovery_scope is not None and not recovery_scope.is_file():
                raise AgentBoxError("Herdr recovery was stopped before attachment")
            current = inspect_workspace_container(workspace_name)
            require_workspace_launchable(current)
            if workspace_box_recreatable(current) or current.get("Id") != name:
                raise LaunchRaced("workspace box changed before attachment")
            require_workspace_state(current)
            protect_container_mounts(current)
            available = tmux_sessions(name, desktop=desktop_session(args[0])) if args else tmux_sessions(name, on_partial=warn)
            session = choose_session(available, args[0] if args else None)
            agent, separator, _ = session.partition("-")
            if agent == "mcode":
                mcode.check_image_mounts(inspected_bind_mounts(current))
            elif agent == "agy":
                agy.check_image_mounts(inspected_bind_mounts(current))
            elif agent == "freehand":
                freehand.check_image_mounts(inspected_bind_mounts(current))
            ordinary = ordinary_session(session, workspace_runtime_state(workspace).root / "sessions")
            if ordinary:
                reservation = ordinary.reserve_attachment(attachment)
            # The old client can still hold the pane because conmon keeps its PTY open.
            command = tmux_argv("attach-session", "-d", "-t", session, desktop=desktop_session(session))
            bridge = not inside_box() and bool(separator) and agent in LAUNCH_AGENTS
            refresh_workspace_links(workspace_identity(workspace), workspace_name, current=current)
            # The box is holding a live tmux server, so unlike a first launch
            # there is no idle window here for the keeper to shut down.
            argv = exec_argv(name, workspace, command, [])
            start = attachment.enter_context(clipboard.launcher(name if bridge else ""))
            if observe_desktop and desktop_session(session):
                process = herdr.start_attachment(start, argv, session, workspace_identity(workspace), host=False, container=name)
            else:
                process = start(argv)
        rc = process.wait()
        if ordinary:
            recorded = ordinary.recorded_status(reservation=reservation, workspace_root=str(workspace.host_root))
            if recorded is not None:
                rc = recorded
    if herdr.terminal(True):
        herdr.clear_status()
    desktop_attach = observe_desktop and desktop_session(session) and not inside_box()
    if desktop_attach:
        # A manual client must revoke a clean exit before the idle keeper removes the box.
        runtime_state = workspace_runtime_state(workspace)
        status = runtime_state.root / "sessions" / f"{session}.status"
        recorded = herdr.recorded_exit(status)
        crashed = bool(recorded) if recorded is not None else rc != 0 or not tmux_session_exists(name, session)
        rc = TmuxSession(session, status, runtime_state.root.name).finish(name, rc, workspace_root=str(workspace.host_root))
    try:
        with workspace_transition_lock(workspace):
            current = inspect_workspace_container(workspace_name)
            if current is None or current.get("Id") == name:
                cleanup_workspace_container_if_idle(name, workspace_runtime_state(workspace))
                release_k3s(workspace)
                release_nested_podman(workspace)
    except (AgentBoxError, OSError, subprocess.SubprocessError) as exc:
        warn(f"could not clean up workspace container: {exc}")
    return herdr.recover_attachment(session, rc, workspace_id=workspace_identity(workspace), host=False,
                                    container=name) if desktop_attach and crashed else rc


def stop_main(args: list[str], workspace_root: str = "") -> int:
    """``agent-box stop [--cluster-data] [--podman-data]``: end this workspace's box and cluster.

    Ordinary boxes still disappear on their own once no workload remains. A
    detached session *is* a workload, so a box someone walked away from needs
    a way to be shut down deliberately. The k3s sidecar stops with it
    whatever its lifetime; its data stays unless ``persistent_data`` is off or
    ``--cluster-data`` asks for it to go. Nested Podman data follows its own
    ``persistent_data`` the same way, and ``--podman-data`` deletes it anyway.
    """
    from .paths import herdr_scope_root

    flags = {"--cluster-data", "--podman-data"}
    for arg in args:
        if arg not in flags:
            raise AgentBoxError(f"unexpected argument '{arg}'; agent-box stop takes only "
                                "--cluster-data and --podman-data")
    cluster_data, podman_data = "--cluster-data" in args, "--podman-data" in args
    host_podman.require()
    workspace = resolved_workspace(workspace_root)
    name = workspace_container_name(workspace)
    workspace_id = workspace_identity(workspace)
    runtime_state = workspace_runtime_state(workspace)
    config = effective_config(runtime_config_base())
    with workspace_transition_lock(workspace), ExitStack() as reservations:
        # Refuse a redirected handoff directory before revoking recovery or stopping the box.
        workspace_launch_root(STATE_ROOT, workspace_id)
        current = inspect_workspace_container(name)
        require_workspace_state(current)
        foreign_recovery = herdr.has_foreign_recovery(workspace_id, host=False)
        remaining_recovery = ("Another state profile can still recover this workspace. "
                              "Run agent-box stop with the original AGENT_BOX_STATE_DIR")
        if foreign_recovery and current is None and not any(
                herdr.recovery_entries(herdr_scope_root(), workspace_id, host=False)):
            raise AgentBoxError(remaining_recovery)
        host_k3s.refuse_owners(runtime_state.root)
        retained = host_k3s.load(runtime_state.root)
        box_config = last_box_config(runtime_state, config)
        if retained:
            config.box.k3s = Config.from_dict({"box": retained["box"]}).box.k3s
        elif box_config is not None:
            config.box.k3s = box_config.box.k3s
        else:
            # An unreadable creation policy cannot authorize deleting data.
            config.box.k3s = replace(config.box.k3s, persistent_data=True)
        if retained or box_config is not None:
            config.box.k3s = k3s.cleanup_policy(runtime_state.root, config.box.k3s)
        reservations.enter_context(herdr.keep_workspace_dependencies(workspace_id, host=False))
        herdr.retire_records(workspace_id, host=False)
        browser_errors = []
        if current is not None:
            if current.get("State", {}).get("Status") == "running":
                try:
                    sessions = tmux_sessions(name, on_partial=warn)
                except AgentBoxError:
                    sessions = []
                if sessions:
                    print(f"agent-box: ending {len(sessions)} session(s): {', '.join(sessions)}", file=sys.stderr)
            remove_workspace_container_then_confirm_absent(name, browser_errors=browser_errors)
        retire_workspace_launch_files(runtime_state)
        if current is None:
            print("agent-box: no workspace container for this project", file=sys.stderr)
        else:
            shutil.rmtree(runtime_state.root / "sessions", ignore_errors=True)
            print(f"agent-box: removed workspace container {name}", file=sys.stderr)
        try:
            remove_browser_sessions(runtime_state)
        except (AgentBoxError, OSError, subprocess.SubprocessError) as exc:
            browser_errors.append(str(exc))
        for error in dict.fromkeys(browser_errors):
            warn(f"workspace browser cleanup failed: {error}. Retry agent-box stop")
        incomplete = bool(browser_errors)
        try:
            if not links.foreign_root():
                links.stop(runtime_state.root.name)
        except (OSError, ValueError) as exc:
            incomplete = True
            warn(f"host link cleanup failed ({exc}). Retry agent-box stop")
        if foreign_recovery:
            raise AgentBoxError(f"Stopped the selected profile. {remaining_recovery}. "
                                "Then retry this stop to finish shared resource cleanup")
        sidecar = k3s.name(workspace_id)
        if cluster_data:
            if message := k3s.remove(workspace_id, k3s_state_dir(runtime_state), data=True):
                print(f"agent-box: {message}", file=sys.stderr)
            else:
                print("agent-box: no k3s cluster or data for this project", file=sys.stderr)
        # Only a workspace that ever created a sidecar asks Podman about one.
        elif k3s_state_dir(runtime_state).is_dir() and k3s.stop(workspace_id, config.box.k3s,
                                                               k3s_state_dir(runtime_state)):
            print(f"agent-box: stopped the k3s cluster {sidecar}", file=sys.stderr)
        disposable = box_config is not None and not box_config.box.podman.persistent_data
        if (podman_data or disposable) and remove_nested_podman_volume(workspace_id):
            print(f"agent-box: deleted the nested Podman data {nested_podman_volume(workspace_id)}", file=sys.stderr)
    return int(incomplete)


def desktop_launch(config, agent, rest) -> int | None:
    """The first interactive launch from a real Core terminal owns initial registration."""
    def unavailable():
        if not herdr.recovering():
            warn("Herdr could not verify this terminal. To reopen a live session, use attach with the same launcher "
                 "and mode. To resume after exit, select the original conversation manually.")

    if (agent not in DESKTOP_RECOVERY_AGENTS or inside_box() or not interactive_terminal(agent, rest)
            or not herdr.terminal(config.host.herdr_desktop, on_unavailable=unavailable)
            or not (created_ms := herdr.terminal_created(on_unavailable=unavailable))):
        herdr.require_recovery_terminal()
        return None
    # A live recorder can restore an existing pane even without an identity hook.
    recovery = created_ms
    # Recovery uses the original provider policy and confirmed identity.
    # Optional menu reconciliation belongs to a fresh launch or config apply.
    if herdr.recovering() or herdr.registration_deferred():
        return recovery
    from . import upgrades
    try:
        app_dir = herdr.registration_app_dir(CODEX_HOME, CLAUDE_HOME, discover_running=True)
        marker = herdr.activation_marker(CODEX_HOME, CLAUDE_HOME, app_dir=app_dir)
        if herdr.profile_ready(marker, CODEX_HOME, CLAUDE_HOME, agent=agent):
            return recovery
        with host_k3s.admission_lock(), upgrades.apply_lock():
            saved = load_config()
            if not saved.host.herdr_desktop:
                return None
            if not herdr.profile_ready(marker, CODEX_HOME, CLAUDE_HOME, agent=agent):
                report = apply_config(saved, desktop_first_use=True, desktop_app_dir=app_dir)
                for line in report:
                    if "preserved" in line:
                        warn(line)
    except (HerdrApplyError, SharedFileConflict, OSError) as exc:
        herdr.defer_registration()
        warn(str(exc))
    return recovery


def verify_agy_box_profile(container, root):
    """Check that writes to the host profile can reach the running box."""
    destination = paths.CONTAINER_AGY_ROOT
    overlaps = [(Path(os.path.normpath(m["Destination"])), m)
                for m in container.get("Mounts", []) if m.get("Destination")]
    if not any(path == destination and m.get("Source") != str(destination) for path, m in overlaps):
        return False
    try:
        hits = [m for path, m in overlaps if path.is_relative_to(destination) or destination.is_relative_to(path)]
        if len(hits) != 1:
            raise ValueError("overlapping profile mounts")
        mount = hits[0]
        if mount.get("Destination") != str(destination) or mount.get("Type") != "bind" or mount.get("RW") is not True:
            raise ValueError("the profile needs an exact writable bind mount")
        if mount.get("Source") != str(root):
            raise ValueError("the bind source is not this workspace's private profile")
        if not root.is_dir() or not paths.is_workspace_private_root(root, root.resolve(strict=True), destination):
            raise ValueError("the private profile directory is missing or redirected")
        verify_mounted_object(container, root, destination)
    except (OSError, RuntimeError, ValueError) as exc:
        raise AgentBoxError(f"Cannot verify the mounted Antigravity profile {root} ({exc}). "
                            "Stop and relaunch the box to apply or revoke integrations") from exc
    return True


def mounted_agy_skills(container):
    """Use the shared tree selected by this container's lifetime environment."""
    values = [entry.partition("=")[2] for entry in container.get("Config", {}).get("Env", [])
              if entry.startswith("AGENT_BOX_AGENTS_DIR=")]
    skills = (Path(values[0]) if values else paths.DEFAULT_AGENTS_DIR) / "skills"
    invalid = f"Cannot verify Antigravity's mounted skills directory {skills}"
    retry = "Stop and relaunch the box with the intended shared skills tree"
    if len(values) > 1 or not skills.is_absolute() or ".." in skills.parts:
        raise AgentBoxError(f"{invalid}. {retry}")

    mounted = {Path(m["Destination"]): m for m in container.get("Mounts", []) if m.get("Destination")}
    verified_binds = set()
    if not values and not any(skills.is_relative_to(path) for path in mounted):
        return skills  # Native discovery can run before agent-box has a shared tree.

    def backing_path(path):
        target = next((p for p in (path, *path.parents) if p in mounted), None)
        if target is None:
            return None
        mount = mounted[target]
        resolved = target.resolve(strict=True)
        if mount.get("Type") != "bind" or mount.get("Source") not in (str(target), str(resolved)):
            raise ValueError(f"{target} has no matching bind mount")
        if target not in verified_binds:
            verify_mounted_object(container, resolved, target)
            verified_binds.add(target)
        return resolved / path.relative_to(target)

    # Checking only the resolved target would miss an intermediate symlink
    # that the box cannot read, or a mount hiding the link itself.
    current = Path(skills.anchor)
    remaining = deque(skills.parts[1:])
    followed = 0
    try:
        while remaining:
            part = remaining.popleft()
            if part == "..":
                current = current.parent
                continue
            current /= part
            source = backing_path(current)
            if source is None and any(path.is_relative_to(current) for path in mounted):
                # Podman supplies the mount point's unmounted parents. Host
                # symlinks in those parents do not exist in the box.
                continue
            try:
                mode = (source or current).lstat().st_mode
            except FileNotFoundError:
                if not followed and not remaining and source is not None:
                    return skills
                raise
            if stat.S_ISLNK(mode):
                if followed == 40:
                    raise ValueError(f"symlink loop or chain longer than 40 at {current}")
                if source is None:
                    raise ValueError(f"unverified symlink mount at {current}")
                followed += 1
                target = source.readlink()
                current = Path(target.anchor) if target.is_absolute() else current.parent
                remaining.extendleft(reversed(target.parts[1:] if target.is_absolute() else target.parts))
            elif not stat.S_ISDIR(mode):
                raise ValueError(f"{current} is not a directory")
        if backing_path(current) is None:
            raise ValueError(f"{current} has no matching bind mount")
    except (OSError, RuntimeError, ValueError) as exc:
        raise AgentBoxError(f"{invalid} ({exc}). {retry}") from exc
    return skills


@dataclass(frozen=True)
class AgyBoxProfile:
    container: dict
    skills: Path | None
    skills_error: str | None = None


def inspect_agy_box_profile(container, root):
    if not verify_agy_box_profile(container, root):
        return None
    agy.check_image_mounts(inspected_bind_mounts(container))
    try:
        return AgyBoxProfile(container, mounted_agy_skills(container))
    except AgentBoxError as exc:
        # A stale skills bind cannot justify publishing a skills source,
        # but it does not invalidate the private profile or workflow bind.
        return AgyBoxProfile(container, None, f"{exc} (workspace profile {root})")


def mark_agy_box_setup(root, container_id):
    marker = root / agy_settings.WORKSPACE_SETUP
    old, info = agy_settings.read_workspace_setup(root)
    if old is not None and not re.fullmatch(rb"[0-9a-f]{64}\n", old):
        raise AgentBoxError(f"Invalid Antigravity workspace setup marker {marker}")
    wanted = f"{container_id}\n"
    if old != wanted.encode():
        write_shared_text(marker, wanted, old, info)


def defer_agy_box_setup(root, errors):
    try:
        retry_shared_change(agy_settings.clear_workspace_setup, root)
    except (AgentBoxError, OSError, ValueError) as exc:
        errors.append(f"Could not defer Antigravity profile setup for {root} ({exc})")


def prepare_agy_box_profile(spec, *, reconcile=True):
    from . import upgrades

    nested = inside_box()
    reconcile = reconcile and not upgrades.in_session() and not nested
    if not reconcile and not spec.requires_agy_profile:
        return []
    try:
        root = agy_state_root(STATE_ROOT, spec.workspace_id)
        container = inspect_workspace_container(spec.admitted_id or spec.name)
        identifier = (container or {}).get("Id", "")
        if (not container or not _container_belongs_to_workspace(container, spec.workspace_id)
                or container.get("State", {}).get("Status") != "running"
                or not re.fullmatch(r"[0-9a-f]{64}", identifier)):
            raise AgentBoxError("Cannot verify the workspace box before preparing Antigravity integrations")
        if not reconcile:
            if not verify_agy_box_profile(container, root):
                raise AgentBoxError(agy.STATE_UNAVAILABLE)
            # A launcher inside a box has only a snapshot of the host choice.
            if spec.agy_conversation and not nested:
                agy_settings.verify_workflow_permissions(root, workflow_box=container)
            return []
        with upgrades.apply_lock():
            profile = inspect_agy_box_profile(container, root)
            if profile is None:
                raise AgentBoxError(agy.STATE_UNAVAILABLE)
            receipt, _ = retry_shared_change(agy_settings.read_workspace_setup, root)
            ready = receipt == f"{identifier}\n".encode()
            saved = load_config()
            if ready and not profile.skills_error and not os.path.lexists(
                    paths.agy_permissions_marker_path(root)):
                return []
            # Recheck the bind on a ready box so stale grants are removed
            # without reinstating rules the user deleted.
            report = apply_config(saved, agy_workspace=root, agy_skills_dir=profile.skills,
                                  agy_workflow_box=container, agy_workspace_ready=ready)
            if profile.skills_error:
                if spec.check_agy or spec.requires_agy_profile:
                    raise AgentBoxError(profile.skills_error)
                return [profile.skills_error, *report]
            if not ready:
                retry_shared_change(mark_agy_box_setup, root, identifier)
            return report
    except (AgentBoxError, OSError, ValueError) as exc:
        if spec.check_agy or spec.requires_agy_profile:
            raise AgentBoxError(str(exc)) from exc
        return [str(exc)]


def agy_workspace_inventory():
    """Confirm the entire Podman inventory before treating any profile as unmounted."""
    executable = host_podman.mount_inspector()
    if not executable:
        raise AgentBoxError("Podman is unavailable")
    names = managed_container_names(local=True, executable=executable, strict=True, timeout=5)
    if not names:
        return []
    result = subprocess.run([executable, "--remote=false", "container", "inspect", *names],
                            env=host_podman.local_environment(), capture_output=True, text=True, timeout=5)
    if result.returncode:
        detail = result.stderr.strip() or f"exit {result.returncode}"
        raise AgentBoxError(f"could not inspect containers: {detail}")
    containers = json.loads(result.stdout)
    if not isinstance(containers, list) or len(containers) != len(names):
        raise ValueError("unexpected response from podman container inspect")
    remaining = set(names)
    for container in containers:
        try:
            name = container["Name"].removeprefix("/")
            labels = container["Config"]["Labels"]
            identifier = container["Id"]
            status = container["State"]["Status"]
            mounts = container["Mounts"]
            env = container["Config"].get("Env", [])
            if (name not in remaining or not re.fullmatch(r"[0-9a-f]{64}", identifier)
                    or not isinstance(status, str) or not status
                    or labels.get(WORKSPACE_CONTAINER_LABEL) != "true"
                    or not re.fullmatch(r"[0-9a-f]{16}", labels.get(WORKSPACE_CONTAINER_WORKSPACE_LABEL, ""))
                    or not all(isinstance(labels.get(key), str) and labels[key]
                               for key in (WORKSPACE_CONTAINER_SCHEMA_LABEL, WORKSPACE_RUNTIME_LABEL))
                    or not isinstance(mounts, list) or not isinstance(env, list)
                    or any(not isinstance(entry, str) for entry in env)):
                raise ValueError("invalid container in podman inspect response")
            for mount in mounts:
                destination, kind = mount["Destination"], mount["Type"]
                if not isinstance(destination, str) or not destination.startswith("/") or not isinstance(kind, str) or not kind:
                    raise ValueError("invalid mount in podman inspect response")
                if kind in {"bind", "volume"}:
                    source = mount["Source"]
                    if not isinstance(source, str) or not source.startswith("/") or type(mount["RW"]) is not bool:
                        raise ValueError("invalid bind or volume in podman inspect response")
        except (AttributeError, KeyError, TypeError) as exc:
            raise ValueError("incomplete container in podman inspect response") from exc
        remaining.remove(name)
    return containers


def running_agy_box_profiles(profile_dir, containers, errors):
    """Find workspace profiles that can receive the current runtime's integrations."""
    if not containers:
        return {}, set()
    profiles = {}
    unverified = set()
    identity = runtime_bundle.identity(PACKAGE_ROOT)
    state_root = STATE_ROOT.resolve()
    destination = str(paths.CONTAINER_AGY_ROOT)
    for container in containers:
        if workspace_box_recreatable(container):
            continue
        labels = container["Config"]["Labels"]
        workspace_id = labels[WORKSPACE_CONTAINER_WORKSPACE_LABEL]
        root = profile_dir / workspace_id
        try:
            owner = workspace_box_state(container)
            if owner is not None and owner != state_root:
                # A retargeted state directory alias can disagree with the live profile bind.
                if not any(mount["Type"] in {"bind", "volume"} and os.path.normpath(mount["Destination"]) == destination
                           and Path(mount["Source"]).resolve() == root.resolve() for mount in container["Mounts"]):
                    continue
            if (container["State"]["Status"] == "running" and labels.get(WORKSPACE_RUNTIME_LABEL) == identity
                    and _container_belongs_to_workspace(container, workspace_id)):
                if (profile := inspect_agy_box_profile(container, root)) is not None:
                    profiles[root] = profile
            else:
                verify_agy_box_profile(container, root)
        except (OSError, RuntimeError, ValueError) as exc:
            unverified.add(root)
            errors.append(str(exc))
    return profiles, unverified


def agy_box_policy_needs_inventory():
    """A box can keep a private bind after its profile tree moves."""
    ordinary = set()
    try:
        for path in workspace_state_root("").glob("*/box-*.json"):
            workspace = path.parent.name
            if workspace in ordinary or path.parent.is_symlink():
                return True
            content, _ = read_shared_file(path)
            policy = migrations.BOX_POLICY.prepare(json.loads(content))
            source, destination, read_only = policy["session_mount"]
            # Released policies without this field predate the managed Antigravity bind.
            if (policy.get("agy_mount", False) is not False
                    or not re.fullmatch(r"[0-9a-f]{32}", policy["policy_id"])
                    or not isinstance(policy["box"], dict) or not isinstance(policy["credentials"], dict)
                    or not isinstance(policy["browser_mounts"], list) or type(policy["workflow_mount"]) is not bool
                    or not Path(source).is_absolute() or not Path(destination).is_absolute()
                    or type(read_only) is not bool):
                return True
            ordinary.add(workspace)
        # A retained launch bind still points to a box if its policy disappeared.
        launch = workspace_launch_root(STATE_ROOT, "")
        return any(re.fullmatch(r"[0-9a-f]{16}", path.name) and path.name not in ordinary
                   for path in launch.glob("*"))
    except (AgentBoxError, OSError, TypeError, ValueError, KeyError, RecursionError):
        return True


def agy_box_apply_targets(errors):
    try:
        directory = agy_state_root(STATE_ROOT, "")
        existing = list(agy_settings.workspace_states(STATE_ROOT))
    except (AgentBoxError, OSError, ValueError) as exc:
        errors.append(f"{exc}. Stop any boxes using the profile before retrying apply")
        return {}
    try:
        if not (existing or agy_box_policy_needs_inventory()):
            # Workspace removal leaves the private parent behind.
            try:
                parent = directory.lstat()
            except FileNotFoundError:
                return {}
            if stat.S_ISDIR(parent.st_mode) and parent.st_uid == os.getuid() and not parent.st_mode & 0o022:
                with os.scandir(directory) as children:
                    if next(children, None) is None:
                        return {}
        containers = agy_workspace_inventory()
    except (AgentBoxError, OSError, RecursionError, ValueError, subprocess.TimeoutExpired) as exc:
        errors.append(f"Cannot verify Antigravity workspace profiles ({exc}). Restore access to local Podman")
        return {}
    profiles, unverified = running_agy_box_profiles(directory, containers, errors)
    workspaces = dict.fromkeys(existing) | profiles
    for root in unverified:
        workspaces.pop(root, None)
    for root, profile in workspaces.items():
        if profile is not None:
            if profile.skills_error:
                errors.append(profile.skills_error)
        else:
            defer_agy_box_setup(root, errors)
    return workspaces


def _delegation_grants(enabled, report, *, include_freehand=False, cleanup_errors=None):
    from . import delegation_grant

    # A busy editor in one home must not prevent revocation in the others.
    errors = [] if cleanup_errors is None else cleanup_errors
    instructions = [CODEX_HOME / "AGENTS.md", CLAUDE_HOME / "CLAUDE.md"]
    home_error = None
    if include_freehand:
        try:
            if cleanup_errors is None:
                freehand.prepare_home()
            else:
                freehand.check_home()
            instructions.append(paths.FREEHAND_HOME / "AGENTS.md")
        except AgentBoxError as exc:
            home_error = str(exc)
    for path in instructions:
        try:
            retry_shared_change(delegation_grant.reconcile, path, enabled, report,
                                retry=cleanup_errors is None, cleanup_errors=cleanup_errors)
        except (AgentBoxError, OSError) as exc:
            errors.append(f"Cannot reconcile delegation grant in {path} ({exc})")
    # Never downgrade a separate grant failure to an optional home problem.
    if home_error is not None:
        if cleanup_errors is None and not errors:
            raise FreehandRefreshError(home_error)
        errors.append(home_error)
    if cleanup_errors is None and errors:
        raise AgentBoxError("\n".join(errors))


def _freehand_integrations(config: Config | None, report, *, cleanup_errors=None, removable=True):
    from . import freehand_settings

    home = paths.FREEHAND_HOME
    if home.is_symlink():
        # The delegation pass already reports redirected homes on uninstall.
        return
    errors = [] if cleanup_errors is None else cleanup_errors
    try:
        skills = home / "skills"
        if skills.is_symlink():
            report.append(f"warning: preserved symlinked Freehand skills directory {skills}")
        else:
            sync_managed_skills(config, skills, remove=removable)
    except (AgentBoxError, OSError, ValueError) as exc:
        errors.append(f"Cannot reconcile Freehand skills in {home} ({exc})")
    try:
        retry_shared_change(freehand_settings.reconcile, retry=cleanup_errors is None,
                            notifications=config is not None and config.host.notifications.usable,
                            isolated_browser=config is not None and config.box.browser.enabled, report=report)
    except AgentBoxError as exc:
        errors.append(str(exc))
    if cleanup_errors is None and errors:
        raise FreehandRefreshError("\n".join(errors))


def _allow_host_apply(saved_host=False):
    return not inside_box() and (saved_host or not os.environ.get("AGENT_BOX_RUNTIME_CONFIG"))


def retry_shared_change(operation, *args, retry=True, pinned=None, **kwargs):
    """Retry before an integration collects errors as text. Uninstall keeps its original stop conditions."""
    def report(line):
        # A preserved edit must still be findable after the provider closes its directory descriptor.
        warn(line if pinned is None else line.replace(str(pinned), os.path.realpath(pinned)))

    return retried(lambda: operation(*args, **kwargs), SharedFileConflict, report,
                   delays=FILE_RACE_DELAYS if retry else ())


def apply_config(config: Config, **options) -> list[str]:
    """Make the host match the configuration; see :func:`_apply_config`.

    Retries skip changes already made. Keep their messages even if a later step fails.
    """
    report: list[str] = []
    deferred = []
    agy_errors = []

    def attempt():
        # Completed changes survive a retry. Only the last attempt knows what still needs repair.
        deferred.clear()
        agy_errors.clear()
        return _apply_config(config, report, deferred, agy_errors, **options)

    try:
        # A CLI saving its own settings meanwhile is routine, and every step here can be repeated.
        # Native profile errors include edits only the owner can resolve, and are deferred anyway.
        # A MiniMax registration rolls itself back and leaves the next step to its observer.
        delays = () if options.get("mcode_session") is not None else FILE_RACE_DELAYS
        lines = retried(attempt, SharedFileConflict, warn, delays=delays, lasting=ProfileRefreshError)
        return list(dict.fromkeys(lines))
    except (AgentBoxError, OSError, ValueError) as exc:
        report.extend(error.pending for error in deferred if error is not exc)
        if agy_errors and not isinstance(exc, AgyRefreshError):
            report.extend(agy_errors)
        if not isinstance(exc, AgentBoxError):
            if not report:
                raise
            # A parser's exception can contain the value it failed to read.
            detail = exc.strerror if isinstance(exc, OSError) and exc.strerror else type(exc).__name__
            error = AgentBoxError(f"Could not apply configuration ({detail}). Check access and run agent-box config apply")
            error.add_report(report)
            raise error from exc
        exc.add_report(report)
        raise


def _apply_config(config: Config, report: list[str], deferred, agy_errors: list[str], *, session=False, saved_host=False,
                  desktop_first_use=False, desktop_only=False, desktop_app_dir=None, mcode_session=None,
                  agy_workspace=None, agy_skills_dir=None, agy_workflow_box=None,
                  agy_workspace_ready=False, freehand_memory_only=False) -> list[str]:
    """Make the host match the configuration, and say what that took.

    The one place anything agent-box owns *outside its own directories* is
    written: the skills it ships, the links that let Claude read the shared
    tree, and the status line and hooks in Claude's ``settings.json``. Its own
    state -- credential renders under ``~/.local/share/agent-box`` -- is
    refreshed here too, but that part is also safe to redo at launch, because
    it is agent-box's to manage.

    Configuration commands call this explicitly. The CLI also reconciles once
    on the first host launch after a package update, under the package-apply
    lock; unchanged launches and rendered sessions never reapply host settings.

    ``session`` refreshes the shipped skills and agent profiles. Antigravity
    profile reconciliation uses the saved settings from a host terminal or an
    explicit host menu save that reloads them under the package-apply lock.
    The native Codex daemon is reconciled only when the saved opt-in is enabled.

    Returns the human-facing lines describing what happened, so every caller
    renders the same report instead of each narrating its own.
    """
    apply_host = not session and _allow_host_apply(saved_host)
    if freehand_memory_only:
        if apply_host and config.agents.funes:
            freehand.prepare_home()
            skills = paths.FREEHAND_HOME / "skills"
            if skills.is_symlink():
                return [f"Preserved symlinked Freehand skills directory {skills}"]
            install_managed_skill(funes.SKILL_NAME, skills)
        return report
    agy_workflow_only = agy_workspace_ready and agy_skills_dir is not None
    if mcode_session is not None:
        return mcode_bridge.reconcile(*mcode_session, report=report)
    if desktop_first_use or desktop_only:
        return apply_desktop_settings(config, first_use=desktop_first_use, app_dir=desktop_app_dir, hooks_only=True,
                                      report=report)

    def reconcile_agy(root, *, container, skills_dir, workflow_box=None, revoke_only=False):
        saved = getattr(config, "_project_base", config)
        selected = saved.agents.agy
        workflow_permissions = selected.workflow_permissions
        statusline = selected.statusline
        notify = saved.host.notifications.usable
        if revoke_only:
            workflow_permissions = None if workflow_permissions else False
            statusline = None if statusline else False
            notify = None if notify else False
        if agy_workflow_only:
            statusline = None

        def reconcile(operation, path, needed, **options):
            try:
                if retry_shared_change(operation, root, report=report, **options):
                    report.append(f"reconciled Antigravity configuration in {path}")
            except (AgentBoxError, OSError, ValueError) as exc:
                message = f"preserved {path} ({exc})"
                if needed or isinstance(exc, SharedFileConflict):
                    agy_errors.append(message)
                else:
                    report.append(message)

        reconcile(agy_settings.reconcile_settings, paths.agy_settings_path(root),
                  workflow_permissions or statusline or os.path.lexists(paths.agy_permissions_marker_path(root)),
                  workflow_permissions=workflow_permissions, statusline=statusline, container=container,
                  workflow_box=workflow_box, revoke_workflow_files=revoke_only,
                  add_workflow_rules=not agy_workspace_ready)
        if agy_workflow_only:
            return
        reconcile(agy_settings.reconcile_hooks, paths.agy_hooks_path(root),
                  notify or os.path.lexists(paths.agy_hooks_marker_path(root)), notify=notify)
        if skills_dir is not None:
            reconcile(agy_settings.reconcile_skills, paths.agy_skills_config_path(root),
                      skills_dir != paths.DEFAULT_AGENTS_DIR / "skills"
                      or os.path.lexists(paths.agy_skills_marker_path(root)), skills_dir=skills_dir)

    def check_agy_errors():
        if agy_errors:
            raise AgyRefreshError("; ".join(dict.fromkeys(agy_errors))
                                  + ". Resolve the reported problem and run agent-box config apply")

    if agy_workspace is not None:
        if not apply_host:
            return report
        reconcile_agy(agy_workspace, container=True, skills_dir=agy_skills_dir,
                      workflow_box=agy_workflow_box)
        if agy_workflow_only:
            check_agy_errors()
            return report
        saved = getattr(config, "_project_base", config)
        if not saved.host.herdr_desktop or herdr.remembered_registrations(CODEX_HOME, CLAUDE_HOME):
            report.extend(herdr.reconcile_agy_hooks(saved.host.herdr_desktop, agy_workspace, cleanup_errors=agy_errors))
        agy_errors.extend(agy_bridge.cleanup(agy_workspace, report=report, retry=True))
        check_agy_errors()
        return report

    ensure_state_dirs()
    profiles = {}
    saved = getattr(config, "_project_base", config)
    include_freehand = False
    if not session:
        if not inside_box():
            # Freehand has one shared profile, so a host session can apply
            # the saved settings without inspecting per-workspace mounts.
            include_freehand = saved.box.tools.groups["freehand"] or os.path.lexists(paths.FREEHAND_HOME)
            try:
                _delegation_grants(saved.workflow.delegation_grant, report, include_freehand=include_freehand)
            except FreehandRefreshError as exc:
                deferred.append(exc)
                include_freehand = False
        NOTIFY_CREDENTIALS.unlink(missing_ok=True)
        from . import codex_settings
        try:
            report.extend(codex_settings.retire_notify(CODEX_HOME / "config.toml"))
        except CodexRefreshError as exc:
            deferred.insert(0, exc)
        if config.agents.codex.remote_control:
            from . import remote_control
            report.extend(remote_control.reconcile_native_daemon(CODEX_HOME))
        sync_tracker_runtime(config)

    shared, retire = saved, False
    if session:
        # Its tools are one project's; the host decides which tool skills the shared tree needs.
        shared = copy.deepcopy(saved)
        shared.host.tool_skills = False
        # An older session must not restore the global skill after opt-out.
        shared.agents.funes = False
    else:
        from .personal_config import enabled_anywhere
        shared, problems = enabled_anywhere(saved)
        report.extend(problems)
        retire = not problems
    # A session, or a host with an unreadable file, cannot say that no other project needs a skill or profile.
    # A global opt-out applies even when a personal file is unreadable.
    global_skills = {funes.SKILL_NAME}
    if not saved.host.tool_skills:
        global_skills.update(TOOL_SKILLS)
    removable = retire or (global_skills if not session else ())
    if changed := sync_managed_skills(shared, remove=removable):
        report.append(f"skills updated in {AGENT_SKILLS_DIR}: {', '.join(changed)}")

    if not session:
        if claude_skill_links(config):
            report.append(f"shared skill links updated in {CLAUDE_HOME / 'skills'}")

        if apply_host:
            profiles = agy_box_apply_targets(agy_errors)
        apply_desktop_settings(config, saved_host=saved_host, agy_errors=agy_errors, agy_profiles=profiles, report=report)
        report.extend(mcode_bridge.cleanup_profiles(STATE_ROOT, config))
        if apply_host:
            reconcile_agy(paths.CONTAINER_AGY_ROOT, container=False, skills_dir=AGENT_SKILLS_DIR)
            for root, profile in profiles.items():
                if profile is None:
                    reconcile_agy(root, container=True, skills_dir=None, revoke_only=True)
                else:
                    reconcile_agy(root, container=True, skills_dir=profile.skills, workflow_box=profile.container)
            for root in (paths.CONTAINER_AGY_ROOT, *profiles):
                agy_errors.extend(agy_bridge.cleanup(root, report=report, retry=True))
    # Shared homes use saved settings. A conflict in either profile must leave
    # the other usable, but neither failure can advance the package marker.
    if include_freehand:
        try:
            _freehand_integrations(shared, report, removable=removable)
        except FreehandRefreshError as exc:
            deferred.append(exc)
    if apply_host:
        try:
            report.extend(funes.reconcile(saved.agents.funes))
        except funes.FunesRefreshError as exc:
            deferred.append(exc)
    from . import agent_profiles
    report.extend(agent_profiles.sync(shared, CODEX_HOME, CLAUDE_HOME, retire=retire))
    if deferred:
        raise deferred[0]
    check_agy_errors()
    for root, profile in profiles.items():
        if profile is not None:
            try:
                retry_shared_change(mark_agy_box_setup, root, profile.container["Id"])
            except (AgentBoxError, OSError, ValueError) as exc:
                receipt = root / agy_settings.WORKSPACE_SETUP
                agy_errors.append(f"Could not record Antigravity workspace setup at {receipt} ({exc})")
                break
    check_agy_errors()
    return report


class _DesktopFileConflict(SharedFileConflict, HerdrApplyError):
    """Apply retries a concurrent save. A lasting one still defers Desktop setup at launch."""


def apply_desktop_settings(config, *, first_use=False, app_dir=None, hooks_only=False, saved_host=False, agy_errors=None,
                           agy_profiles=None, report=None):
    from .paths import herdr_programs

    enabled = config.host.herdr_desktop
    # The notification and status-line writers share this file with the editor
    # even when the current terminal has never used Desktop.
    settings = CLAUDE_HOME / "settings.json"
    if report is None:
        report = []
    errors = []
    agy_mount_errors = []
    try:
        profiles = {}
        if enabled and first_use:
            app_dir = app_dir or herdr.registration_app_dir(CODEX_HOME, CLAUDE_HOME)
            herdr_programs(app_dir)
            marker = herdr.activation_marker(CODEX_HOME, CLAUDE_HOME, app_dir=app_dir)
            if not herdr.registration_exists(marker):
                # Keep failed partial setup retryable through a launch or config apply.
                marker.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
                atomic_write_json(marker, {"pending": True, "app_dir": str(app_dir)}, 0o600)
            profiles[app_dir] = (marker, herdr.registration_state(marker))
        elif enabled:
            profiles = herdr.remembered_registrations(CODEX_HOME, CLAUDE_HOME, errors=errors)
        manage = bool(profiles) or not enabled
        try:
            if first_use or hooks_only:
                if manage:
                    claude_settings.reconcile_hook_entries(settings, {}, [], shared=True, herdr_desktop=enabled, report=report)
            else:
                statusline = claude_settings.statusline_intent(config.agents.claude.statusline.enabled)
                changed = claude_settings.reconcile_claude_settings(
                    settings, notifications=config.host.notifications.enabled, statusline=statusline,
                    telegram_control=bool(config.host.notifications.control_user),
                    herdr_desktop=enabled if manage else None, report=report, shared=True)
        except SharedFileConflict:
            raise
        except (AgentBoxError, OSError, ValueError) as exc:
            if enabled and isinstance(exc, claude_settings.LinkedHookFile):
                report.append(f"Herdr Desktop: preserved linked {settings}; use a regular file to apply Claude changes")
            elif not enabled:
                errors.append(f"preserved {settings} ({exc})")
            else:
                raise AgentBoxError(f"Herdr Desktop: preserved {settings} ({exc})") from exc
        else:
            if not (first_use or hooks_only):
                if changed:
                    report.append(f"reconciled {settings}"
                                  + ("" if statusline is not None else " (status line left untouched)"))
                elif statusline is None:
                    report.append(f"status line left untouched in {settings}")
        if manage and _allow_host_apply(saved_host):
            if agy_profiles is None:
                agy_profiles = agy_box_apply_targets(agy_mount_errors)
            report.extend(herdr.reconcile_agy_hooks(enabled, paths.CONTAINER_AGY_ROOT, cleanup_errors=agy_errors))
            for root, profile in agy_profiles.items():
                if not enabled or profile is not None:
                    report.extend(herdr.reconcile_agy_hooks(enabled, root, cleanup_errors=agy_errors))
        if manage or not (first_use or hooks_only):
            notifications = None if first_use or hooks_only else config.host.notifications.enabled
            hooks, blocked_hooks = herdr.reconcile_codex_hooks(
                enabled if manage else None, CODEX_HOME, notifications=notifications,
                telegram_control=bool(config.host.notifications.control_user),
                cleanup_errors=None if enabled and manage else errors)
            report.extend(hooks)
        if manage:
            if enabled:
                herdr.refresh_registrations(profiles, runtime_bundle.identity(PACKAGE_ROOT),
                                            blocked_hooks, report=report, errors=errors)
            else:
                app_dir = app_dir or herdr.registration_app_dir(CODEX_HOME, CLAUDE_HOME)
                herdr.remove_registrations(CODEX_HOME, CLAUDE_HOME, app_dir, report=report, cleanup_errors=errors)
    except HerdrApplyError as exc:
        exc.add_report([*errors, *agy_mount_errors])
        raise
    except (AgentBoxError, OSError, ValueError) as exc:
        error = _DesktopFileConflict if isinstance(exc, SharedFileConflict) else HerdrApplyError
        failure = error(f"{exc}. Resolve the reported problem and run agent-box config apply")
        failure.add_report([*errors, *agy_mount_errors])
        raise failure from exc
    if errors or agy_mount_errors:
        details = "; ".join([*errors, *agy_mount_errors])
        raise HerdrApplyError(f"{details}. Resolve the reported problem and run agent-box config apply")
    return report


def managed_container_names(*, label=WORKSPACE_CONTAINER_LABEL, strict=False, timeout=None, executable="podman",
                            local=False) -> list[str]:
    """Every container with the given agent-box label, across all projects."""
    command = [
        executable, *(["--remote=false"] if local else []), "ps", "--all", "--filter", f"label={label}=true",
        "--format", "{{.Names}}",
    ]
    try:
        result = subprocess.run(command, text=True, capture_output=True, timeout=timeout,
                                env=host_podman.local_environment() if local else None)
    except OSError as exc:
        if strict:
            raise AgentBoxError(f"could not list containers: {exc}") from exc
        return []
    if result.returncode:
        if strict:
            raise AgentBoxError(f"could not list containers: {result.stderr.strip()}")
        return []
    return [name for name in result.stdout.split() if name]


def uninstall_main(args: list[str]) -> int:
    """``agent-box uninstall``: undo everything agent-box wrote outside itself.

    A launcher that reconciles the user's Claude settings, installs skills
    into a shared tree and renders credential files owes them a way back. The
    alternative is what agent-box had until now: deleting the program leaves a
    ``statusLine`` pointing at a command that no longer exists, hooks that
    fail on every turn, and skill symlinks dangling in a directory Claude
    still reads.

    Two levels, because they are different decisions. The default removes
    what agent-box put in *other* people's places -- Claude's
    ``settings.json``, ``~/.claude/skills``, the shared agent tree, the
    rendered credential files -- and stops the
    boxes holding those mounts open. ``--purge`` additionally deletes
    agent-box's own configuration and state, which is where the Telegram and
    Vikunja tokens live; that one is irreversible and is confirmed unless
    ``--yes`` says not to.

    Installer-owned entry points and shell startup files are left alone.
    The installer removes the Python package; the container image is also
    left for explicit removal.
    """
    purge = False
    assume_yes = False
    for arg in args:
        if arg == "--purge":
            purge = True
        elif arg == "--yes":
            assume_yes = True
        else:
            raise AgentBoxError(f"unexpected argument '{arg}'; expected --purge and/or --yes")

    if inside_box() or os.environ.get("AGENT_BOX_RUNTIME_CONFIG"):
        raise AgentBoxError("Run agent-box uninstall from a host terminal outside an agent-box session")
    if purge:
        from .paths import HOST_LOCK_ROOT, HOST_PRIVATE_STATE_ROOT
        for directory in (CONFIG_ROOT, STATE_ROOT):
            root = directory.resolve()
            for boundary, purpose in ((HOST_LOCK_ROOT, "host coordination locks"),
                                      (HOST_PRIVATE_STATE_ROOT, "private state"),
                                      (paths.FREEHAND_HOME, "Freehand home")):
                protected = boundary.resolve()
                if protected.is_relative_to(root) or root.is_relative_to(protected):
                    raise AgentBoxError(f"Cannot purge {directory}: it overlaps the shared {purpose} directory")
    try:
        with host_k3s.admission_lock(exclusive=True), mount_admission_lock(shared=False, timeout=5):
            done: list[str] = []
            cleanup_errors: list[str] = []
            profile_errors: list[str] = []
            try:
                return _uninstall(purge, assume_yes, done, cleanup_errors, profile_errors)
            except BaseException:
                # A retry finds these resources gone and could no longer name them.
                _report_uninstall(done, cleanup_errors, profile_errors)
                raise
    except (SharedFileConflict, TimeoutError) as exc:
        print(f"agent-box: {exc}; rerun agent-box uninstall")
        return 1


def rendered_credential_roots():
    """An ordinary uninstall owns these trees even when the corresponding service is off."""
    return (TRACKER_RUNTIME_DIR, POLICY_RUNTIME_DIR, registries.REGISTRY_RUNTIME_DIR,
            kubeconfigs.KUBECONFIG_RUNTIME_DIR, cloud.CLOUD_RUNTIME_DIR)


def remove_credential_tree(root, *, parent=None):
    """Refresh and uninstall must protect the same data at the actual removal boundary."""
    directory = root
    if parent is not None:
        # Keep the caller's no-follow directory even if the box renames it.
        root = Path(f"/proc/self/fd/{parent}") / root
        directory = Path(os.readlink(root.parent)) / root.name
    errors = _uninstall_tree(root, remove=True, credentials=True, directory=directory)
    if errors:
        raise AgentBoxError("\n".join(errors))


def _uninstall_tree(root, *, remove, credentials=False, directory=None):
    """Inspect the names we actually remove. An editor can save after preflight."""
    from . import agent_profiles

    failures = (AgentBoxError, OSError, ValueError, RecursionError)
    errors = []

    def visit(folder, directory, independent):
        start = len(errors)
        with os.scandir(folder) as entries:
            names = {entry.name: entry.is_dir(follow_symlinks=False) for entry in entries}
        # A standalone index can predate this profile or a change of FUNES_HOME.
        if (directory.name in {"memory", "store"} and names.get("chunks.lance")
                and directory != paths.funes_root() / "local/memory"):
            raise AgentBoxError(f"Move the standalone Funes index at {directory} outside agent-box state before removal")
        # Both credential stores preserve arbitrary host filenames, even a
        # pair named "agents" and ".agent-box-mcode.lock". Still descend
        # into directories and check for actual roles and recovery copies.
        has_lock = mcode_bridge.LOCK in names
        named_credentials = credentials and directory in (
            kubeconfigs.runtime_dir(directory.name),
            cloud.runtime_dir(directory.parent.parent.name) / "credentials",
        )
        if has_lock and named_credentials:
            mode = os.stat(mcode_bridge.LOCK, dir_fd=folder, follow_symlinks=False).st_mode
            has_lock = stat.S_ISREG(mode)
        provider_home = directory in (CLAUDE_HOME, CODEX_HOME) or (has_lock and not named_credentials)
        if provider_home:
            # Check the role tree before touching the rest of this account.
            independent = False
            if "agents" in names:
                names = {"agents": names.pop("agents"), **names}
        guard = (mcode_bridge.purge_guard(folder, directory, named_credentials=named_credentials)
                 if has_lock else nullcontext())
        with guard:
            if credentials:
                store_root = (named_credentials or directory == cloud.runtime_dir(directory.parent.name)
                              or aws_cloud.is_rendered_dir(directory))
                mcode_bridge.refuse_account_store(folder, names, directory, store_root=store_root)
            for name, is_directory in names.items():
                try:
                    agent_profiles.guard_removal(directory, name, is_directory, provider_home=provider_home,
                                                 named_credentials=named_credentials)
                    if is_directory:
                        with workflow_state.open_directory(name, folder) as child:
                            complete = visit(child, directory / name, independent)
                        if remove and complete:
                            # Never retry recursively on ENOTEMPTY. An editor
                            # may have saved an entry outside our checked set.
                            os.rmdir(name, dir_fd=folder)
                    elif remove and not (has_lock and name == mcode_bridge.LOCK):
                        os.unlink(name, dir_fd=folder)
                except failures as exc:
                    if not independent:
                        raise
                    errors.append(f"could not remove {directory / name} ({exc})")
            if len(errors) != start:
                return False
            if remove and has_lock:
                os.unlink(mcode_bridge.LOCK, dir_fd=folder)
            return True

    try:
        try:
            original = root.lstat()
        except FileNotFoundError:
            return []
        with workflow_state.open_directory(root) as folder:
            if not os.path.samestat(original, os.fstat(folder)):
                raise AgentBoxError(f"{root} changed during uninstall")
            complete = visit(folder, directory or root, credentials)
        if remove and complete:
            root.rmdir()
    except failures as exc:
        errors.append(f"could not {'remove' if remove else 'check'} {directory or root} ({exc})")
    return errors


def _report_uninstall(done, cleanup_errors, profile_errors):
    for line in done:
        print(f"agent-box: {line}")
    for line in (*cleanup_errors, *profile_errors):
        print(f"agent-box: {line}; repair the file and rerun agent-box uninstall")


def _uninstall(purge: bool, assume_yes: bool, done: list[str],
               cleanup_errors: list[str], profile_errors: list[str]) -> int:
    """Hold admission closed from the owner preflight through the final purge."""
    private = paths.host_private_state()
    transient = paths.launch_state()
    purge_roots = (transient, private, STATE_ROOT, CONFIG_ROOT)
    funes.protect_uninstall(rendered_credential_roots() + (purge_roots if purge else ()))
    herdr.require_no_foreign_recovery()
    admissions = host_k3s.uninstall_admissions()
    # Check all private roots before revoking recovery, including the last one.
    verify_shutdown = bool(list(uninstall_workspace_mounts()) or admissions)
    private_host_launch_root()
    for root in (STATE_ROOT / "runtime/workspaces").glob("*"):
        if root.is_dir():
            host_k3s.refuse_owners(root)
            verify_shutdown = verify_shutdown or workspace_has_box_state(root)
    podman = shutil.which("podman")
    shutdown_error = "cannot confirm workspace shutdown. Check local Podman and retry agent-box uninstall"
    if verify_shutdown and not podman:
        raise AgentBoxError(shutdown_error)
    if podman:
        host_podman.require(cleanup_only=True)
    names = managed_container_names(strict=verify_shutdown) if podman else []
    for name in names:
        require_workspace_state(inspect_workspace_container(name))
    cluster_ids, clusters, podman_data = [], [], []
    local_volumes = set()
    if podman:
        try:
            # An interrupted stop can leave an admission without any Podman resources.
            cluster_ids = sorted(admissions.union(k3s.all_workspaces()))
            clusters = [workspace_id for workspace_id in cluster_ids if k3s.has_volume(workspace_id)]
        except AgentBoxError as exc:
            print(f"agent-box: cannot list k3s resources: {exc}. Check Podman and retry uninstall.")
            return 1
        try:
            podman_data = nested_podman_workspaces()
            if purge and (clusters or podman_data):
                local_volumes = host_podman.volume_names(host_podman.volume_state_label(STATE_ROOT))
        except AgentBoxError as exc:
            if purge:
                print(f"agent-box: incomplete volume inventory: {exc}. Check Podman and retry uninstall --purge.")
                return 1
            done.append(f"warning: nested Podman volumes were not listed: {exc}")

    from . import upgrades
    try:
        done.extend(funes.reconcile(False))
    except funes.FunesRefreshError as exc:
        profile_errors.append(str(exc))
    herdr.retire_records()
    cleanup_errors.extend(retire_abandoned_host_environments())
    upgrades.forget()

    for name in names:
        remove_workspace_container_then_confirm_absent(name)
        done.append(f"removed workspace box {name}")
    if verify_shutdown:
        if managed_container_names(strict=True, executable=podman, local=True):
            raise AgentBoxError(shutdown_error)
        for directory, target in uninstall_workspace_mounts():
            if target == CONTAINER_LAUNCH_ENV:
                for path in workspace_launch_files(directory):
                    path.unlink(missing_ok=True)
    # Containers and networks go now. Volumes wait for purge confirmation.
    for workspace_id in cluster_ids:
        if message := k3s.remove(workspace_id, None, data=False):
            done.append(message)

    settings = CLAUDE_HOME / "settings.json"
    include_freehand = os.path.lexists(paths.FREEHAND_HOME)
    _delegation_grants(False, done, include_freehand=include_freehand, cleanup_errors=profile_errors)
    try:
        if claude_settings.reconcile_claude_settings(
                settings, notifications=False, statusline=False, herdr_desktop=False, report=done):
            done.append(f"removed the agent-box status line and hooks from {settings}")
    except SharedFileConflict:
        raise
    except (AgentBoxError, OSError, ValueError) as exc:
        profile_errors.append(f"preserved {settings} ({exc})")

    from . import codex_settings
    app_dir = herdr.registration_app_dir(CODEX_HOME, CLAUDE_HOME)
    hooks, _ = herdr.reconcile_codex_hooks(False, CODEX_HOME, notifications=False, cleanup_errors=profile_errors)
    done.extend(hooks)
    profile_errors.extend(agy_settings.cleanup(paths.CONTAINER_AGY_ROOT, report=done))
    profile_errors.extend(agy_settings.cleanup_workspace_states(STATE_ROOT, report=done))
    herdr.remove_registrations(CODEX_HOME, CLAUDE_HOME, app_dir, report=done, cleanup_errors=profile_errors)
    profile_errors.extend(mcode_bridge.cleanup_profiles(STATE_ROOT, preserved=done))
    profile_errors.extend(agy_bridge.cleanup(paths.CONTAINER_AGY_ROOT, report=done))
    profile_errors.extend(agy_bridge.cleanup_workspace_states(STATE_ROOT, report=done))
    try:
        done.extend(codex_settings.retire_notify(CODEX_HOME / "config.toml"))
    except CodexRefreshError as exc:
        profile_errors.append(str(exc))

    disabled = Config()
    if include_freehand:
        _freehand_integrations(None, done, cleanup_errors=profile_errors)
    disabled.host.claude_skill_links = False
    claude_skill_links(disabled)
    done.append(f"removed agent-box's skill links from {CLAUDE_HOME / 'skills'}")

    sync_managed_skills(None)
    from . import agent_profiles
    try:
        done.extend(agent_profiles.sync(disabled, CODEX_HOME, CLAUDE_HOME))
    except ProfileRefreshError as exc:
        profile_errors.append(str(exc))
    done.append(f"removed the skills agent-box installed in {AGENT_SKILLS_DIR}")

    NOTIFY_CREDENTIALS.unlink(missing_ok=True)
    credential_errors = []
    for directory in rendered_credential_roots():
        credential_errors.extend(_uninstall_tree(directory, remove=True, credentials=True))
    if not credential_errors:
        done.append("removed retired notification credentials and rendered tracker, registry, kubeconfig and cloud CLI credentials")
    profile_errors.extend(credential_errors)

    if purge and profile_errors:
        print("Keeping agent-box configuration and state until profile cleanup succeeds.")
        purge = False
    if purge:
        if clusters or podman_data:
            local, other = [], []
            for label, workspaces, name_for in (("k3s cluster data", clusters, k3s.name),
                                                ("nested Podman data", podman_data, nested_podman_volume)):
                for workspace_id in workspaces:
                    volume = name_for(workspace_id)
                    group = local if volume in local_volumes else other
                    group.append(f"  {label}: {volume}")
            print("Purge deletes the listed Podman volumes in both groups across AGENT_BOX_STATE_DIR profiles.")
            if local:
                print(f"Created by this state directory ({STATE_ROOT}):")
                for line in local:
                    print(line)
            if other:
                print("Created by another or unknown state directory:")
                for line in other:
                    print(line)
        if not assume_yes:
            print(f"This deletes {CONFIG_ROOT}, {STATE_ROOT}, {private} and {transient}, including any stored tokens.")
            try:
                answer = input("Delete agent-box's configuration, state and listed volumes? [y/N]: ").strip().lower()
            except (KeyboardInterrupt, EOFError):
                answer = ""
            if answer not in {"y", "yes"}:
                print("Keeping configuration and state.")
                purge = False
        if purge:
            survivors = [error for root in purge_roots for error in _uninstall_tree(root, remove=False)]
            if survivors:
                cleanup_errors.extend(survivors)
                print("Keeping agent-box configuration and state. Resolve the reported profile changes before purge.")
                purge = False
        if purge:
            for workspace_id in clusters:
                if message := k3s.remove(workspace_id, None, data=True):
                    done.append(message)
            for workspace_id in podman_data:
                try:
                    if remove_nested_podman_volume(workspace_id):
                        done.append(f"deleted nested Podman data {nested_podman_volume(workspace_id)}")
                except AgentBoxError as exc:
                    cleanup_errors.append(f"could not delete {nested_podman_volume(workspace_id)}: {exc}")
            for root in purge_roots:
                if not os.path.lexists(root):
                    continue
                errors = _uninstall_tree(root, remove=True)
                if errors:
                    cleanup_errors.extend(errors)
                    break
                done.append(f"deleted {root}")
                if root == private:
                    with suppress(OSError):
                        private.parent.rmdir()
    _report_uninstall(done, cleanup_errors, profile_errors)
    print()
    print("Remaining, deliberately left for you:")
    if not purge:
        print(f"  configuration and state   {CONFIG_ROOT}, {STATE_ROOT}")
        if clusters:
            print("  k3s cluster data          podman volume rm " + " ".join(k3s.name(c) for c in clusters))
        if podman_data:
            print("  nested Podman data        podman volume rm "
                  + " ".join(nested_podman_volume(w) for w in podman_data))
    print(f"  container image           podman rmi {IMAGE}")
    print("  Python package            uv tool uninstall agent-box-tool (or pipx uninstall agent-box-tool)")
    return int(bool(cleanup_errors or profile_errors))


def prepare_repository_guidance(config, workspace, agent, rest):
    """Carry per-project upgrade diagnostics to the session as well as the terminal."""
    if (herdr.recovering() or not config.workflow.enabled or agent not in LAUNCH_AGENTS
            or not host_interactive_invocation(agent, rest, batch=True)):
        return
    from . import upgrades
    from .repo_binding import launch_root
    # It can commit, so it must stay in the project whose settings allow that.
    report = upgrades.repository_guidance(config, launch_root(workspace.cwd))
    if report:
        config._workflow_guidance = report
        if report.get("message"):
            warn(report["message"])


def mcode_explicit_env(config, options):
    """Directory aliases compete by source before the CLI's native spelling decides a tie."""
    layers = (config.box.env.set, environment_overrides(), dict(options.env))
    return {key: priority for priority, layer in enumerate(layers, start=1) for key in layer}


@contextmanager
def host_launch_environment():
    """Restore lookup for the CLI and its helpers before any nested launch probes."""
    from .external_launch import builtin_environment
    env = builtin_environment(os.environ)
    previous = os.environ.get("PATH")
    search = coordinator_path(env)
    if previous == search:
        yield env
        return
    # tmux, its shell and repository probes also search the launcher's PATH.
    # Bind relative entries before the child changes to the chosen workspace.
    try:
        # An env-based shebang repeats the search in the child's cwd.
        os.environ["PATH"] = env["PATH"] = search
        yield env
    finally:
        if previous is None:
            os.environ.pop("PATH", None)
        else:
            os.environ["PATH"] = previous


def host_main(agent: str | None, rest: list[str], options: LaunchOptions | None = None,
              *, api_provider: str = "", before_launch=None) -> int:
    with separate_agent_proxy() as inherited_proxy, host_launch_environment() as env:
        # Each attempt writes into its own copy of the launch environment.
        return retried(lambda: _host_main(agent, rest, options, api_provider=api_provider,
                                          inherited_proxy=inherited_proxy, env=dict(env), before_launch=before_launch),
                       LaunchRaced, warn)


def _host_main(
    agent: str | None, rest: list[str], options: LaunchOptions | None = None,
    *, api_provider: str, inherited_proxy: dict[str, str], env: dict[str, str], before_launch=None,
) -> int:
    """``agent-box --host [AGENT]``: run the installed host executable
    directly. The optional browser integrations use Podman.

    Workflow policy is read from the same global configuration as container mode.
    No agent means the default agent, resolved as in container mode.
    """
    options = options or LaunchOptions()
    workspace = resolved_workspace(options.workspace)
    config = launch_config(options)
    from .external_config import model_warnings
    session = bool(os.environ.get("AGENT_BOX_RUNTIME_CONFIG"))
    for problem in ineffective(config, options.overrides, session=session) + model_warnings(config):
        warn(problem)
    agent = agent or config.agents.default
    check_codex_remote_notifications(agent, rest, config, env)
    from .external_launch import selected_model
    if api_provider:
        selected_model(config, api_provider, agent, rest)
    nested = inside_box()
    # Podman's marker is also present in ordinary development containers.
    # Every managed box runs the keeper from the mounted launcher package.
    managed = nested and KEEPER_PATH.is_file()
    bundled_mcode = agent == "mcode" and managed
    if agent == "mcode":
        mcode.check_lifetime(rest)
    policy = getattr(config, "_cluster_policy", None) if managed else None
    if managed:
        if policy is not None:
            host_k3s.apply(config, options, {"k3s": policy})
        elif "k3s" in options.overrides:
            raise AgentBoxError("cannot verify the explicit k3s choice without the workspace policy; relaunch the box")
    elif nested and options.overrides.get("k3s"):
        raise AgentBoxError("k3s requires the Podman host or a managed workspace. Drop --k3s in this container")
    elif nested and "k3s" not in options.overrides and config.box.k3s.enabled:
        warn("k3s requires the Podman host or a managed workspace; starting without it in this container")
        config.box.k3s.enabled = False
    if bundled_mcode:
        mcode.check_bundled_command(rest)
        mcode.check_image()
    bundled_agy = managed and agent == "agy"
    if bundled_agy:
        agy.check_bundled_command(rest)
        agy.check_image()
        if not agy.invocation(rest).info and not (
            getattr(config, "_agy_state_mounted", False) is True and agy.state_mounted()
        ):
            raise AgentBoxError(agy.STATE_UNAVAILABLE)
    freehand_connection = api_provider if agent == "freehand" else ""
    if agent == "freehand":
        call = freehand.check_command(rest)
        if managed:
            if not call.info and getattr(config, "_freehand_state_mounted", False) is not True:
                raise AgentBoxError(freehand.STATE_UNAVAILABLE)
            freehand.check_image(require_state=not call.info)
        elif not call.info:
            freehand.check_home()
        rest = freehand_arguments(config, api_provider, call, rest, workspace.cwd)
    if managed and agent == "freehand":
        executable = freehand.BINARY
    elif bundled_mcode:
        executable = mcode.BINARY
    elif agent == "agy":
        executable = agy.executable(bundled=bundled_agy)
    else:
        executable = shutil.which(agent)
    if not executable:
        raise AgentBoxError(f"'{agent}' not found on PATH; install it on the host to use --host")
    # Only the Podman host can reserve a cluster. Managed boxes already own theirs.
    ordinary = host_interactive_invocation(agent, rest, batch=True)
    reserves = not nested and ordinary
    if reserves:
        host_k3s.check_launch(config, options, workspace)
    if before_launch:
        before_launch()
    profiles = None
    if (config.agents.funes and ordinary and not information_invocation(agent, rest)
            and not getattr(getattr(config, "_project_base", config), "_funes_nested", False)):
        profiles = funes.profile_paths(workspace.cwd, env, config.box.env.set)
        if reserves:
            for problem in funes.launch(True, agent, profiles=profiles):
                warn(problem)
    if agent == "agy" and not nested and agy.invocation(rest).conversation:
        agy_settings.verify_workflow_permissions(paths.CONTAINER_AGY_ROOT)
    prepare_repository_guidance(config, workspace, agent, rest)
    reservation = host_k3s.reserve(config, options, workspace) if reserves else None
    try:
        # Global integrations were applied by the package hook; only launch state follows.
        env[PRESSURE_REAP_OPT_OUT] = "1"
        proxy = agent_proxy_environment(config, inherited_proxy)
        credentials, notification_proxy = session_notifications(config, agent, rest, host_env=env)
        # The parent grant cannot address the nested CLI's pane, even for the same agent.
        inherited_route = (notify_service.route_environment(env, inherited=True)
                           if managed and notification_invocation(config, agent, rest, env) else {})
        notifications = bool(credentials or inherited_route)
        if bundled_agy:
            strip_unforwarded_agy_credentials(config, env)
        elif managed and agent == "freehand":
            # A key inherited from a shell box would silently choose Freehand's billing source.
            strip_unforwarded_agy_credentials(config, env, (*PROVIDER_API_KEY_ENV, *freehand.API_KEY_ENV))
        env.update(config.box.env.set)
        if agent == "freehand":
            env["FREEHAND_HOME"] = str(paths.FREEHAND_HOME)
            if api_provider:
                freehand.bind_key(config, api_provider, env)
            warn(freehand.BOX_NOTICE if managed else freehand.HOST_NOTICE)
        elif api_provider and (variable := freehand.key_name(api_provider)) in os.environ:
            # A Freehand parent kept this key out of the snapshot. Restore
            # just its handoff for _external, which binds the child's own auth.
            if not config.agents.external_apis[api_provider].api_key:
                env[variable] = os.environ[variable]
        if agent == "agy":
            env = agy.native_environment(env)
            if not nested and config.agents.agy.workflow_permissions and agy.interactive(rest, batch=True):
                # Match the workflow directory allowed by the host profile.
                if state_roots(env)[2] != WORKFLOW_STATE:
                    from .personal_config import record_environment
                    record_environment(config, ("AGENT_BOX_WORKFLOW_STATE",))
                    env["AGENT_BOX_WORKFLOW_STATE"] = str(WORKFLOW_STATE)
        if "PATH" in config.box.env.set:
            env["PATH"] = coordinator_path(env)
        if bundled_agy and config.box.links.enabled:
            env = agy.login_environment(rest, env)
        if nested:
            env.pop(host_k3s.ENV, None)
            env.pop(host_k3s.CHILD_ENV, None)
            if policy is not None and config.box.k3s.enabled:
                env["KUBECONFIG"] = str(kubeconfigs.CONTAINER_K3S_KUBECONFIG)
        if bundled_mcode:
            explicit = mcode_explicit_env(config, options)
            data = {} if api_provider else mcode.workspace_environment(rest, env, cwd=workspace.cwd, explicit=explicit)
            if mcode.PROFILE_DIR_ENV in data:
                profile = paths.mcode_profile_name(Path(data[mcode.PROFILE_DIR_ENV]))
                if not profile:
                    raise AgentBoxError(mcode.profile_unavailable_error("default"))
                if not mcode.profile_mounted(profile):
                    raise AgentBoxError(mcode.profile_mount_error(profile))
            # A managed MiniMax child otherwise ignores both directory aliases
            # with --profile and falls back to the native home outside box state.
            for key in ("__MAVIS_RUNTIME_MANAGED", "MAVIS_DATA_DIR", mcode.PROFILE_DIR_ENV):
                env.pop(key, None)
            env.update(data)
        elif agent == "mcode" and not api_provider:
            explicit = mcode_explicit_env(config, options)
            data = mcode.account_environment(env, workspace.cwd, explicit)
            if data:
                if any(key in explicit and env.get(key) for key in (mcode.DATA_ENV, "MAVIS_DATA_DIR")):
                    env.pop("__MAVIS_RUNTIME_MANAGED", None)
                elif mcode.selects_native_profile(env, mcode.invocation(rest)):
                    # Account observers do not replay the CLI arguments.
                    # Do not let inherited aliases select the parent's database.
                    env.pop(mcode.DATA_ENV, None)
                    data = {}
                env.pop("MAVIS_DATA_DIR", None)
                env.update(data)
        # Account selection above can use the parent's broker. The new CLI
        # must publish its own identity, including on a same-CLI relaunch.
        for name in SESSION_ENV:
            env.pop(name, None)
        env.update(proxy)
        from .personal_config import record_environment
        if agent == "codex" and not state_roots(env)[2].is_absolute():
            record_environment(config, ("AGENT_BOX_WORKFLOW_STATE",))  # Exported below, anchored here.
        if reservation:
            record_environment(config, (host_k3s.ENV, host_k3s.CHILD_ENV, *(["KUBECONFIG"] if config.box.k3s.enabled else [])))
        # Owned metadata describes this launch, even when box.env.set names these keys.
        env["AGENT_BOX_RUNTIME_CONFIG"] = str(session_runtime(
            config, container=False, freehand_connection=freehand_connection,
        ))
        env.pop(CLAUDE_SAFE_MODE_ENV, None)
        if claude_safe_mode_invocation(agent, rest):
            env[CLAUDE_SAFE_MODE_ENV] = "1"
        if getattr(config, "_launch", {}).get("notify") is False:
            env[notify_module.NOTIFY_OFF_ENV] = "1"
        for key in notify_module.PRIVATE_KEYS:
            env.pop(key, None)
        env.update(inherited_route)
        # agent-box's own request channel is not part of the session it describes.
        for key in [k for k in env if k.startswith(ENV_PREFIX)]:
            del env[key]

        if reservation:
            env[host_k3s.ENV] = json.dumps([str(reservation[0]), reservation[1]])
            if config.box.k3s.enabled:
                env["KUBECONFIG"] = str(k3s.kubeconfig_path(reservation[0] / "k3s"))

        workspace_id = workspace_identity(workspace)
        browser_root = HOST_SESSIONS_ROOT / workspace_id / "browser"
        browser_output = host_browser_output_root(STATE_ROOT, workspace_id)
        browser_dir = None
        browser_command = None
        detachable = tmux_enabled(agent, options.tmux) and host_interactive_invocation(agent, rest)
        tmux = shutil.which("tmux") if detachable else None
        session_name = None
        session_tools = browser_invocation(agent, rest)
        browser_problems = browser_warnings(config, agent) if session_tools else []
        for problem in browser_problems:
            warn(problem)
        if session_tools and config.box.browser.active() and not browser_problems:
            browser_dir = browser_root / uuid.uuid4().hex
            try:
                broker = {}
                if agent == "freehand":
                    session_name = tmux_session_name(agent) if tmux else None
                    broker = {"host_root": browser_root.parent, "session": session_name or ""}
                browser_command = browser.prepare(browser_dir, workspace.host_root, workspace.cwd,
                                                  workspace=workspace_id, output_dir=browser_output / browser_dir.name,
                                                  **broker)
                if agent == "freehand":
                    env[browser.FREEHAND_SOCKET] = str(browser_dir / "mcp.sock")
                record_workspace_path(workspace_id, str(workspace.host_root.resolve()))
            except (AgentBoxError, OSError) as exc:
                warn(f"browser unavailable: {exc}; starting without it")
                browser_dir = None
                browser_command = None
                env.pop(browser.FREEHAND_SOCKET, None)
        personal_dir = None
        personal_command = None
        if session_tools and config.host.personal_browser.enabled and agent != "freehand":
            try:
                desktop, notice = personal_browser.prepare(config.host.personal_browser)
                print(f"agent-box: personal browser: {notice}", file=sys.stderr)
                personal_dir = browser_root / uuid.uuid4().hex
                personal_command = browser.prepare(personal_dir, workspace.host_root, workspace.cwd,
                                                   workspace=workspace_id, desktop=desktop,
                                                   output_dir=browser_output / personal_dir.name)
                record_workspace_path(workspace_id, str(workspace.host_root.resolve()))
            except (AgentBoxError, OSError) as exc:
                warn(f"personal browser unavailable: {exc}")
                personal_dir = None
                personal_command = None
        workflow_overrides = codex_workflow_overrides(rest, config) if agent == "codex" else []
        if agent == "codex":
            workflow_overrides += browser_codex_overrides(browser_dir, browser_command)
            workflow_overrides += browser_codex_overrides(personal_dir, personal_command, server_name=personal_browser.SERVER)
        agent_args = permission_args(agent, rest, config, host=True, api_provider=api_provider)
        if agent == "claude" and is_claude_session_invocation(rest):
            browser_args = browser_claude_args(browser_dir, browser_command)
            browser_args += browser_claude_args(personal_dir, personal_command, server_name=personal_browser.SERVER)
            agent_args = claude_session_args(agent_args, browser_args, config=config, profiles=profiles, host_env=env)
        command = [executable, *(arg for override in workflow_overrides for arg in ("-c", override)), *agent_args]
        if agent in {"mcode", "agy"}:
            browsers = {name: cmd for name, cmd in ((BROWSER_MCP_SERVER_NAME, browser_command),
                                                    (personal_browser.SERVER, personal_command)) if cmd}
        remote = (remote_control_invocation(agent, rest, options, api_provider=api_provider)
                  and getattr(config.agents, agent).remote_control)
        env.pop(workflow_state.HANDOFF_DIR_ENV, None)
        roots = []
        if agent == "codex":
            _, local, state = state_roots(env)
            # On the host, commands derive the same directory themselves. Exporting it would
            # look like the owner's choice and win over the directories of the next project.
            exported = bool(env.get("AGENT_BOX_WORKFLOW_STATE")) or inside_box() or not state.is_absolute()
            state = workspace.cwd / state
            roots = codex_workflow_storage(config, rest, workspace.cwd, state,
                                           default_state=workspace.cwd / local / "workflow", environ=env)
            if roots and not remote:
                if exported:
                    env["AGENT_BOX_WORKFLOW_STATE"] = str(state.resolve())
                env[workflow_state.HANDOFF_DIR_ENV] = str(roots[0])
                command[1:1] = [arg for path in roots for arg in ("--add-dir", str(path))]
        desktop_created = desktop_launch(config, agent, rest)
        herdr_terminal = bool(desktop_created)
        if agent == "mcode":
            command = mcode_bridge.command(command, browsers, notifications=bool(notifications), desktop=herdr_terminal,
                                            skills=mcode_bridge.shared_skills() if session_tools else None)
            # Quota, managed roles and Herdr inherit the account without argv.
            call = mcode.invocation(rest)
            if call.profile is not None:
                mcode.check_profile(call.profile)
                env["MINIMAX_PROFILE"] = call.profile
            if call.data_dir:
                env[mcode.DATA_ENV] = str(workspace.cwd / call.data_dir)
        elif agent == "agy":
            if (not os.environ.get("AGENT_BOX_RUNTIME_CONFIG") and config.workflow.enabled
                    and config.agents.agy.workflow_permissions and agy.workflow_git_candidate(rest)):
                roots = [directory] if (directory := agy_workflow_git(config, workspace.cwd, env)) else []
                if roots:
                    env.update(agy_workflow_shell(env))
                    command = [command[0], *agy.workflow_git_args(command[1:], roots[0])]
            settings_path = None
            if not api_provider:
                report = []
                settings_path = agy_settings.session_settings(config, rest, Path(env["AGENT_BOX_RUNTIME_CONFIG"]),
                                                              report=report)
                for problem in report:
                    warn(problem)
            command = agy_bridge.command(command, browsers, settings=settings_path, remote=remote)
        for name in herdr.PRIVATE_ENV:
            env.pop(name, None)
        codex_no_daemon = agent == "codex" and (
            herdr_terminal or codex_notification_session(config, rest, env, granted=bool(notifications))
        )
        if agent == "codex" and not remote:
            if codex_no_daemon and not api_provider:
                command = herdr.codex_args(command, env=env, cwd=str(workspace.cwd))
                credentials = codex_control_credentials(credentials, command)
            else:
                credentials = codex_control_credentials(credentials)
        if api_provider:
            command = external_command(command, agent, api_provider, container=False, codex_no_daemon=codex_no_daemon)
        elif remote:
            command = remote_control_command(command, agent, config, container=False, fallback_roots=roots,
                                             codex_no_daemon=codex_no_daemon,
                                             wait_for_connection=options.overrides.get("remote-control") is True)
        provider_remote = remote or native_remote_control_flag(agent, rest)
        if (agent == "agy" and notifications and interactive_terminal(agent, rest)
                and not remote and not (herdr_terminal and tmux)):
            command = [*helper(False), "_session", "agy", "--notify-only", *command]
        if detachable:
            if tmux is not None:
                if herdr_terminal:
                    key = uuid.uuid4().hex
                    desktop_env = env | {herdr.RUN_ENV: f"{agent}/{key}"}
                    if agent == "agy":
                        desktop_env[herdr.AGY_EXECUTABLE_ENV] = executable
                    desktop_command = [*helper(False), "_herdr-pane", agent, *command]
                    with ExitStack() as rollback:
                        def prepare_recovery():
                            herdr.start_record(key, agent, workspace, config, options, rest, api_provider,
                                               created_ms=desktop_created,
                                               workflow_dirs=roots if agent == "agy" or workflow_state.HANDOFF_DIR_ENV in env else (),
                                               route_env=desktop_env)
                            rollback.callback(herdr.retire, agent, key)

                        def commit_recovery():
                            herdr.confirmed_start(agent, rollback)

                        try:
                            return host_tmux_launch(workspace, agent, desktop_command, desktop_env, tmux, herdr_key=key,
                                                    before_start=prepare_recovery, on_started=commit_recovery,
                                                    api_provider=api_provider, notification_credentials=credentials,
                                                    notification_proxy=notification_proxy, provider_remote=provider_remote)
                        except HerdrStateUnavailable as exc:
                            if herdr.recovering():
                                raise
                            warn(f"{exc}; starting an ordinary tmux session")
                            command = [*helper(False), "_herdr-pane", agent, "--status-only", *command]
                            env[herdr.HELPERS_ENV] = str(Path(tmux).resolve())
                try:
                    return host_tmux_launch(workspace, agent, command, env, tmux, api_provider=api_provider,
                                            notification_credentials=credentials, notification_proxy=notification_proxy,
                                            provider_remote=provider_remote, session_name=session_name)
                finally:
                    if herdr_terminal:
                        herdr.clear_status()
            warn("tmux not found; starting directly without detach/attach support")
        herdr.require_recovery_terminal()
        if herdr_terminal:
            warn(herdr.direct_notice(agent, True, api_provider, str(workspace.host_root), rest, environment=env, options=options))
        if reservation:
            command = [sys.executable, "-I", "-S", str(HOST_SESSION_RUNNER), "--direct", *command]
        try:
            origin = notification_origin(workspace, agent)
            with notify_service.launch(origin, credentials, proxy=notification_proxy) as grant:
                return shell_status(subprocess.call(command, cwd=str(workspace.cwd), env=env | grant))
        finally:
            if herdr_terminal:
                herdr.clear_status()

    finally:
        if reservation:
            host_k3s.release_after_launch(*reservation, pending=True)


def external_command(command: list[str], agent: str, name: str, *, container: bool, codex_no_daemon=False) -> list[str]:
    launcher = helper(container)
    probe = ["--codex-no-daemon"] if codex_no_daemon and agent == "codex" else []
    return [*launcher, "_external", *probe, name, agent, *command]


def remote_control_command(command: list[str], agent: str, config: Config, *, container: bool, fallback_roots=(),
                           codex_no_daemon=False, wait_for_connection: bool = False) -> list[str]:
    if not getattr(config.agents, agent).remote_control:
        return command
    launcher = helper(container)
    # Codex adds these directories only when it falls back to a local session.
    local = ["--local-handoffs", *map(str, fallback_roots)] if agent == "codex" and fallback_roots else []
    probe = ["--no-daemon-fallback"] if codex_no_daemon and agent == "codex" else []
    wait = ["--wait-for-connection"] if wait_for_connection and agent == "codex" else []
    return [*launcher, "_session", agent, *probe, *wait, *local, *command]


def remote_control_invocation(agent: str, rest: list[str], options: LaunchOptions | None = None, *,
                              api_provider: str = "") -> bool:
    if api_provider:
        if options and options.overrides.get("remote-control"):
            warn("Remote Control is unavailable with ext. This session is local only.")
        return False
    if not interactive_terminal(agent, rest):
        return False
    if agent in {"claude", "codex", "agy"}:
        return True
    if options and options.overrides.get("remote-control"):
        warn(f"Remote Control is unavailable for {agent}. This session is local only.")
    return False


def native_remote_control_flag(agent: str, rest: list[str]) -> bool:
    """Recognize phone control requested directly through the provider CLI."""
    if agent == "agy":
        return any(name == "remote-control" and value not in {"0", "f", "F", "false", "False", "FALSE"}
                   for name, value in agy.native_options(rest))
    if agent == "claude":
        flags = rest[:rest.index("--")] if "--" in rest else rest
        return any(arg.partition("=")[0] in {"--remote-control", "--rc"} for arg in flags)
    return False


def interactive_terminal(agent: str, rest: list[str]) -> bool:
    if agent not in LAUNCH_AGENTS or not (sys.stdin.isatty() and sys.stdout.isatty()):
        return False
    flags = rest[:rest.index("--")] if "--" in rest else rest
    if agent == "claude" and any(arg in _CLAUDE_BACKGROUND_FLAGS for arg in flags):
        return False
    return host_interactive_invocation(agent, rest)


_CODEX_VALUE_OPTIONS = external_value_options("codex") | {
    "-p", "--profile", "--local-provider", "--remote", "--remote-auth-token-env",
}


def _codex_launch_positions(rest):
    tokens = enumerate(rest[:rest.index("--")] if "--" in rest else rest)
    for index, arg in tokens:
        yield index, arg
        if arg in _CODEX_VALUE_OPTIONS:
            next(tokens, None)


def codex_launch_tokens(rest: list[str]):
    """Option values and arguments after -- cannot select a command or a flag."""
    for _, arg in _codex_launch_positions(rest):
        yield arg


_CODEX_PERMISSION_SETTINGS = {"approval_policy", "sandbox_mode", "sandbox_workspace_write",
                              "permissions", "default_permissions", "profile"}


def _codex_permission_args(rest, connection):
    if not host_interactive_invocation("codex", rest, batch=True):
        return rest
    if connection and _CODEX_PERMISSION_SETTINGS.intersection(connection.codex.config):
        return rest
    command = None
    insert = 0
    for index, arg in _codex_launch_positions(rest):
        key, equals, value = arg.partition("=")
        if arg.startswith(("-a", "-s", "-p")) or key in {
            "--ask-for-approval", "--sandbox", "--profile", "--permissions", "--full-auto",
            "--dangerously-bypass-approvals-and-sandbox", "--yolo", "--remote",
        }:
            return rest
        if key in {"-c", "--config"} or arg.startswith("-c"):
            if key not in {"-c", "--config"}:
                value = arg[2:]
            elif not equals:
                value = rest[index + 1] if index + 1 < len(rest) else ""
            # Only parse the root as TOML. Codex accepts plugin IDs like name@market
            # in later segments and bare strings as values.
            root = re.match(r"""\s*("(?:[^"\\]|\\.)*"|'[^']*'|[^.=]*)""", value)[1]
            try:
                fields = tomllib.loads(root + "=0")
            except ValueError:
                return rest
            if _CODEX_PERMISSION_SETTINGS.intersection(fields):
                return rest
        if command is None and not arg.startswith("-"):
            command = arg
            if command in {"app", "mcp-server"}:
                return rest
            # exec has its own permission options, including for exec resume and exec review.
            if command in {"exec", "e"}:
                insert = index + 1
    return [*rest[:insert], "--dangerously-bypass-approvals-and-sandbox", *rest[insert:]]


def permission_args(agent, rest, config, *, host=False, api_provider=""):
    """Apply ordinary launch opt-ins before API, browser and Remote Control wrappers."""
    if agent == "freehand" or (host and inside_box()) or os.environ.get("AGENT_BOX_MANAGED_ROLE"):
        return rest
    settings = getattr(config.agents, agent)
    if not (settings.host_bypass_permissions if host else settings.bypass_permissions):
        return rest
    if agent == "codex":
        return _codex_permission_args(rest, config.agents.external_apis.get(api_provider))
    if agent == "agy":
        return agy.permission_args(rest)
    if agent == "mcode":
        index = mcode.invocation(rest).permission_index
        if index is not None:
            return [*rest[:index], "--permission", "full", *rest[index:]]
    if agent == "claude" and is_claude_session_invocation(rest) and not information_invocation(agent, rest):
        flags = rest[:rest.index("--")] if "--" in rest else rest
        if not any(arg.partition("=")[0] in {
            "--dangerously-skip-permissions", "--allow-dangerously-skip-permissions",
            "--permission-mode", "--permission-prompt-tool", "--safe-mode", "--settings",
            "--allowedTools", "--allowed-tools", "--disallowedTools", "--disallowed-tools", "--tools",
        } for arg in flags):
            return ["--dangerously-skip-permissions", *rest]
    return rest


def host_interactive_invocation(agent: str, rest: list[str], *, batch=False, fresh=False) -> bool:
    """Keep batch and management commands direct even at a real terminal."""
    flags = rest[:rest.index("--")] if "--" in rest else rest
    if agent == "mcode":
        return mcode.interactive(rest, batch=batch)
    if agent == "agy":
        return agy.interactive(rest, batch=batch)
    if agent == "freehand":
        return freehand.interactive(rest, batch=batch)
    if agent == "claude":
        command = flags
        if command[:1] == ["--model"]:
            command = command[2:]
        elif command and (command[0].startswith("--model=") or command[0] in {
                "--dangerously-skip-permissions", "--allow-dangerously-skip-permissions"}):
            command = command[1:]
        if command[:1] == ["import"]:
            return False
        return is_claude_session_invocation(rest) and (batch or not claude_batch_invocation(flags))
    if information_invocation(agent, rest):
        return False
    commands = {"agents", "exec", "e", "review", "login", "logout", "mcp", "plugin",
                "app-server", "remote-control", "completion", "update", "doctor", "sandbox",
                "debug", "apply", "a", "queue", "archive", "delete", "migrate-rollouts",
                "unarchive", "cloud", "exec-server", "features", "migrate-nfs-db", "help"}
    if batch:
        commands -= {"exec", "e", "review"}
    if fresh:
        commands.update(("resume", "fork"))
    for arg in codex_launch_tokens(rest):
        if fresh and (arg.partition("=")[0] in ("--worktree", "--remote", "--cd")
                      or arg.startswith(("-C", "-w"))):
            return False
        if not arg.startswith("-"):
            if arg in commands:
                return False
            if not fresh:
                return True
    return True


def host_tmux_launch(workspace: Workspace, agent: str, command: list[str],
                     environment: dict[str, str], executable: str, *, herdr_key=None, before_start=None,
                     on_started=None, api_provider: str | None = None, notification_credentials=None,
                     notification_proxy: str = "", provider_remote: bool = False, session_name=None) -> int:
    from .paths import private_host_tmux_socket
    shell = shutil.which("bash")
    if shell is None:
        raise AgentBoxError("host tmux requires bash on PATH; install it or use --no-tmux")
    shell = str(Path(shell).resolve())
    executable = str(Path(executable).resolve())
    root = HOST_SESSIONS_ROOT / workspace_identity(workspace)
    if herdr_key and private_host_tmux_socket(root) is None:
        raise HerdrStateUnavailable("Herdr recovery: private host tmux socket path is too long")
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    record_workspace_path(workspace_identity(workspace), str(workspace.host_root.resolve()))
    existing = tmux_sessions(None, host_root=root, desktop=False)
    if existing:
        print(f"agent-box: host sessions already running ({', '.join(existing)}); "
              "return with 'agent-box --host attach'", file=sys.stderr)
    name = session_name or tmux_session_name(agent, herdr_key)
    # A writable project may contain the configurable state root. The shell
    # recorder must never follow a directory entry a box can replace.
    private = private_host_launch_root(root.name)
    session = TmuxSession(name, (root if herdr_key else private) / f"{name}.status", root.name)
    if host_k3s.ENV in environment:
        host_k3s.register_tmux(environment[host_k3s.ENV], session.name, root)
    env_path = session_environment_path(session, private)
    wrapped = session.wrap([sys.executable, "-I", "-S", str(HOST_SESSION_RUNNER), str(env_path), *command],
                           host_root=root, cwd=workspace.cwd, shell=shell)
    wrapped[0] = executable
    # The server must not retain credentials or source BASH_ENV from its first
    # launcher. The pane runner supplies the full, current per-launch env. The
    # locale is no credential and cannot be dropped: tmux reads UTF-8 support
    # from the *client's* locale and draws "_" for every other character, and
    # the first client is also the server.
    server_env = {"PATH": os.defpath, "TERM": environment.get("TERM", "xterm-256color")}
    for key in ("LANG", "LC_ALL", "LC_CTYPE"):
        if locale_value := environment.get(key):
            server_env[key] = locale_value
    replacing = herdr_key and herdr.recovering()
    if herdr_key:
        environment = environment | {herdr.HELPERS_ENV: executable}
    if replacing:
        environment[herdr.HOST_ADMISSION_ENV] = f"{agent}/{herdr_key}"
    launch_finished = False
    notification = ExitStack()
    try:
        origin = notification_origin(workspace, agent, session, host_root=root, executable=executable,
                                     provider_remote=provider_remote)
        if replacing and not inside_box():
            notify_service.retire_host_target(origin)
        grant = notification.enter_context(notify_service.launch(
            origin, notification_credentials, proxy=notification_proxy,
        ))
        environment = environment | grant
        notify_service.mark_pane(wrapped, name, notification_credentials, grant)
        if on_started:
            # A successful detached creation is tmux's acknowledgement. Stop can
            # now see and kill the pane even if it runs before the client attaches.
            wrapped.insert(wrapped.index("new-session") + 1, "-d")
            channel = "agent-box-ready-" + herdr_key
            wrapped.extend([";", "set-hook", "-t", "=" + name + ":", "client-attached", "wait-for -S " + channel])
            with host_k3s.admission_lock(), workspace_transition_lock(workspace):
                before_start()
                try:
                    write_session_environment(env_path, environment)
                except OSError as exc:
                    raise herdr.state_unavailable(env_path.parent, exc) from exc
                committed = False
                try:
                    rc = subprocess.call(wrapped, cwd=str(workspace.cwd), env=host_tmux_env(server_env))
                    if rc:
                        if herdr.recovering():
                            raise AgentBoxError("Herdr replacement pane did not start; retry the original recovery")
                        return rc
                    if not replacing:
                        on_started()
                    committed = True
                finally:
                    if not committed and name in tmux_sessions(None, host_root=root, desktop=True):
                        subprocess.run(tmux_argv("kill-session", "-t", "=" + name, host_root=root, desktop=True),
                                       env=host_tmux_env(), capture_output=True)
            attach = tmux_argv("attach-session", "-t", "=" + name, host_root=root, desktop=True)
            if replacing:
                kill = tmux_argv("kill-session", "-t", "=" + name, host_root=root, desktop=True)
                try:
                    process = subprocess.Popen(attach, env=host_tmux_env())
                    herdr.admit_host_replacement(process, agent, herdr_key, workspace)
                    on_started()
                except BaseException:
                    with suppress(OSError, subprocess.SubprocessError):
                        subprocess.run(kill, env=host_tmux_env(), capture_output=True, timeout=5)
                    raise
                rc = process.wait()
            else:
                rc = subprocess.call(attach, env=host_tmux_env())
        else:
            with host_k3s.admission_lock():
                write_session_environment(env_path, environment)
            rc = subprocess.call(wrapped, cwd=str(workspace.cwd), env=host_tmux_env(server_env))
        if herdr_key:
            herdr.clear_status()
        launch_finished = True
        crashed = herdr_key and herdr.recorded_exit(session.status_path)
        if herdr_key and crashed is None:
            crashed = rc != 0 or name not in tmux_sessions(None, host_root=root, strict=True, desktop=True)
        rc = session.finish(None, rc, host_root=root, workspace_root=str(workspace.host_root), api_provider=api_provider)
        notification.close()
        return herdr.recover_crash(herdr_key, rc) if crashed else rc
    except OSError:
        if not launch_finished:
            env_path.unlink(missing_ok=True)
        raise
    finally:
        notification.close()
        # A user can detach before the pane has consumed its environment.
        retire_finished_handoff(env_path, session, None, host_root=root)


def stop_host_sessions(root: Path, *, previously_stopped=()) -> list[str]:
    """Stop the workspace tmux servers once their Desktop recorders have exited."""
    private = private_host_launch_root(root.name)
    tmux = shutil.which("tmux")
    names = tmux_sessions(None, host_root=root) if tmux else []
    if (root / "browser").exists():
        browser.stop(root.name, "host")
    for desktop in dict.fromkeys(map(desktop_session, names)):
        result = subprocess.run(tmux_argv("kill-server", host_root=root, desktop=desktop), capture_output=True, text=True,
                                env=host_tmux_env())
        if result.returncode:
            raise AgentBoxError(f"could not stop host sessions: {result.stderr.strip()}")
    names = list(dict.fromkeys([*names, *previously_stopped]))
    for name in names:
        agent, _, key = name.partition("-")
        if agent in LAUNCH_AGENTS and re.fullmatch(r"(?:[0-9a-f]{12}|[0-9a-f]{32})", key):
            directory = root if desktop_session(name) else private
            (directory / f"{name}.status").unlink(missing_ok=True)
            (root / f"{name}.env.json").unlink(missing_ok=True)
    if tmux:
        retire_session_environments(root, stopped_sessions=names)
        retire_session_environments(private, stopped_sessions=names)
    return names


def host_session_main(args: list[str], *, stop: bool = False, workspace_root: str = "", preserve_status=False,
                      recovery_scope=None) -> int:
    command = "stop" if stop else "attach"
    if (stop and args) or len(args) > 1:
        raise AgentBoxError(f"usage: agent-box --host {command}" + ("" if stop else " [session]"))
    if not stop and not shutil.which("tmux"):
        raise AgentBoxError("tmux not found on the host")
    if not stop and not (sys.stdin.isatty() and sys.stdout.isatty()):
        raise AgentBoxError("agent-box --host attach needs a terminal")
    workspace = resolved_workspace(workspace_root)
    root = HOST_SESSIONS_ROOT / workspace_identity(workspace)
    if stop:
        def lock():
            return workspace_transition_lock(workspace)

        # Revoke recovery and deliver stop markers before shared owner shutdown.
        with ExitStack() as reservations:
            with lock():
                private_host_launch_root(root.name)
                recorded = herdr.request_host_recorder_stops(root, reservations)
            herdr.wait_host_recorder_stops(root, recorded)
            owned = host_k3s.stop(workspace_runtime_state(workspace).root)
            with herdr.host_recorders_stopped(lock, root, reservations) as remaining:
                names = stop_host_sessions(root, previously_stopped=[*recorded, *remaining])
        names = list(dict.fromkeys([*names, *owned]))
        if not names:
            print("agent-box: no host sessions for this project", file=sys.stderr)
            return 0
        print(f"agent-box: ended {len(names)} host session(s) for this project", file=sys.stderr)
        return 0
    target_server = desktop_session(args[0]) if args else None
    names = tmux_sessions(None, host_root=root, desktop=target_server, on_partial=warn)
    name = choose_session(names, args[0] if args else None, location="this project's host server")
    argv = tmux_argv("attach-session", "-d", "-t", "=" + name, host_root=root, desktop=desktop_session(name))
    ordinary = ordinary_session(name, private_host_launch_root(root.name))
    if not preserve_status and desktop_session(name):
        process = herdr.start_attachment(subprocess.Popen, argv, name, root.name, host=True, env=host_tmux_env())
        rc = process.wait()
    elif recovery_scope is not None:
        with host_k3s.admission_lock(), workspace_transition_lock(workspace):
            if not recovery_scope.is_file():
                raise AgentBoxError("Herdr recovery was stopped before attachment")
            process = subprocess.Popen(argv, env=host_tmux_env())
        rc = process.wait()
    elif ordinary and not preserve_status:
        with ExitStack() as attachment:
            reservation = ordinary.reserve_attachment(attachment)
            rc = subprocess.call(argv, env=host_tmux_env())
            rc = ordinary.finish(None, rc, host_root=root, workspace_root=str(workspace.host_root),
                                 reservation=reservation)
    else:
        rc = subprocess.call(argv, env=host_tmux_env())
    if herdr.terminal(True):
        herdr.clear_status()
    if preserve_status or ordinary:
        return rc
    status = root / f"{name}.status"
    if desktop_session(name):
        recorded = herdr.recorded_exit(status)
        crashed = bool(recorded) if recorded is not None else rc != 0 or not tmux_session_exists(None, name, host_root=root)
        rc = TmuxSession(name, status, root.name).finish(None, rc, host_root=root, workspace_root=str(workspace.host_root))
        return herdr.recover_attachment(name, rc, workspace_id=root.name, host=True) if crashed else rc
    return TmuxSession(name, status).finish(None, rc, host_root=root)
