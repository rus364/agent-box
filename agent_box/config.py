"""The single agent-box configuration file.

One small, versioned JSON document under the normal XDG config location
(``~/.config/agent-box/config.json`` by default, mode 0600 because it may hold
a Telegram bot token). ``agent-box config`` is the interactive front end; this
module is only the schema, load and save.

Design rules this file exists to enforce:

* **Every host integration that exposes credentials is opt-in.** Notably a
  GitHub token is never taken from the host just because ``gh`` happens to be
  authenticated -- ``credentials.github.token`` must be turned on deliberately. Same for
  copying the host's ``~/.config/gh`` (which contains that token on disk).
* **Defaults are the safe answer.** A fresh install runs the container with no
  host credentials beyond the agents' own logins: Claude/Codex config
  directories, MiniMax Code's ``auth/`` directory and Antigravity CLI's OAuth
  token (see ``AgentsConfig``). MiniMax and Antigravity databases, sessions and
  settings stay private per workspace.
* **No framework.** Flat dataclasses, one version integer, explicit
  ``to_dict``/``from_dict``. Unknown keys are dropped on save rather than
  round-tripped, so the file always matches the shipped schema.

The workflow and tracker sections are opt-in. Provider connections hold
credentials globally; project_config validates the explicit repository subset
for launch and workflow policy alongside tracker identity. Stored schema versions
are independent of package SemVer; migrations run before parsing known fields.
"""
from __future__ import annotations

import os
import re
import stat
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import Any
from urllib.parse import quote, urlsplit, urlunsplit

from .atomicio import read_json
from .errors import AgentBoxError
from . import agy, migrations, networking
from .paths import CONFIG_FILE
from .usage_config import checked_layout
from . import mcode
from .external_config import API_EFFORTS, CLI_MODEL_DEFAULTS, ExternalProvider, parse_connections, valid_model, valid_name

VERSION = migrations.GLOBAL_CONFIG.version
SECRET_MODE = stat.S_IRUSR | stat.S_IWUSR


def _bool(data: Any, key: str, default: bool) -> bool:
    value = data.get(key, default) if isinstance(data, dict) else default
    return bool(value) if isinstance(value, bool) else default


def _str(data: Any, key: str) -> str:
    value = data.get(key) if isinstance(data, dict) else None
    return str(value).strip() if isinstance(value, (str, int)) else ""


def _is_env_name(name: str) -> bool:
    """A POSIX-shaped variable name, so a malformed entry cannot inject argv.

    Everything here ends up as a ``--env`` flag. A name carrying ``=`` or
    whitespace would either split into something else entirely or silently
    define a different variable, so a bad entry is dropped on load rather
    than carried to Podman.
    """
    return bool(name) and not name[0].isdigit() and all(
        c.isalnum() or c == "_" for c in name)


_FRESH_USAGE_SETUP = (
    "Back up config.json, remove the unsupported Usage settings, then configure Usage in agent-box config."
)


def _read_usage(data, *, saved=False):
    claude = _mapping(_mapping(data.get("agents")).get("claude"))
    statusline = claude.get("statusline", {})
    try:
        if not isinstance(statusline, dict) or statusline.keys() - {"enabled"}:
            raise AgentBoxError("agents.claude.statusline: Unsupported Claude status-line settings")
        return checked_layout(data.get("usage", {}))
    except AgentBoxError as exc:
        if saved:
            raise AgentBoxError(f"{exc}. {_FRESH_USAGE_SETUP}") from None
        raise


class _GlobalConfigSchema(migrations.Schema):
    def prepare(self, data):
        prepared = super().prepare(data)
        # The writer also checks the previous document under its storage lock.
        _read_usage(prepared, saved=True)
        return prepared


_GLOBAL_CONFIG = _GlobalConfigSchema(
    migrations.GLOBAL_CONFIG.name, version=VERSION, key=migrations.GLOBAL_CONFIG.key,
    steps=migrations.GLOBAL_CONFIG.steps,
)


@dataclass
class StatuslineConfig:
    """Whether agent-box reconciles Claude's native status-line slot."""
    #: Keep Claude's ``statusLine`` pointed at ``agent-box statusline``.
    #:
    #: Defaults on, unlike every other integration here, because it is the one
    #: setting that exposes nothing: no credential leaves the host and nothing
    #: reaches the container that was not already mounted. What it costs is a
    #: line of Claude's own UI, which agent-box gives back the moment the
    #: setting is turned off. A status line someone else configured is never
    #: overwritten -- see ``agent_box.claude_settings.reconcile_statusline``.
    enabled: bool = True

    def to_dict(self) -> dict[str, Any]:
        return {"enabled": self.enabled}

    @classmethod
    def from_dict(cls, data: Any) -> "StatuslineConfig":
        return cls(enabled=_bool(data, "enabled", True))


@dataclass
class ClaudeConfig:
    #: Remote access is opt-in and applies to new interactive launches only.
    remote_control: bool = False
    #: Container isolation does not imply consent to bypass CLI permissions.
    bypass_permissions: bool = False
    statusline: StatuslineConfig = field(default_factory=StatuslineConfig)
    host_bypass_permissions: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {"remote_control": self.remote_control,
                "bypass_permissions": self.bypass_permissions,
                "host_bypass_permissions": self.host_bypass_permissions,
                "statusline": self.statusline.to_dict()}

    @classmethod
    def from_dict(cls, data: Any) -> "ClaudeConfig":
        return cls(
            remote_control=_bool(data, "remote_control", False),
            bypass_permissions=_bool(data, "bypass_permissions", False),
            host_bypass_permissions=_bool(data, "host_bypass_permissions", False),
            statusline=StatuslineConfig.from_dict(_mapping(data).get("statusline")),
        )


@dataclass
class NativeAgentWaitConfig:
    """Cache-aware cadence for root coordinators waiting on native agents."""

    enabled: bool = True
    interval_seconds: int = 28 * 60

    def to_dict(self) -> dict[str, Any]:
        return {"enabled": self.enabled, "interval_seconds": self.interval_seconds}

    @classmethod
    def from_dict(cls, data: Any) -> "NativeAgentWaitConfig":
        result = cls()
        result.enabled = _bool(data, "enabled", result.enabled)
        result.interval_seconds = _number(data, "interval_seconds", result.interval_seconds)
        return result

    def validate(self) -> list[str]:
        value = self.interval_seconds
        if not isinstance(value, int) or not 10 <= value <= 3600:
            return ["agents.codex.native_agent_wait.interval_seconds must be between 10 and 3600"]
        return []


@dataclass
class CodexConfig:
    #: Remote access is opt-in; a session never switches the shared daemon.
    remote_control: bool = False
    #: The box and the host need independent consent to disable the sandbox.
    bypass_permissions: bool = False
    native_agent_wait: NativeAgentWaitConfig = field(default_factory=NativeAgentWaitConfig)
    host_bypass_permissions: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {"remote_control": self.remote_control,
                "bypass_permissions": self.bypass_permissions,
                "host_bypass_permissions": self.host_bypass_permissions,
                "native_agent_wait": self.native_agent_wait.to_dict()}

    @classmethod
    def from_dict(cls, data: Any) -> "CodexConfig":
        return cls(
            remote_control=_bool(data, "remote_control", False),
            bypass_permissions=_bool(data, "bypass_permissions", False),
            host_bypass_permissions=_bool(data, "host_bypass_permissions", False),
            native_agent_wait=NativeAgentWaitConfig.from_dict(_mapping(data).get("native_agent_wait")),
        )

    def validate(self) -> list[str]:
        return self.native_agent_wait.validate()


# A launchable CLI can precede its API adapter and workflow role support.
AGENT_LABELS = {"claude": "Claude Code", "codex": "Codex", "mcode": "MiniMax Code", "agy": "Antigravity CLI",
                "freehand": "Freehand"}
LAUNCH_AGENTS = tuple(AGENT_LABELS)
EXTERNAL_ENDPOINTS = tuple(name for name in LAUNCH_AGENTS if name in CLI_MODEL_DEFAULTS)
# Freehand shares another CLI's endpoint, catalog and default.
EXTERNAL_AGENTS = (*EXTERNAL_ENDPOINTS, "freehand")


def telegram_id(value: str, *, chat: bool = False) -> int | None:
    # Bot API numeric identifiers fit in 52 significant bits.
    pattern = r"-?[1-9][0-9]{0,15}" if chat else r"[1-9][0-9]{0,15}"
    return int(value) if re.fullmatch(pattern, value) and abs(int(value)) < 2**52 else None


@dataclass
class NotificationsConfig:
    """Control grants terminal access and starts disabled independently of delivery."""

    enabled: bool = False
    telegram_token: str = ""
    telegram_chat_id: str = ""
    telegram_control: bool = False
    telegram_user_id: str = ""

    @property
    def usable(self) -> bool:
        return bool(self.enabled and self.telegram_token and self.telegram_chat_id)

    @property
    def control_user(self) -> int | None:
        if self.usable and self.telegram_control and telegram_id(self.telegram_chat_id, chat=True):
            return telegram_id(self.telegram_user_id)
        return None

    def validate(self):
        # An empty ID is an unfinished setup; a name would silently leave control off.
        if not self.telegram_control:
            return []
        errors = []
        if self.telegram_chat_id and not telegram_id(self.telegram_chat_id, chat=True):
            errors.append("host.notifications.telegram_chat_id must be a numeric Telegram chat ID for session control")
        if self.telegram_user_id and not telegram_id(self.telegram_user_id):
            errors.append("host.notifications.telegram_user_id must be a positive numeric Telegram user ID")
        return errors

    def to_dict(self) -> dict[str, Any]:
        return {
            "enabled": self.enabled,
            "telegram_token": self.telegram_token,
            "telegram_chat_id": self.telegram_chat_id,
            "telegram_control": self.telegram_control,
            "telegram_user_id": self.telegram_user_id,
        }

    @classmethod
    def from_dict(cls, data: Any) -> "NotificationsConfig":
        return cls(
            enabled=_bool(data, "enabled", False),
            telegram_token=_str(data, "telegram_token"),
            telegram_chat_id=_str(data, "telegram_chat_id"),
            telegram_control=_bool(data, "telegram_control", False),
            telegram_user_id=_str(data, "telegram_user_id"),
        )


@dataclass
class GitHubConfig:
    """Both default to False on purpose.

    ``token`` runs ``gh auth token`` on the host and forwards the result as
    ``GH_TOKEN``; ``config`` copies ``~/.config/gh`` (which stores that same
    token) into the container. An earlier agent-box did the first
    unconditionally whenever ``gh`` was authenticated, which handed every
    container a live GitHub credential nobody asked for.
    """

    token: bool = False
    config: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {"token": self.token, "config": self.config}

    @classmethod
    def from_dict(cls, data: Any) -> "GitHubConfig":
        return cls(token=_bool(data, "token", False), config=_bool(data, "config", False))


@dataclass
class GitLabConfig:
    """Opt-in because the glab copy includes file/keyring tokens for multiple hosts."""

    config: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {"config": self.config}

    @classmethod
    def from_dict(cls, data: Any) -> "GitLabConfig":
        return cls(config=_bool(data, "config", False))


@dataclass
class GitConfig:
    """Git configuration exposure, split by how much of the host it reveals.

    ``identity`` seeds *only* ``user.name`` and ``user.email``, read one key
    at a time via ``git config --get``. That is what commit attribution
    actually needs and it is not a secret, so it defaults on.

    ``full_config`` copies the host's entire git configuration instead. A real
    ``~/.gitconfig`` routinely carries far more than identity --
    ``credential.helper`` entries, ``http.<url>.extraHeader`` values holding
    bearer tokens, ``url.insteadOf`` rewrites, and ``include.path``
    directives pulling in further files. Handing all of that to an agent
    container is a deliberate act, so it defaults off.
    """

    identity: bool = True
    full_config: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {"identity": self.identity, "full_config": self.full_config}

    @classmethod
    def from_dict(cls, data: Any) -> "GitConfig":
        return cls(identity=_bool(data, "identity", True), full_config=_bool(data, "full_config", False))


def _names(data, key, *, exact=False):
    """Distinct non-empty strings in their saved order: hosts trimmed and without whitespace, or ``exact``."""
    value = _mapping(data).get(key)
    names = [item if exact else item.strip() for item in value if isinstance(item, str)] if isinstance(value, list) else []
    return list(dict.fromkeys(name for name in names if name and (exact or not any(c.isspace() for c in name))))


@dataclass
class RegistriesConfig:
    """Container registry and Helm repository logins forwarded from the host.

    Off and empty by default: a forwarded login reaches every private image
    and chart behind it. The lists hold what the user ticked among the logins
    ``agent-box config`` found on the host; ``enabled`` is kept apart from them
    so ``--[no-]registries`` can turn forwarding on or off for one session
    without losing the choice. Entries are copied from the files the host's
    tools already wrote, never obtained by running a login command on the
    host: agent-box does not run the user's credential tooling.
    """

    enabled: bool = False
    #: Registry hosts; each one filters the podman and Helm OCI auth files.
    hosts: list[str] = field(default_factory=list)
    #: Helm repository names from ``repositories.yaml``.
    helm_repositories: list[str] = field(default_factory=list)

    @property
    def active(self) -> bool:
        return self.enabled and bool(self.hosts or self.helm_repositories)

    def to_dict(self) -> dict[str, Any]:
        return {"enabled": self.enabled, "hosts": list(self.hosts), "helm_repositories": list(self.helm_repositories)}

    @classmethod
    def from_dict(cls, data: Any) -> "RegistriesConfig":
        return cls(enabled=_bool(data, "enabled", False), hosts=_names(data, "hosts"),
                   # A Helm repository name is matched exactly, as Helm writes it; a host has no spaces.
                   helm_repositories=_names(data, "helm_repositories", exact=True))


@dataclass
class KubernetesConfig:
    """Kubeconfig files from the host's ``~/.kube`` forwarded into the box.

    Off and empty by default: a kubeconfig usually reaches a real cluster,
    often a production one. ``files`` holds what the user ticked among the
    kubeconfigs ``agent-box config`` found; ``enabled`` is kept apart so
    ``--[no-]kubeconfigs`` can switch forwarding for one session without
    losing the choice. Whole files are copied unchanged and never merged:
    the same context and user names recur across files, and a merged
    ``KUBECONFIG`` would silently resolve one to the wrong cluster.
    """

    enabled: bool = False
    #: File names in ``~/.kube``.
    files: list[str] = field(default_factory=list)

    @property
    def active(self) -> bool:
        return self.enabled and bool(self.files)

    def to_dict(self) -> dict[str, Any]:
        return {"enabled": self.enabled, "files": list(self.files)}

    @classmethod
    def from_dict(cls, data: Any) -> "KubernetesConfig":
        # A name that leaves ~/.kube could copy any file the user can read into the box.
        return cls(enabled=_bool(data, "enabled", False),
                   files=[name for name in _names(data, "files", exact=True) if "/" not in name and name not in (".", "..")])


def _profile_names(data, key):
    # A name is also a file name under credentials/; one that leaves it could copy any file.
    return [name for name in _names(data, key, exact=True) if "/" not in name and name not in (".", "..")]


@dataclass
class CloudConfig:
    """Cloud CLI profiles forwarded from the host, one list per provider.

    Off and empty by default: unlike a kubeconfig, which reaches one
    cluster, a profile carries everything its account may do in the cloud,
    and a federated one a refresh token valid for a month. ``enabled`` is
    kept apart from the choices so ``--[no-]cloud-profiles`` can switch all
    providers for one session without losing them; a new provider adds a
    list here, not a flag.
    """

    enabled: bool = False
    #: Profile names in the host's yc ``config.yaml``.
    yc: list[str] = field(default_factory=list)
    #: Names in the standard AWS config and shared credentials files; never selected on upgrade.
    aws: list[str] = field(default_factory=list)

    @property
    def active(self) -> bool:
        return self.enabled and bool(self.yc or self.aws)

    def to_dict(self) -> dict[str, Any]:
        return {"enabled": self.enabled, "yc": {"profiles": list(self.yc)}, "aws": {"profiles": list(self.aws)}}

    @classmethod
    def from_dict(cls, data: Any) -> "CloudConfig":
        return cls(enabled=_bool(data, "enabled", False), yc=_profile_names(_mapping(data).get("yc"), "profiles"),
                   aws=_names(_mapping(data).get("aws"), "profiles", exact=True))


@dataclass
class HostEnvConfig:
    """Agent provider variables forwarded from the launching shell, split by sensitivity.

    ``api_keys`` covers the ones that *are* the credential
    (``ANTHROPIC_API_KEY``, ``ANTHROPIC_AUTH_TOKEN``). Having one exported in
    the shell that launched agent-box is not by itself a decision to hand it
    to an agent, so this is off by default: Claude and Codex normally
    authenticate through the mounted ``~/.claude``/``~/.codex`` directories
    and need no key in the environment at all.

    ``transport`` covers endpoint and plumbing settings that select *where*
    and *how* requests go -- base URL, Bedrock/Vertex selectors, proxies, CA
    bundles. Without them a container behind a corporate proxy or on a
    third-party endpoint simply cannot reach the network, so these default on.
    Note that a proxy URL can itself embed credentials
    (``http://user:pass@host``); if that is your situation, turn this off.
    """

    api_keys: bool = False
    transport: bool = True

    def to_dict(self) -> dict[str, Any]:
        return {"api_keys": self.api_keys, "transport": self.transport}

    @classmethod
    def from_dict(cls, data: Any) -> "HostEnvConfig":
        return cls(api_keys=_bool(data, "api_keys", False), transport=_bool(data, "transport", True))


#: Namespace for the shell-prefix spelling: ``AGENT_BOX_ENV_FOO=bar agent-box
#: codex`` puts ``FOO=bar`` in the container.
#:
#: A prefix is unavoidable. A variable set by a shell prefix
#: (``FOO=bar agent-box codex``) is indistinguishable, inside the process,
#: from one exported in a login profile -- both are simply entries in the
#: environment -- so forwarding bare ``FOO`` would mean forwarding the entire
#: host environment, which is exactly what a workspace box exists not to do.
#: Naming agent-box's own namespace is what makes the intent legible.
ENV_PREFIX = "AGENT_BOX_ENV_"


def environment_overrides(environ: Any = None) -> dict[str, str]:
    """``AGENT_BOX_ENV_FOO=bar`` in the launching shell, as ``{"FOO": "bar"}``."""
    environ = os.environ if environ is None else environ
    overrides = {}
    for key, value in environ.items():
        if not key.startswith(ENV_PREFIX):
            continue
        name = key[len(ENV_PREFIX):]
        if _is_env_name(name):
            overrides[name] = str(value)
    return overrides


def parse_env_spec(spec: str) -> tuple[str, str | None]:
    """One ``--env`` argument: ``NAME=VALUE`` to set, ``NAME`` to forward.

    Forwarding by bare name is the form for anything secret: the value is
    inherited from the launching shell by name and never enters the Podman
    argv, which ``/proc`` exposes to other processes on the host.
    """
    name, sep, value = spec.partition("=")
    name = name.strip()
    if not _is_env_name(name):
        raise ValueError(
            f"'{spec}' is not a variable name; expected NAME=VALUE or NAME")
    return (name, value if sep else None)


@dataclass
class EnvConfig:
    """Arbitrary environment variables the user wants inside the box.

    The fixed ``providers`` lists above cover the variables agent-box knows
    the *agents* need. This one exists because a project may need anything at
    all -- a registry endpoint, a database URL, a license key -- and having
    to patch agent-box to pass one through would be absurd.

    Two mechanisms, split by where the value lives, because the difference is
    a security one. ``forward`` names variables inherited from the shell that
    launched the session and is applied as ``--env=NAME``, so the value never
    enters the Podman argv, which is world-readable through ``/proc``; that
    is the form to use for anything secret. ``set`` carries literal
    ``NAME=VALUE`` pairs written into this config file and into the argv,
    which is right for a timezone or a feature flag and wrong for a token.

    Applied per launch rather than baked into the box, so changing a value in
    the shell takes effect on the next ``agent-box claude`` without
    recreating the workspace container.
    """

    forward: list[str] = field(default_factory=list)
    set: dict[str, str] = field(default_factory=dict)

    def overlay(
        self, specs: list[tuple[str, str | None]] | None = None,
        environ: Any = None,
    ) -> "EnvConfig":
        """This launch's effective environment policy.

        Merges the stored lists with the two per-invocation channels, in
        increasing order of specificity: the config file, then
        ``AGENT_BOX_ENV_*`` variables in the launching shell, then ``--env``
        flags. Each later source wins for a name it mentions, because each is
        a more deliberate statement about *this* run than the one before it.

        Returns a new value rather than mutating, so the stored configuration
        is never quietly rewritten by a one-off launch.
        """
        forward = list(self.forward)
        assignments = dict(self.set)

        def assign(name: str, value: str) -> None:
            assignments[name] = value
            if name in forward:
                forward.remove(name)

        for name, value in sorted(environment_overrides(environ).items()):
            assign(name, value)
        for name, value in specs or []:
            if value is None:
                assignments.pop(name, None)
                if name not in forward:
                    forward.append(name)
            else:
                assign(name, value)
        return EnvConfig(forward=forward, set=assignments)

    def to_dict(self) -> dict[str, Any]:
        return {"forward": list(self.forward), "set": dict(self.set)}

    @classmethod
    def from_dict(cls, data: Any) -> "EnvConfig":
        raw_forward = data.get("forward") if isinstance(data, dict) else None
        forward = [
            name.strip() for name in raw_forward
            if isinstance(name, str) and _is_env_name(name.strip())
        ] if isinstance(raw_forward, list) else []
        raw_set = data.get("set") if isinstance(data, dict) else None
        assignments = {
            name.strip(): str(value) for name, value in raw_set.items()
            if isinstance(name, str) and _is_env_name(name.strip())
            and isinstance(value, (str, int, float, bool))
        } if isinstance(raw_set, dict) else {}
        return cls(forward=forward, set=assignments)


#: The optional tool groups the image can carry, and whether each is built by
#: default. The base image -- agents, Python, Node, git, shell tooling -- is
#: not a group: it is what every workspace needs and is never optional.
#:
#: On by default where the cost is small and the reach is wide; off where the
#: group is large and most projects never touch it. Anything not listed here
#: belongs in the project, installed through mise, rather than in an image
#: everyone shares.
TOOL_GROUPS: dict[str, bool] = {
    # shellcheck, sqlite3, jscpd -- what an agent reaches for when reading code
    "analysis": True,
    # kubectl, Helm, yq
    "kubernetes": True,
    # QEMU x86-64/aarch64, OVMF; also gates the /dev/kvm passthrough
    "virtualization": False,
    # Nested rootless Podman; gates ID capabilities, TUN and namespace setup
    "podman": False,
    # skopeo alone: registry work needs no namespace permissions, unlike Podman
    "skopeo": False,
    # Yandex Cloud CLI; what forwarded yc profiles and exec kubeconfigs run
    "yc": False,
    "aws": False,
    "freehand": False,
}


#: Shipped skills and the tool groups that call for each; the project's k3s cluster needs the first as well.
TOOL_SKILLS = {"ab-kubernetes": ("kubernetes",), "ab-containers": ("podman", "skopeo"),
               "ab-aws": ("aws",), "ab-yandex-cloud": ("yc",)}


#: What each group is, in the words `agent-box config` asks the question in.
TOOL_GROUP_HELP: dict[str, str] = {
    "analysis": "Code analysis (shellcheck, sqlite3, jscpd)",
    "kubernetes": "Kubernetes (kubectl, Helm, yq)",
    "virtualization": "Virtualization (QEMU x86-64/arm64, KVM passthrough; large)",
    "podman": "Nested Podman (rootless builds/containers; extra namespace permissions)",
    "skopeo": "skopeo (inspect, copy and list tags in container registries without Podman)",
    "yc": "Yandex Cloud CLI (yc)",
    "aws": "AWS CLI v2 (aws)",
    "freehand": "Freehand CLI (freehand-ai)",
}


K3S_LIFETIMES = ("persistent", "box")
#: A ``rancher/k3s`` release tag; the image spells k3s's ``+`` as ``-``.
K3S_TAG_PATTERN = re.compile(r"v\d+\.\d+\.\d+(-rc\d+)?-k3s\d+")
K3S_READY_TIMEOUT = (30, 1800)


def _k3s_url_problem(url: Any) -> str:
    from urllib.parse import urlsplit
    if not isinstance(url, str):
        return "must be a string"
    try:
        parts = urlsplit(url)
        parts.port  # noqa: B018 -- raises on a port that is not a number in range
    except ValueError:
        return "is not a URL"
    if parts.scheme not in ("http", "https") or not parts.hostname:
        return "must be an http(s) URL"
    if parts.username is not None or parts.password is not None:
        return "must not carry credentials"
    return ""


@dataclass
class K3sConfig:
    """A shared workspace k3s sidecar for native host and container sessions.

    Not an image group: the cluster runs in its own ``rancher/k3s`` container
    in the host's rootless Podman, so the box itself gains no privilege. The
    alternatives -- k3s inside the box, or nested Podman with delegated
    cgroups -- both widen what the box where the agent lives may do.

    Off by default: the agent gets cluster-admin in a cluster whose privileged
    pods are root in the sidecar's user namespace. That reaches only the
    sidecar's own filesystem and volume, never the host's files, but it is a
    wider kernel surface than an unprivileged box.

    ``lifetime`` ``persistent`` keeps the cluster until ``agent-box stop`` so
    deployments survive between sessions; ``box`` stops it after the box and
    last native host session end. Both modes use this same enabled setting.
    ``persistent_data`` false deletes disposable volumes on stop and refuses
    to reuse retained data. An empty ``version`` is the release agent-box pins by digest.

    Everything else shapes only the sidecar, which is why a project may set
    it too: ``ports`` publish on host loopback and never on the LAN, the
    ``manifests`` directory stays inside the project and is mounted read-only,
    and registry mirrors carry no credentials. There is no CNI choice: Cilium
    needs BPF privileges no rootless container can hold.
    """

    enabled: bool = False
    lifetime: str = "persistent"
    persistent_data: bool = True
    traefik: bool = False
    metrics_server: bool = False
    servicelb: bool = True
    local_storage: bool = True
    network_policy: bool = True
    version: str = ""
    cpus: str = ""
    memory: str = ""
    ports: list = field(default_factory=list)
    manifests: str = ""
    registry_mirrors: dict = field(default_factory=dict)
    extra_args: list = field(default_factory=list)
    ready_timeout: int = 180

    def to_dict(self) -> dict[str, Any]:
        import copy
        return {"enabled": self.enabled, "lifetime": self.lifetime,
                "persistent_data": self.persistent_data, "traefik": self.traefik,
                "metrics_server": self.metrics_server, "servicelb": self.servicelb,
                "local_storage": self.local_storage, "network_policy": self.network_policy,
                "version": self.version, "cpus": self.cpus, "memory": self.memory,
                "ports": list(self.ports), "manifests": self.manifests,
                "registry_mirrors": copy.deepcopy(self.registry_mirrors),
                "extra_args": list(self.extra_args), "ready_timeout": self.ready_timeout}

    @classmethod
    def from_dict(cls, data: Any) -> "K3sConfig":
        default = cls()
        return cls(
            enabled=_bool(data, "enabled", default.enabled),
            lifetime=_str(data, "lifetime") if "lifetime" in _mapping(data) else default.lifetime,
            persistent_data=_bool(data, "persistent_data", default.persistent_data),
            traefik=_bool(data, "traefik", default.traefik),
            metrics_server=_bool(data, "metrics_server", default.metrics_server),
            servicelb=_bool(data, "servicelb", default.servicelb),
            local_storage=_bool(data, "local_storage", default.local_storage),
            network_policy=_bool(data, "network_policy", default.network_policy),
            version=_str(data, "version"),
            cpus=_str(data, "cpus"),
            memory=_str(data, "memory"),
            manifests=_str(data, "manifests"),
            # Kept as found, so validate() can name a malformed entry instead
            # of the loader silently dropping what the user wrote.
            ports=_copied(data, "ports", list),
            registry_mirrors=_copied(data, "registry_mirrors", dict),
            extra_args=_copied(data, "extra_args", list),
            ready_timeout=_number(data, "ready_timeout", default.ready_timeout),
        )

    def validate(self) -> list[str]:
        errors = []
        if self.lifetime not in K3S_LIFETIMES:
            errors.append(f"box.k3s.lifetime must be one of {', '.join(K3S_LIFETIMES)}")
        if self.version and not K3S_TAG_PATTERN.fullmatch(self.version):
            errors.append("box.k3s.version must be empty or a rancher/k3s tag such as v1.33.5-k3s1")
        if self.cpus and not (re.fullmatch(r"\d+(\.\d+)?", self.cpus) and float(self.cpus) > 0):
            errors.append("box.k3s.cpus must be empty or a positive number such as 2 or 1.5")
        if self.memory and not (re.fullmatch(r"\d+[bkmg]?", self.memory, re.I) and int(re.sub(r"\D", "", self.memory))):
            errors.append("box.k3s.memory must be empty or a size such as 4g or 512m")
        try:
            networking.ports(self.ports)
        except ValueError as exc:
            errors.append(f"box.k3s.ports: {exc}")
        manifests = PurePosixPath(self.manifests)
        if self.manifests and (manifests.is_absolute() or ".." in manifests.parts or "\\" in self.manifests):
            errors.append("box.k3s.manifests must be a path inside the project, without '..'")
        mirrors = self.registry_mirrors
        if not isinstance(mirrors, dict) or any(
                not isinstance(registry, str) or not re.fullmatch(r"[A-Za-z0-9.:*-]+", registry)
                or not isinstance(endpoints, list) or not endpoints
                or any(_k3s_url_problem(url) for url in endpoints)
                for registry, endpoints in mirrors.items()):
            errors.append("box.k3s.registry_mirrors must map registry names to nonempty lists of "
                          "http(s) mirror URLs without credentials")
        if not isinstance(self.extra_args, list) or any(
                not isinstance(arg, str) or not arg.startswith("--") or "\n" in arg for arg in self.extra_args):
            errors.append("box.k3s.extra_args must be a list of k3s server flags, each starting with --")
        low, high = K3S_READY_TIMEOUT
        if not isinstance(self.ready_timeout, int) or not low <= self.ready_timeout <= high:
            errors.append(f"box.k3s.ready_timeout must be between {low} and {high} seconds")
        return errors


@dataclass
class PodmanConfig:
    """How long nested Podman's storage outlives the box; the tool group itself is ``tools.podman``.

    Images, build cache, containers and volumes of nested Podman live in the
    outer volume ``agent-box-podman-<workspace id>``. ``persistent_data``
    false deletes it once the workspace's box is gone, so a scratch project
    leaves nothing behind; true keeps pulls and build cache between boxes
    until ``agent-box stop --podman-data``.

    Off by default because kept data piles up unseen: one host had gathered
    7.5 GB in 19 such volumes, several for directories that no longer existed.
    """

    persistent_data: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {"persistent_data": self.persistent_data}

    @classmethod
    def from_dict(cls, data: Any) -> "PodmanConfig":
        return cls(persistent_data=_bool(data, "persistent_data", cls().persistent_data))


@dataclass
class ToolsConfig:
    """Optional workspace image tools; browser runtimes are managed separately."""

    groups: dict[str, bool] = field(default_factory=lambda: dict(TOOL_GROUPS))
    def enabled_groups(self) -> list[str]:
        """The groups to build, in a stable order for the image label."""
        return sorted(name for name, on in self.groups.items() if on)

    def to_dict(self) -> dict[str, Any]:
        return {name: bool(self.groups.get(name, default)) for name, default in TOOL_GROUPS.items()}

    @classmethod
    def from_dict(cls, data: Any) -> "ToolsConfig":
        return cls(groups={name: _bool(data, name, default) for name, default in TOOL_GROUPS.items()})


TRACKER_PROVIDERS = ("vikunja", "jira", "github")
#: Providers with an adapter; the rest are reserved names that tracker commands refuse.
IMPLEMENTED_TRACKERS = ("vikunja", "jira", "github")
AGENT_PROVIDERS = ("codex", "claude", "mcode", "agy", "freehand")
AGENT_EFFORTS = {
    "codex": ("default", "low", "medium", "high", "xhigh", "max", "ultra"),
    "mcode": mcode.EFFORTS,
    "claude": API_EFFORTS['claude'],
    "agy": agy.EFFORTS,
    "freehand": API_EFFORTS["freehand"],
}
WORKFLOW_SKILLS = ("ab-adopt", "ab-normalize", "ab-interview", "ab-plan", "ab-work", "ab-sync", "ab-review", "ab-pr", "ab-land")
REVIEW_PRESETS = {"thorough": (2, 80), "balanced": (5, 200), "light": (10, 500)}
# Off, or the highest finding severity a NEEDS_WORK round may carry for its delta to count.
REVIEW_INCREMENTAL = ("off", "LOW", "MEDIUM", "HIGH", "CRITICAL")
REVIEW_DISMISS = ("off", "LOW", "MEDIUM")


def _mapping(value):
    return value if isinstance(value, dict) else {}


def _copied(data, key, kind):
    """A list or object setting as found; absent means the empty default."""
    import copy
    value = _mapping(data).get(key, kind())
    return copy.deepcopy(value)


def _number(data, key, default):
    value = _mapping(data).get(key, default)
    return value if isinstance(value, (int, float)) and not isinstance(value, bool) else default


@dataclass
class TrackerConnection:
    url: str = ""
    token: str = ""
    #: Jira Cloud uses email/API-token Basic auth; empty selects Server/DC PAT.
    username: str = ""

    @property
    def usable(self):
        return bool(self.url and self.token)

    def to_dict(self):
        return {"url": self.url, "token": self.token, **({"username": self.username} if self.username else {})}

    @classmethod
    def from_dict(cls, data):
        return cls(url=_str(data, "url"), token=_str(data, "token"), username=_str(data, "username"))


@dataclass
class TrackerConfig:
    """Disabled until the user explicitly exposes configured tracker accounts."""
    enabled: bool = False
    provider: str = ""
    connections: dict[str, TrackerConnection] = field(default_factory=dict)

    def connection(self, provider=None):
        """GitHub's API address is known, so only Enterprise Server needs one saved."""
        provider = provider or self.provider
        connection = self.connections.get(provider, TrackerConnection())
        if provider == "github" and not connection.url:
            from .tracker.github_api import DEFAULT_API
            connection = TrackerConnection(DEFAULT_API, connection.token)
        return connection

    def to_dict(self):
        return {"enabled": self.enabled, "provider": self.provider,
                "connections": {k: v.to_dict() for k, v in self.connections.items()}}

    @classmethod
    def from_dict(cls, data):
        data = _mapping(data)
        return cls(_bool(data, "enabled", False), _str(data, "provider"),
                   {k: TrackerConnection.from_dict(v) for k, v in
                    _mapping(data.get("connections")).items() if k in TRACKER_PROVIDERS})


MODEL_ENTRY = {"provider": str, "model": str, "effort": str, "speed": str, "api_provider": str}
#: Task tiers select worker, sync and reviewer lists; scouts have none.
TIERS = range(1, 4)
TIERED_ROLES = ("worker", "reviewer", "sync")


def candidate_list(path):
    """A role's ordered candidate list: ``workflow.ROLE.models`` or ``workflow.ROLE.tiers.N``."""
    return (len(path) >= 3 and path[0] == "workflow" and path[1] in ("scout", "worker", "review", "sync")
            and (len(path) == 3 and path[2] == "models" or len(path) == 4 and path[2] == "tiers" and path[1] != "scout"))


def check_workflow_list(path, value):
    """Review paths and candidate entries must survive parsing without dropping fields."""
    dotted = ".".join(path)
    if candidate_list(path):
        for index, item in enumerate(value):
            if not isinstance(item, dict) or any(key not in MODEL_ENTRY or type(field) is not MODEL_ENTRY[key]
                                                  for key, field in item.items()):
                raise AgentBoxError(f"{dotted}.{index} must be an object with "
                                    f"{', '.join(MODEL_ENTRY)} fields of the right types")
    elif any(not isinstance(item, str) for item in value):
        raise AgentBoxError(f"{dotted} must contain strings")


def model_entry(data):
    """One candidate: the CLI that runs it, and the model it runs.

    The provider is stored rather than derived from the model name, because an
    external API model (DeepSeek through Claude's CLI) names no provider.
    """
    data = _mapping(data)
    if data.get("provider") == "agy" and data.get("mode") not in (None, "default"):
        from .errors import AgentBoxError
        raise AgentBoxError("Managed Antigravity requires the scoped agent and does not support --mode")
    # Kept as written, not coerced: a wrong type must reach validate() at its path.
    return {"provider": data.get("provider", ""), "model": data.get("model", ""),
            "effort": data.get("effort", "default" if data.get("provider") in ("mcode", "agy", "freehand") else "medium"),
            "speed": data.get("speed", "inherit"),
            "api_provider": data.get("api_provider", "")}


def external_vendor(name):
    # Connection names cannot contain @. Reserve bare CLI and author sentinel names.
    return "@" + name if name in (*AGENT_PROVIDERS, "unknown") else name


def vendor_names(external_apis):
    return (*AGENT_PROVIDERS, *map(external_vendor, external_apis))


def vendor(spec):
    """Whose model a candidate runs: its external API by name, else its CLI's own subscription.

    An aggregator is one vendor whatever its model prefixes say: a name
    convention would have to be guessed per provider, and the configured API
    name is what the user chose.
    """
    return external_vendor(spec["api_provider"]) if spec.get("api_provider") else spec.get("provider")


def candidate_label(spec):
    """Display the speed even when the candidate inherits it."""
    api = f"@{spec['api_provider']}" if spec.get("api_provider") else ""
    return f"{spec['provider']}{api}:{spec['model']}:{spec['effort']}" + f" speed={spec.get('speed', 'inherit')}"


def model_list(data=None):
    """Candidates in preference order; balancing may choose another vendor's opener.

    A malformed entry becomes an empty candidate that validation rejects at its
    index; dropping it would silently shorten the list, or empty it and let
    untiered work inherit the session instead.
    """
    if data is None:
        return []
    return [model_entry(item) for item in data] if isinstance(data, list) else data


def model_tiers(data=None):
    """Known tiers as lists; a wrong container or unknown tier stays for validate() to name."""
    if data is None:
        data = {}
    if not isinstance(data, dict):
        return data
    known = {str(number) for number in TIERS}
    return {**{tier: model_list(data.get(tier)) for tier in sorted(known)},
            **{tier: value for tier, value in data.items() if tier not in known}}


def reviewer_list_contains(candidate, models, tiers):
    lists = (models, *(tiers.values() if isinstance(tiers, dict) else ()))
    return any(isinstance(items, list) and candidate in items for items in lists)


@dataclass
class WorkerConfig:
    #: Off makes the coordinator do this work in its own session while the
    #: candidates stay saved; an empty list was the only switch and discarded them.
    #: Launch pins and one-launch --model still delegate: they name a model outright.
    delegate: bool = True
    models: list[dict] = field(default_factory=list)
    tiers: dict[str, list] = field(default_factory=model_tiers)

    @classmethod
    def from_dict(cls, data):
        data = _mapping(data)
        return cls(_bool(data, "delegate", True), model_list(data.get("models")), model_tiers(data.get("tiers")))


@dataclass
class ScoutConfig:
    MAX_LIMIT = 16
    limit: int = 3
    #: As WorkerConfig.delegate; the oversized-text summary still uses the models.
    delegate: bool = True
    models: list[dict] = field(default_factory=list)

    @classmethod
    def from_dict(cls, data):
        data = _mapping(data)
        return cls(_number(data, "limit", 3), _bool(data, "delegate", True), model_list(data.get("models")))


@dataclass
class ReviewConfig:
    policy: str = "auto"
    #: Off by default: the list order already states the preference, and on it
    #: every reviewer selection needs the coordinator to name the code's authors.
    other_vendor_first: bool = False
    models: list[dict] = field(default_factory=list)
    tiers: dict[str, list] = field(default_factory=model_tiers)
    final_review: bool = False
    final_reviewer: dict = field(default_factory=lambda: model_entry({}))
    max_files: int = 5
    max_lines: int = 200
    max_rounds: int = 3
    sensitive_paths: list[str] = field(default_factory=lambda: [
        "**/auth/**", "**/security/**", "**/migrations/**", "**/skills/**",
        "**/config*", ".github/**", "**/*schema*", "**/api/**", "**/AGENTS.md"])
    ignored_paths: list[str] = field(default_factory=list)
    incremental: str = "off"
    dismiss: str = "off"
    label: str = "ab:review"
    github_provider: str = "auto"
    github_model: str = ""
    github_effort: str = ""
    wait_seconds: int = 3600

    def final_selection_error(self):
        if self.final_review and not reviewer_list_contains(self.final_reviewer, self.models, self.tiers):
            return "workflow.review.final_reviewer: choose a candidate in the global reviewer lists or turn off Final review"
        return None

    def to_dict(self):
        from dataclasses import asdict
        return asdict(self)

    @classmethod
    def from_dict(cls, data):
        data = _mapping(data)
        result = cls()
        result.models = model_list(data.get("models"))
        result.tiers = model_tiers(data.get("tiers"))
        result.other_vendor_first = _bool(data, "other_vendor_first", False)
        result.final_review = _bool(data, "final_review", False)
        result.final_reviewer = model_entry(data.get("final_reviewer"))
        for key in ("policy", "incremental", "label", "github_provider", "github_model", "github_effort"):
            if key in data and isinstance(data[key], str):
                setattr(result, key, data[key].strip())
        if "dismiss" in data:
            value = data["dismiss"]
            result.dismiss = value.strip() if isinstance(value, str) else value
        for key in ("max_files", "max_lines", "max_rounds", "wait_seconds"):
            setattr(result, key, _number(data, key, getattr(result, key)))
        for key in ("sensitive_paths", "ignored_paths"):
            if isinstance(data.get(key), list):
                setattr(result, key, [s for s in data[key] if isinstance(s, str)])
        return result


@dataclass
class PlanSyncConfig:
    # Tracker-writing delegation is opt-in independently of code review.
    policy: str = "off"
    events: list[str] = field(default_factory=lambda: ["plan", "after"])
    scope: str = "project"
    references: bool = True
    paths: list[str] = field(default_factory=lambda: ["docs/**", "*.md"])
    models: list[dict] = field(default_factory=list)
    tiers: dict[str, list] = field(default_factory=model_tiers)

    @classmethod
    def from_dict(cls, data):
        data = _mapping(data)
        result = cls()
        for key in ("policy", "scope"):
            if key in data:
                setattr(result, key, data[key])
        for key in ("events", "paths"):
            if key in data:
                setattr(result, key, data[key])
        result.references = _bool(data, "references", True)
        result.models = model_list(data.get("models"))
        result.tiers = model_tiers(data.get("tiers"))
        return result


@dataclass(frozen=True)
class LanguagePolicy:
    """Resolved destinations; None preserves each tracker's task-language rule."""
    tracker: str | None
    engineering: str


@dataclass
class BalanceConfig:
    """Global subscription shares; off preserves each role's ordered preference."""
    mode: str = "off"
    #: Whole numbers: shares such as 3:1 need no fractions, and integer credits never drift.
    weights: dict[str, int] = field(default_factory=dict)

    @classmethod
    def from_dict(cls, data):
        data = _mapping(data)
        return cls(data.get("mode", "off"), data.get("weights", {}))

    def validate(self, external_apis=None):
        errors = []
        if self.mode not in ("off", "weighted"):
            errors.append("workflow.balance.mode must be off or weighted")
        if not isinstance(self.weights, dict):
            return [*errors, "workflow.balance.weights must be an object keyed by vendor"]
        for name, weight in self.weights.items():
            if external_apis is not None and name not in vendor_names(external_apis):
                errors.append(f"workflow.balance.weights.{name}: unknown vendor; choose from {', '.join(vendor_names(external_apis))}")
            if type(weight) is not int or weight < 0:
                errors.append(f"workflow.balance.weights.{name} must be a nonnegative whole number")
        if not errors and self.mode == "weighted" and not any(weight > 0 for weight in self.weights.values()):
            errors.append("workflow.balance.weights needs a positive weight in weighted mode")
        return errors


@dataclass
class WorkflowConfig:
    """Optional workflow policy; only enabled integrations may publish or delegate.

    Within this opt-in workflow, auto_push defaults on. Validation, pause
    and subtask finish back up task work to origin using Git credentials.
    Local landing publishes the accepted base. With GitHub integration,
    subtask finish requires successful parent publication in GitHub mode.
    """
    MAX_PARALLEL_TASKS = 16
    enabled: bool = False
    worktrees: bool = False
    #: Advice for coordinators, never a refusal: an enforced cap would block an explicit user
    #: request or new work beside an abandoned task. Without worktrees tasks share one checkout.
    parallel_tasks: int = 3
    #: Host-only opt-in because the grant authorizes sharing project data with current and future providers.
    delegation_grant: bool = False
    merge_mode: str = "github"
    #: Global: a whole delivered text, independent of page size or provider tokens.
    text_max_bytes: int = 65536
    #: Global: each temporary text keeps the expiry chosen when it was created.
    text_retention_days: int = 7
    #: Off by default: each role runs its own list regardless of the task tier.
    #: The tiers stay configured and labelled.
    use_tiers: bool = False
    #: Global subscription headroom; pins and external API candidates bypass it.
    reserve_percent: int = 5
    balance: BalanceConfig = field(default_factory=BalanceConfig)
    scout: ScoutConfig = field(default_factory=ScoutConfig)
    auto_push: bool = True
    timeout_seconds: int = 3600
    review: ReviewConfig = field(default_factory=ReviewConfig)
    sync: PlanSyncConfig = field(default_factory=PlanSyncConfig)
    cleanup_local_branches: bool = False
    cleanup_remote_branches: bool = False
    #: Empty by default: only the project knows which of its ignored output is regenerable.
    cleanup_ignored_paths: list[str] = field(default_factory=list)
    worker: WorkerConfig = field(default_factory=WorkerConfig)
    #: Engineering language and tracker fallback, preserving existing configurations.
    #: Empty keeps English engineering and each task's own tracker language.
    language: str = ""
    #: Empty inherits language; an override affects only tracker text, including plan sync.
    tracker_language: str = ""
    #: Launch-only candidate lists pinned by --worker/--reviewer/--scout/--sync, keyed by role.
    #: Never serialized: a session re-derives them from its snapshot's launch
    #: flags, so no configuration file can hold one.
    pins: dict[str, list] = field(default_factory=dict)

    def to_dict(self):
        from dataclasses import asdict
        data = asdict(self)
        data.pop("pins")
        return data

    def role(self, role):
        return {"scout": self.scout, "worker": self.worker, "reviewer": self.review, "sync": self.sync}[role]

    def languages(self) -> LanguagePolicy:
        return LanguagePolicy(tracker=self.tracker_language or self.language or None,
                              engineering=self.language or "English")

    def effective_tier(self, tier):
        """The task tier that selects models, or None while tiers are switched off."""
        return tier if self.use_tiers else None

    def models_for(self, role, tier, authors=()):
        """``(path, candidates)``: a session pin, else a nonempty tier list, else the role's own list.

        ``tier`` is already effective; scouts have no tier lists. ``authors``
        are the vendors that wrote the reviewed code: with ``other_vendor_first``
        a reviewer list puts every other vendor ahead of them, keeping the list
        order within both groups, so the authors' own models stay the last
        fallbacks rather than being dropped. A pin names its model outright and
        is never reordered.

        The candidate's provider decides only how it runs, never whether the
        coordinator may use it: a Claude session runs a Codex scout as a
        managed CLI. Per-provider slots filtered by the session provider were
        the rejected shape, since a configured model then vanished whenever
        the other CLI coordinated.
        """
        if role in self.pins:
            return f"--{role}", self.pins[role]
        section = "review" if role == "reviewer" else role
        settings = self.role(role)
        # Wrong containers are validate()'s errors; unvalidated readers such as profile sync must not crash.
        if role in TIERED_ROLES and tier is not None and isinstance(settings.tiers, dict) and settings.tiers.get(str(tier)):
            path, models = f"workflow.{section}.tiers.{tier}", settings.tiers[str(tier)]
        else:
            path, models = f"workflow.{section}.models", settings.models
        if role == "reviewer" and authors and self.review.other_vendor_first and isinstance(models, list):
            models = sorted(models, key=lambda spec: vendor(spec) in authors)
        return path, models

    def validate(self, external_apis=None):
        import math
        errors = self.balance.validate(external_apis)
        if self.merge_mode not in ("github", "local"):
            errors.append("workflow.merge_mode must be github or local")
        for name in ("text_max_bytes", "text_retention_days"):
            value = getattr(self, name)
            if type(value) is not int or value < 1:
                errors.append(f"workflow.{name} must be a positive integer")
        value = self.reserve_percent
        if type(value) is not int or not 0 <= value <= 99:
            errors.append("workflow.reserve_percent must be a whole number from 0 through 99")
        value = self.parallel_tasks
        if type(value) is not int or not 1 <= value <= self.MAX_PARALLEL_TASKS:
            errors.append(f"workflow.parallel_tasks must be a whole number from 1 through {self.MAX_PARALLEL_TASKS}")
        for name in ("language", "tracker_language"):
            errors += language_problems(getattr(self, name), f"workflow.{name}")
        value = self.timeout_seconds
        if not isinstance(value, int) or not math.isfinite(value) or not 30 <= value <= 86400:
            errors.append("workflow.timeout_seconds must be between 30 and 86400")
        if not isinstance(self.scout.limit, int) or not 1 <= self.scout.limit <= ScoutConfig.MAX_LIMIT:
            errors.append(f"workflow.scout.limit must be between 1 and {ScoutConfig.MAX_LIMIT}")
        if self.sync.policy not in ("off", "auto", "always"):
            errors.append("workflow.sync.policy must be off, auto, or always")
        if self.sync.scope not in ("parent", "project"):
            errors.append("workflow.sync.scope must be parent or project")
        if (not isinstance(self.sync.events, list) or not self.sync.events
                or any(event not in ("before", "after", "plan") for event in self.sync.events)):
            errors.append("workflow.sync.events must list before, after, or plan")
        if not isinstance(self.sync.paths, list) or any(not isinstance(path, str) or not path for path in self.sync.paths):
            errors.append("workflow.sync.paths must be a list of nonempty glob patterns")
        if (not isinstance(self.cleanup_ignored_paths, list)
                or any(not isinstance(path, str) or not path for path in self.cleanup_ignored_paths)):
            errors.append("workflow.cleanup_ignored_paths must be a list of nonempty glob patterns")
        if self.review.policy not in ("off", "auto", "always"):
            errors.append("workflow.review.policy must be off, auto, or always")
        if self.review.final_review and not self.review.final_reviewer.get("model"):
            errors.append("workflow.review.final_reviewer: select a candidate under Review / Models")
        if self.review.incremental not in REVIEW_INCREMENTAL:
            errors.append("workflow.review.incremental must be off, LOW, MEDIUM, HIGH, or CRITICAL")
        if self.review.dismiss not in REVIEW_DISMISS:
            errors.append("workflow.review.dismiss must be off, LOW, or MEDIUM")
        if self.review.github_provider not in ("auto", "local", "codex", "claude"):
            errors.append("workflow.review.github_provider must be auto, local, codex, or claude")
        for name in ("max_files", "max_lines", "max_rounds", "wait_seconds"):
            value = getattr(self.review, name)
            if not isinstance(value, int) or value < 1:
                errors.append(f"workflow.review.{name} must be a positive integer")
        from .speed import configuration_error
        for role in ("scout", *TIERED_ROLES):
            section = "review" if role == "reviewer" else role
            settings = self.role(role)
            if not isinstance(settings.models, list):
                errors.append(f"workflow.{section}.models must be a list of candidates")
            if role not in TIERED_ROLES:
                continue
            if not isinstance(settings.tiers, dict):
                errors.append(f"workflow.{section}.tiers must be an object keyed by tier")
                continue
            for tier, models in settings.tiers.items():
                if tier not in {str(number) for number in TIERS}:
                    errors.append(f"workflow.{section}.tiers.{tier} is not a task tier; use 1, 2, 3")
                elif not isinstance(models, list):
                    errors.append(f"workflow.{section}.tiers.{tier} must be a list of candidates")
        for path, spec in self.candidates():
            provider, api = spec.get("provider"), spec.get("api_provider", "")
            if provider not in AGENT_PROVIDERS:
                errors.append(f"{path}: provider must be one of {', '.join(AGENT_PROVIDERS)}")
                continue
            if not isinstance(spec.get("model"), str) or not spec["model"].strip():
                errors.append(f"{path}: model must be a nonempty string")
            elif provider == "freehand" and not valid_model(spec["model"], provider):
                errors.append(f"{path}: invalid Freehand model ID")
            elif provider == "agy":
                if reason := agy.managed_model_error(spec["model"], external=bool(api)):
                    errors.append(f"{path}: {reason}")
                # A known Gemini-URL connection takes only plain IDs; unresolved pins keep the Gateway grammar.
                elif (isinstance(api, str) and (known := (external_apis or {}).get(api))
                      and known.agy.url and not agy.valid_external_model(spec["model"])):
                    errors.append(f"{path}: Antigravity Gemini connections require a plain model ID")
            if api != "" and not valid_name(api):
                errors.append(f"{path}: invalid API provider name")
            efforts = API_EFFORTS if api else AGENT_EFFORTS
            levels = efforts[provider]
            if spec.get("effort") not in levels:
                detail = f" for agy; use {', '.join(levels)}" if provider == "agy" else ""
                errors.append(f"{path}: invalid effort{detail}")
            if provider == "mcode" and isinstance(spec.get("model"), str):
                if api:
                    if not valid_model(spec["model"], provider):
                        errors.append(f"{path}: invalid MiniMax model or variant")
                elif reason := mcode.model_error(spec["model"], spec.get("effort")):
                    errors.append(f"{path}: {reason}")
            error = configuration_error(spec)
            if error:
                errors.append(f"{path}: {error}")
        return errors

    def candidates(self):
        """Every configured candidate with its dotted path, including session pins."""
        groups = []
        for role in ("scout", *TIERED_ROLES):
            section = "review" if role == "reviewer" else role
            settings = self.role(role)
            groups.append((f"workflow.{section}.models", settings.models))
            if role in TIERED_ROLES and isinstance(settings.tiers, dict):
                groups.extend((f"workflow.{section}.tiers.{tier}", models) for tier, models in settings.tiers.items())
        groups.extend((f"--{role}", models) for role, models in self.pins.items())
        # Wrong containers are reported by validate() by themselves, not entry by entry.
        candidates = [(f"{path}.{index}", spec) for path, models in groups if isinstance(models, list)
                      for index, spec in enumerate(models)]
        if self.review.final_review and self.review.final_reviewer.get("model"):
            candidates.append(("workflow.review.final_reviewer", self.review.final_reviewer))
        return candidates

    @classmethod
    def from_dict(cls, data):
        data = _mapping(data)
        result = cls()
        result.enabled = _bool(data, "enabled", False)
        result.merge_mode = _str(data, "merge_mode") or result.merge_mode
        for name in ("text_max_bytes", "text_retention_days", "reserve_percent", "parallel_tasks"):
            setattr(result, name, data.get(name, getattr(result, name)))
        for key in ("worktrees", "delegation_grant", "use_tiers", "auto_push",
                    "cleanup_local_branches", "cleanup_remote_branches"):
            setattr(result, key, _bool(data, key, getattr(result, key)))
        # Kept raw for validate(): this list authorizes deletion, so a malformed one must stop.
        result.cleanup_ignored_paths = data.get("cleanup_ignored_paths", result.cleanup_ignored_paths)
        result.timeout_seconds = _number(data, "timeout_seconds", result.timeout_seconds)
        result.scout = ScoutConfig.from_dict(data.get("scout"))
        result.balance = BalanceConfig.from_dict(data.get("balance"))
        result.review = ReviewConfig.from_dict(data.get("review"))
        result.sync = PlanSyncConfig.from_dict(data.get("sync"))
        result.worker = WorkerConfig.from_dict(data.get("worker"))
        # Only spaces are trimmed: a line break must reach validate(), not vanish into an empty value.
        for name in ("language", "tracker_language"):
            language = data.get(name)
            setattr(result, name, language.strip(" ") if isinstance(language, str) else "")
        return result


AGENT_PROXY_VARIABLES = ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy", "NO_PROXY", "no_proxy")
AGENT_PROXY_ACTIVE = "AGENT_BOX_AGENT_PROXY"
AGENT_PROXY_FILE = "AGENT_BOX_AGENT_PROXY_FILE"


@dataclass
class AgentProxyConfig:
    """Opt-in launch environment for Claude and Codex in either mode."""

    enabled: bool = False
    url: str = ""
    username: str = field(default="", repr=False)
    password: str = field(default="", repr=False)
    no_proxy: str = "localhost,127.0.0.1,::1"

    def to_dict(self) -> dict[str, Any]:
        return {"enabled": self.enabled, "url": self.url, "username": self.username,
                "password": self.password, "no_proxy": self.no_proxy}

    @classmethod
    def from_dict(cls, data: Any) -> "AgentProxyConfig":
        data = _mapping(data)
        return cls(enabled=_bool(data, "enabled", False), **{
            key: data[key] for key in ("url", "username", "password", "no_proxy")
            if isinstance(data.get(key), str)
        })

    def validate(self, *, editing=False) -> list[str]:
        if not self.enabled and (not editing or not self.url):
            return []
        try:
            url = urlsplit(self.url)
            port = url.port
        except ValueError:
            url, port = None, None
        if (url is None or url.scheme != "http" or not url.hostname or url.username is not None
                or url.path not in ("", "/") or url.query or url.fragment or port == 0
                or any(char.isspace() or ord(char) < 32 for char in self.url)):
            return ["Agent HTTP proxy needs an http://host[:port] URL. Enter credentials separately from agents.proxy.url."]
        if self.password and not self.username:
            return ["agents.proxy.password: Agent HTTP proxy password requires a username."]
        if ":" in self.username or any(char in "\r\n\0" for char in self.username + self.password + self.no_proxy):
            return ["agents.proxy: Agent HTTP proxy credentials or bypass list contain an invalid character."]
        return []

    def environment(self, inherited: Mapping[str, str] | None = None) -> dict[str, str]:
        from .errors import AgentBoxError
        bypass = self.no_proxy
        if self.enabled:
            if errors := self.validate():
                raise AgentBoxError(errors[0])
            url = urlsplit(self.url)
            if self.username:
                account = f"{quote(self.username, safe='')}:{quote(self.password, safe='')}"
                url = url._replace(netloc=f"{account}@{url.netloc}")
            proxy = urlunsplit(url)
        else:
            inherited = {} if inherited is None else inherited
            if inherited.get(AGENT_PROXY_ACTIVE) != "1":
                if not (filename := inherited.get(AGENT_PROXY_FILE)):
                    return {}
                try:
                    inherited = read_json(Path(filename))
                except (OSError, ValueError):
                    inherited = None
                if not isinstance(inherited, dict) or inherited.get(AGENT_PROXY_ACTIVE) != "1" or not all(
                        isinstance(inherited.get(key), str) for key in AGENT_PROXY_VARIABLES):
                    raise AgentBoxError("Cannot read workspace agent proxy credentials; launch a new session")
            # The setting has one endpoint and one bypass list, even if a
            # caller changed only the uppercase copy of an inherited value.
            proxy = inherited.get("https_proxy") or inherited.get("HTTPS_PROXY")
            if not proxy:
                raise AgentBoxError("Missing inherited agent HTTP proxy; launch a new session")
            bypass = inherited.get("no_proxy", inherited.get("NO_PROXY", bypass))
        return {"HTTP_PROXY": proxy, "HTTPS_PROXY": proxy, "http_proxy": proxy, "https_proxy": proxy,
                "NO_PROXY": bypass, "no_proxy": bypass, AGENT_PROXY_ACTIVE: "1"}


@dataclass
class AgyConfig:
    """Antigravity CLI settings.

    The host's Antigravity OAuth login is forwarded into every new box by
    default (read from the host token file or an unlocked Secret Service
    keyring entry with a 2-second timeout and written to private workspace
    state at mode 0600); see :class:`AgentsConfig`.
    """

    remote_control: bool = False
    bypass_permissions: bool = False
    workflow_permissions: bool = False
    statusline: bool = False
    host_bypass_permissions: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {"remote_control": self.remote_control, "bypass_permissions": self.bypass_permissions,
                "host_bypass_permissions": self.host_bypass_permissions,
                "workflow_permissions": self.workflow_permissions, "statusline": self.statusline}

    @classmethod
    def from_dict(cls, data: Any) -> "AgyConfig":
        return cls(remote_control=_bool(data, "remote_control", False),
                   bypass_permissions=_bool(data, "bypass_permissions", False),
                   host_bypass_permissions=_bool(data, "host_bypass_permissions", False),
                   workflow_permissions=_bool(data, "workflow_permissions", False),
                   statusline=_bool(data, "statusline", False))


@dataclass
class McodeConfig:
    """Only exec exposes a per-launch permission policy. The TUI owns its profile."""

    bypass_permissions: bool = False
    host_bypass_permissions: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {"bypass_permissions": self.bypass_permissions,
                "host_bypass_permissions": self.host_bypass_permissions}

    @classmethod
    def from_dict(cls, data: Any) -> "McodeConfig":
        return cls(bypass_permissions=_bool(data, "bypass_permissions", False),
                   host_bypass_permissions=_bool(data, "host_bypass_permissions", False))


@dataclass
class AgentsConfig:
    """Which agent starts, how each CLI runs, and which APIs it may reach.

    Host logins for Claude Code, Codex, MiniMax Code and Antigravity CLI are
    forwarded into every new workspace box by default (user decision,
    2026-12-25: convenience first, so any box and any configured workflow
    candidate works without launch flags or a second login). Claude and Codex
    mount their config directories directly. For MiniMax Code, only each
    profile's ``auth/`` directory is bind-mounted read-write at its host path
    (matching the CLI's path-hashed credential key and refresh lock), while
    databases, sessions and settings stay private per workspace so host and box
    sessions cannot cancel each other's turns. For Antigravity CLI, the host's
    OAuth token (from file or an unlocked Secret Service keyring item) is
    synced into private workspace state (mode 0600) without overwriting a login
    made inside the box; host settings and conversations stay separate.
    """

    #: The agent a bare ``agent-box`` starts; an explicit agent name wins.
    #: Global only: which TUI to open is the user's habit, not a repository's policy.
    default: str = "claude"
    #: A shared index exposes past transcripts across projects, including to workspace boxes.
    funes: bool = False
    claude: ClaudeConfig = field(default_factory=ClaudeConfig)
    codex: CodexConfig = field(default_factory=CodexConfig)
    host_env: HostEnvConfig = field(default_factory=HostEnvConfig)
    proxy: AgentProxyConfig = field(default_factory=AgentProxyConfig)
    external_apis: dict[str, ExternalProvider] = field(default_factory=dict)
    agy: AgyConfig = field(default_factory=AgyConfig)
    mcode: McodeConfig = field(default_factory=McodeConfig)

    def to_dict(self) -> dict[str, Any]:
        return {
            "default": self.default,
            "funes": self.funes,
            "claude": self.claude.to_dict(),
            "codex": self.codex.to_dict(),
            "agy": self.agy.to_dict(),
            "mcode": self.mcode.to_dict(),
            "host_env": self.host_env.to_dict(),
            "proxy": self.proxy.to_dict(),
            "external_apis": {name: spec.to_dict() for name, spec in self.external_apis.items()},
        }

    @classmethod
    def from_dict(cls, data: Any) -> "AgentsConfig":
        data = _mapping(data)
        agent = _str(data, "default")
        return cls(
            default=agent if agent in LAUNCH_AGENTS else "claude",
            funes=_bool(data, "funes", False),
            claude=ClaudeConfig.from_dict(data.get("claude")),
            codex=CodexConfig.from_dict(data.get("codex")),
            agy=AgyConfig.from_dict(data.get("agy")),
            mcode=McodeConfig.from_dict(data.get("mcode")),
            host_env=HostEnvConfig.from_dict(data.get("host_env")),
            proxy=AgentProxyConfig.from_dict(data.get("proxy")),
            external_apis=parse_connections(data.get("external_apis")),
        )


@dataclass
class LinksConfig:
    """Host access is opt-in; displaying links needs no host capability.

    The socket is part of the shared box, so toggling enabled recreates it.
    Browser opening is separately opt-in and never used on a remote host.
    """
    enabled: bool = False
    open_browser: bool = False
    ssh_destination: str = ""
    coder_workspace: str = ""

    def to_dict(self):
        return {"enabled": self.enabled, "open_browser": self.open_browser,
                "ssh_destination": self.ssh_destination, "coder_workspace": self.coder_workspace}

    @classmethod
    def from_dict(cls, data):
        return cls(_bool(data, "enabled", False), _bool(data, "open_browser", False),
                   _str(data, "ssh_destination"), _str(data, "coder_workspace"))

    def validate(self):
        errors = []
        for name in ("ssh_destination", "coder_workspace"):
            value = getattr(self, name)
            if value and (value.startswith("-") or any(ord(c) < 33 or ord(c) == 127 for c in value)):
                errors.append(f"box.links.{name} must be one destination without options or whitespace")
        return errors


@dataclass
class NetworkConfig:
    """Host access/publication is opt-in and belongs to the shared container."""
    mode: str = "default"
    ports: list = field(default_factory=list)
    host_ports: list = field(default_factory=list)

    def to_dict(self):
        return {"mode": self.mode, "ports": list(self.ports), "host_ports": list(self.host_ports)}

    @classmethod
    def from_dict(cls, data):
        data = _mapping(data)
        return cls((_str(data, "mode") if "mode" in data else "default"), _copied(data, "ports", list),
                   _copied(data, "host_ports", list))


@dataclass
class BrowserConfig:
    """Opt-in isolated browser containers; never grants personal-browser access."""

    enabled: bool = False
    off: bool = False  # Invocation-only --no-browser; never persisted.

    def active(self) -> bool:
        return self.enabled and not self.off

    def to_dict(self) -> dict[str, Any]:
        return {"enabled": self.enabled}

    @classmethod
    def from_dict(cls, data: Any) -> "BrowserConfig":
        return cls(enabled=_bool(data, "enabled", False))


@dataclass
class BoxConfig:
    """What the workspace box is built with and runs beside it."""

    tools: ToolsConfig = field(default_factory=ToolsConfig)
    browser: BrowserConfig = field(default_factory=lambda: BrowserConfig())
    k3s: K3sConfig = field(default_factory=K3sConfig)
    network: NetworkConfig = field(default_factory=NetworkConfig)
    podman: PodmanConfig = field(default_factory=PodmanConfig)
    #: Off keeps disposable tool caches in the box's writable layer. Installed
    #: tools have separate persistent mounts; this only retains XDG_CACHE_HOME.
    persistent_cache: bool = False
    #: The host's sound server inside workspace boxes.
    #:
    #: Off by default: turning it on lets everything in the box -- agents,
    #: their tools, the project's own code -- record from the host microphone
    #: and play through its speakers. The PulseAudio socket grants both
    #: directions and control of the server, so there is deliberately one
    #: switch rather than a microphone/speaker pair that the protocol could not
    #: actually separate.
    #:
    #: The socket, not ``/dev/snd``: raw ALSA devices would contend with the
    #: host's PipeWire or PulseAudio for exclusive access, while the socket
    #: works with either server. Structural, because a bind mount is part of
    #: the box.
    audio: bool = False
    links: LinksConfig = field(default_factory=LinksConfig)
    env: EnvConfig = field(default_factory=EnvConfig)

    def to_dict(self) -> dict[str, Any]:
        return {"tools": self.tools.to_dict(), "browser": self.browser.to_dict(), "k3s": self.k3s.to_dict(), "network": self.network.to_dict(), "podman": self.podman.to_dict(),
                "persistent_cache": self.persistent_cache,
                "audio": self.audio, "links": self.links.to_dict(), "env": self.env.to_dict()}

    @classmethod
    def from_dict(cls, data: Any) -> "BoxConfig":
        data = _mapping(data)
        return cls(tools=ToolsConfig.from_dict(data.get("tools")),
                   browser=BrowserConfig.from_dict(data.get("browser")),
                   k3s=K3sConfig.from_dict(data.get("k3s")),
                   network=NetworkConfig.from_dict(data.get("network")),
                   podman=PodmanConfig.from_dict(data.get("podman")), audio=_bool(data, "audio", False), links=LinksConfig.from_dict(data.get("links")),
                   persistent_cache=_bool(data, "persistent_cache", False),
                   env=EnvConfig.from_dict(data.get("env")))

    def validate(self) -> list[str]:
        return self.k3s.validate() + self.links.validate() + networking.problems(self.network, self.k3s)


@dataclass
class CredentialsConfig:
    """Host credentials and identity the box's own tools may use; all opt-in but Git identity and agent logins (see AgentsConfig)."""

    git: GitConfig = field(default_factory=GitConfig)
    github: GitHubConfig = field(default_factory=GitHubConfig)
    gitlab: GitLabConfig = field(default_factory=GitLabConfig)
    registries: RegistriesConfig = field(default_factory=RegistriesConfig)
    kubernetes: KubernetesConfig = field(default_factory=KubernetesConfig)
    cloud: CloudConfig = field(default_factory=CloudConfig)

    def to_dict(self) -> dict[str, Any]:
        return {"git": self.git.to_dict(), "github": self.github.to_dict(), "gitlab": self.gitlab.to_dict(),
                "registries": self.registries.to_dict(),
                "kubernetes": self.kubernetes.to_dict(), "cloud": self.cloud.to_dict()}

    def needed_tools(self) -> dict[str, str]:
        """Image tool groups the active forwarding needs, and what needs each.

        Forwarded configuration without its tool is a box that looks set up
        and is not; the menu ticks these groups when forwarding is turned on
        and launch warns when they are missing anyway.
        """
        needed = {}
        if self.kubernetes.active:
            needed["kubernetes"] = "Kubernetes configs"
        if self.cloud.active and self.cloud.yc:
            needed["yc"] = "Cloud CLI profiles (Yandex Cloud)"
        if self.cloud.active and self.cloud.aws:
            needed["aws"] = "Cloud CLI profiles (AWS)"
        return needed

    @classmethod
    def from_dict(cls, data: Any) -> "CredentialsConfig":
        data = _mapping(data)
        return cls(git=GitConfig.from_dict(data.get("git")), github=GitHubConfig.from_dict(data.get("github")),
                   gitlab=GitLabConfig.from_dict(data.get("gitlab")),
                   registries=RegistriesConfig.from_dict(data.get("registries")),
                   kubernetes=KubernetesConfig.from_dict(data.get("kubernetes")),
                   cloud=CloudConfig.from_dict(data.get("cloud")))


@dataclass
class PersonalBrowserConfig:
    """Host-owned desktop access; projects and isolated browsing cannot enable it."""

    enabled: bool = False
    browser: str = "auto"
    #: Entries such as ``chrome:Profile 1`` or a bare directory of the preferred
    #: browser; ``["all"]`` follows what is installed; empty is the last-used profile.
    profiles: list[str] = field(default_factory=list)
    auto_connect: bool = False

    def to_dict(self):
        return {"enabled": self.enabled, "browser": self.browser,
                "profiles": list(self.profiles) if isinstance(self.profiles, list) else self.profiles,
                "auto_connect": self.auto_connect}

    @classmethod
    def from_dict(cls, data):
        return cls(_bool(data, "enabled", False), (_str(data, "browser") or "auto"), _copied(data, "profiles", list),
                   _bool(data, "auto_connect", False))

    def validate(self):
        from .personal_browser import ALL, BROWSERS, split_choice, valid_directory

        if not isinstance(self.profiles, list) or not all(isinstance(item, str) for item in self.profiles):
            return ["host.personal_browser.profiles must be a list of names"]
        if ALL in self.profiles:
            return [] if self.profiles == [ALL] else ["host.personal_browser.profiles: use all by itself"]
        for item in self.profiles:
            browser, directory = split_choice(item)
            if not valid_directory(directory) or ":" in item and browser not in BROWSERS:
                return ["host.personal_browser.profiles entries must look like chrome:Default, chromium:Profile 2 or Profile 2"]
        if len(set(self.profiles)) != len(self.profiles):
            return ["host.personal_browser.profiles contains a duplicate"]
        return []


@dataclass
class HostConfig:
    """Host-owned notifications, desktop browser access and skill links."""

    notifications: NotificationsConfig = field(default_factory=NotificationsConfig)
    #: Link the shared skills into Claude's skill directory, so host Claude
    #: sessions see them as well.
    claude_skill_links: bool = True
    #: Install the skills of enabled tools. They add a few lines to every session, also outside agent-box.
    tool_skills: bool = True
    #: Allow first-use setup only from a verified, interactive Herdr Desktop terminal.
    herdr_desktop: bool = True
    personal_browser: PersonalBrowserConfig = field(default_factory=PersonalBrowserConfig)

    def to_dict(self) -> dict[str, Any]:
        return {"notifications": self.notifications.to_dict(),
                "personal_browser": self.personal_browser.to_dict(),
                "herdr_desktop": self.herdr_desktop,
                "claude_skill_links": self.claude_skill_links,
                "tool_skills": self.tool_skills}

    @classmethod
    def from_dict(cls, data: Any) -> "HostConfig":
        data = _mapping(data)
        return cls(notifications=NotificationsConfig.from_dict(data.get("notifications")),
                   herdr_desktop=_bool(data, "herdr_desktop", True),
                   personal_browser=PersonalBrowserConfig.from_dict(data.get("personal_browser")),
                   claude_skill_links=_bool(data, "claude_skill_links", True),
                   tool_skills=_bool(data, "tool_skills", True))


#: Long enough for any language name, short enough that a value cannot carry instructions into a prompt.
LANGUAGE_LIMIT = 40


def language_problems(language: str, field="workflow.language") -> list[str]:
    """Why a working language cannot be put into a generated prompt as is.

    The value is free text so any language can be named in its own words; a
    list of codes would need a catalogue agent-box has no other use for. One
    short line is the only shape that substitutes into a prompt without
    breaking it or adding a rule of its own.
    """
    import unicodedata
    # Zl and Zp are Unicode's line and paragraph separators, which a prompt reader also breaks on.
    if any(unicodedata.category(character)[0] == "C" or unicodedata.category(character) in ("Zl", "Zp")
           for character in language):
        return [f"{field} must be one line without control characters"]
    if len(language) > LANGUAGE_LIMIT:
        return [f"{field} must be at most {LANGUAGE_LIMIT} characters, a language name such as English"]
    return []


@dataclass
class Config:
    """The whole file, one section per menu entry at the root."""

    agents: AgentsConfig = field(default_factory=AgentsConfig)
    box: BoxConfig = field(default_factory=BoxConfig)
    credentials: CredentialsConfig = field(default_factory=CredentialsConfig)
    tracker: TrackerConfig = field(default_factory=TrackerConfig)
    workflow: WorkflowConfig = field(default_factory=WorkflowConfig)
    host: HostConfig = field(default_factory=HostConfig)
    #: Providers use account credentials and commands run with local permissions.
    usage: dict = field(default_factory=dict, repr=False)

    def to_dict(self) -> dict[str, Any]:
        return {
            "version": VERSION,
            "agents": self.agents.to_dict(),
            "usage": checked_layout(self.usage),
            "box": self.box.to_dict(),
            "credentials": self.credentials.to_dict(),
            "tracker": self.tracker.to_dict(),
            "workflow": self.workflow.to_dict(),
            "host": self.host.to_dict(),
        }

    @classmethod
    def from_dict(cls, data: Any, *, saved=False) -> "Config":
        if not isinstance(data, dict):
            return cls()
        return cls(
            agents=AgentsConfig.from_dict(data.get("agents")),
            usage=_read_usage(data, saved=saved),
            box=BoxConfig.from_dict(data.get("box")),
            credentials=CredentialsConfig.from_dict(data.get("credentials")),
            tracker=TrackerConfig.from_dict(data.get("tracker")),
            workflow=WorkflowConfig.from_dict(data.get("workflow")),
            host=HostConfig.from_dict(data.get("host")),
        )


CHOICES = {
    "host.personal_browser.browser": ("auto", "chrome", "chromium"),
    "box.network.mode": ("default", "host"),
    "agents.default": LAUNCH_AGENTS,
    "tracker.provider": ("", *TRACKER_PROVIDERS),
    "workflow.merge_mode": ("github", "local"),
    "workflow.balance.mode": ("off", "weighted"),
    "workflow.sync.policy": ("off", "auto", "always"),
    "workflow.sync.scope": ("parent", "project"),
    "workflow.review.policy": ("off", "auto", "always"),
    "workflow.review.incremental": REVIEW_INCREMENTAL,
    "workflow.review.dismiss": REVIEW_DISMISS,
    "workflow.review.github_provider": ("auto", "local", "codex", "claude"),
    "box.k3s.lifetime": K3S_LIFETIMES,
}


def validate(config, *, reviewers=None):
    """Global drafts and hand-edited files must pass the same checks before applying.

    ``reviewers`` holds the global review settings when ``config`` includes a
    project's: the final reviewer belongs to the global lists, not to its own.
    """
    from .external_config import validate_connections
    from .repo_binding import server_identity
    errors = (config.workflow.validate(config.agents.external_apis) + config.agents.codex.validate() + config.box.validate()
              + config.agents.proxy.validate(editing=True) + config.host.personal_browser.validate()
              + config.host.notifications.validate()
              + validate_connections(config))
    for provider, connection in config.tracker.connections.items():
        if connection.url:
            try:
                server_identity(connection.url)
            except AgentBoxError as exc:
                errors.append(f"tracker.connections.{provider}.url: {exc}")
    if not errors and (problem := (reviewers or config.workflow.review).final_selection_error()):
        errors.append(problem)
    return errors


def _check_saved_fields(data, config):
    """A typed Config alone cannot tell an omitted field from a rejected value."""
    schema = Config().to_dict()
    schema["tracker"]["connections"] = {
        name: {**TrackerConnection().to_dict(), "username": ""} for name in TRACKER_PROVIDERS}
    # These readers discard unsafe names. Compare the selections without echoing them.
    schema["credentials"] = config.credentials.to_dict()
    schema["box"]["env"] = config.box.env.to_dict()

    def check(values, expected, path=()):
        for key, value in values.items():
            if key not in expected:
                continue
            full = (*path, key)
            dotted = ".".join(full)
            field = expected[key]
            if type(value) is not type(field):
                raise AgentBoxError(f"{dotted} has an invalid type, expected {type(field).__name__}")
            if dotted in CHOICES and value.strip() not in CHOICES[dotted]:
                raise AgentBoxError(f"{dotted} must be one of: {', '.join(CHOICES[dotted])}")
            if dotted in ("box.env.set", "box.env.forward") or full[0] == "credentials" and isinstance(field, list):
                if len(value) != len(field):
                    raise AgentBoxError(f"{dotted} contains an invalid or duplicate entry")
            elif isinstance(field, dict) and field:
                check(value, field, full)
            elif isinstance(field, list) and full[0] == "workflow":
                check_workflow_list(full, value)

    check(data, schema)


def _config_for_apply(data):
    config = Config.from_dict(data, saved=True)
    _check_saved_fields(data, config)
    errors = validate(config)
    if errors:
        raise AgentBoxError(errors[0])
    return config


def load_config(path: Path | None = None, *, required=False, for_apply=False) -> Config:
    """The saved configuration; only a missing file means all defaults.

    A file that exists but cannot be read stops here: read as defaults, it
    would let the menu save them over it and `config apply` unapply integrations.
    The apply path checks the exact document read under the integration lock.
    """
    path = CONFIG_FILE if path is None else path
    try:
        data = read_json(path)
    except FileNotFoundError:
        if required:
            raise
        return Config()
    except (OSError, ValueError) as exc:
        reason = exc.strerror if isinstance(exc, OSError) and exc.strerror else str(exc)
        raise AgentBoxError(f"Cannot read {path}: {reason}. Fix the file, or delete it "
                            "to start from defaults") from None
    if not isinstance(data, dict):
        raise AgentBoxError(f"{path} is not a JSON object. Fix the file, or delete it "
                            "to start from defaults")
    data = migrations.GLOBAL_CONFIG.prepare(data)
    return _config_for_apply(data) if for_apply else Config.from_dict(data, saved=True)


def save_config(config: Config, path: Path | None = None) -> None:
    """Persist global choices; missing settings follow the program defaults."""
    def overrides(values, defaults):
        result = {}
        for key, value in values.items():
            if key in defaults and value == defaults[key]:
                continue
            result[key] = (overrides(value, defaults[key])
                           if isinstance(value, dict) and isinstance(defaults.get(key), dict) else value)
        return result

    data = overrides(config.to_dict(), Config().to_dict())
    migrations.write(CONFIG_FILE if path is None else path, {"version": VERSION, **data},
                     _GLOBAL_CONFIG, mode=SECRET_MODE)


def migrate_config(path: Path | None = None) -> bool:
    """Persist during explicit apply or the first launch of an updated package."""
    return migrations.upgrade(CONFIG_FILE if path is None else path,
                              migrations.GLOBAL_CONFIG, validate=_config_for_apply, mode=SECRET_MODE)


def session_account(config):
    """The tracker account a session connects with: the global one, or --tracker's.

    The project configuration can name a URL but never a token, so the account
    comes from the configuration beneath the project overlay.
    """
    return getattr(config, "_project_base", config).tracker


def apply_box_policy(config, policy):
    """A session's shared capabilities belong to its box, even after a project edit."""
    import copy
    policy = migrations.BOX_POLICY.prepare(policy)
    shared = Config.from_dict(policy)
    config.box.tools.groups = copy.deepcopy(shared.box.tools.groups)
    config.box.k3s = shared.box.k3s
    config.box.network = shared.box.network
    config.box.podman = shared.box.podman
    config.box.persistent_cache = shared.box.persistent_cache
    config.box.audio = shared.box.audio
    config.box.links = shared.box.links
    config.credentials.git = shared.credentials.git
    config.credentials.github.config = shared.credentials.github.config
    config.credentials.gitlab = shared.credentials.gitlab
    config.credentials.registries = shared.credentials.registries
    config.credentials.kubernetes = shared.credentials.kubernetes
    config.credentials.cloud = shared.credentials.cloud
    if not policy["workflow_mount"]:
        config.workflow.enabled = config.tracker.enabled = False
    config._box_policy = copy.deepcopy(policy)
    return config


def effective_config(base=None, *, include_project=True, project_root=None) -> Config:
    """Global (or snapshot) < project < the owner's settings for it < this session's launch flags."""
    from . import launch_options, personal_config, project_config
    runtime_file = os.environ.get("AGENT_BOX_RUNTIME_CONFIG")
    launch = {}
    box_policy = getattr(base, "_box_policy", None)
    cluster_policy = getattr(base, "_cluster_policy", None)
    agy_state = getattr(base, "_agy_state_mounted", None)
    freehand_state = getattr(base, "_freehand_state_mounted", None)
    env_forward = getattr(base, "_env_forward", None)
    if base is None:
        if not runtime_file:
            base = load_config()
        else:
            from .errors import AgentBoxError
            try:
                rendered = read_json(Path(runtime_file))
            except (OSError, ValueError):
                raise AgentBoxError("Cannot read rendered workflow configuration") from None
            # The snapshot is rendered once at launch; after a schema change in the
            # checkout it no longer loads or validates although nothing the user saved is wrong.
            try:
                personal = rendered.get("personal")
                if personal is not None:
                    personal = personal_config.from_snapshot(personal)
                    # The snapshot renders one project's grants; another project opened here starts without them.
                    base = Config.from_dict(project_config.merge(rendered, personal["global"]))
                    base._personal_snapshot = personal
                else:
                    base = Config.from_dict(rendered)
                exclusions = rendered.get("private_paths", [])
                if not isinstance(exclusions, list) or not all(
                        isinstance(path, str) and "\0" not in path and Path(path).is_absolute() for path in exclusions):
                    raise ValueError
                base._private_paths = tuple(exclusions)
                base._session_container = bool(rendered.get("container", False))
                base._funes_nested = rendered.get("funes_nested") is True
                base._funes_stale = rendered.get("funes_stale") is True
                base._funes_unverified = rendered.get("funes_unverified") is True
                if "funes_profile" in rendered:
                    if base._session_container or not re.fullmatch(r"[0-9a-f]{64}", rendered["funes_profile"]):
                        raise ValueError
                    base._funes_profile = rendered["funes_profile"]
                if isinstance(rendered.get("workflow_guidance"), dict):
                    base._workflow_guidance = rendered["workflow_guidance"]
                if "network" in rendered.get("box", {}):
                    # A running namespace cannot follow later project edits.
                    base._network_policy = NetworkConfig.from_dict(rendered["box"]["network"])
                # Only agent-box's own messages are shown: other exceptions may quote values.
                errors = base.workflow.validate(base.agents.external_apis) + base.agents.codex.validate()
            except AgentBoxError as exc:
                errors = [str(exc)]
            except (ValueError, TypeError, AttributeError):
                errors = ["the snapshot has an unexpected shape"]
            if errors:
                raise AgentBoxError(
                    "This session's configuration snapshot was rendered at launch for an older "
                    f"agent-box configuration schema ({'; '.join(errors)}). Restart the agent-box "
                    "session to render a current snapshot") from None
            if "global_tracker_urls" in rendered:
                base._global_tracker_urls = rendered["global_tracker_urls"]
            launch = rendered.get("launch") if isinstance(rendered.get("launch"), dict) else {}
            box_policy = rendered.get("box_policy")
            if isinstance(rendered.get("global_browser_enabled"), bool):
                base._global_browser_enabled = rendered["global_browser_enabled"]
            cluster_policy = rendered.get("cluster_policy")
            if cluster_policy is not None:
                base.box.k3s = K3sConfig.from_dict(cluster_policy)
                base._cluster_policy = cluster_policy
            agy_state = rendered.get("agy_state")
            if isinstance(agy_state, bool):
                base._agy_state_mounted = agy_state
            freehand_state = rendered.get("freehand_state")
            if isinstance(freehand_state, bool):
                base._freehand_state_mounted = freehand_state
            if isinstance(rendered.get("env_forward"), list) and all(
                    isinstance(item, str) for item in rendered["env_forward"]):
                env_forward = tuple(rendered["env_forward"])
                base._env_forward = env_forward
            if box_policy is not None:
                apply_box_policy(base, box_policy)
            base, launch = personal_config.reopened(base, launch, project_root)
    import copy
    base = copy.deepcopy(base)
    # The editor needs the original URLs, but a session must not retain an
    # unused global token just to remember where those URLs came from.
    source = getattr(base, "_project_base", base)
    base._global_tracker_urls = getattr(source, "_global_tracker_urls", {
        name: connection.url for name, connection in source.tracker.connections.items()})
    if not include_project:
        # A nested launch starts from this session's flags and adds its own.
        base._launch = launch
        return base
    if problem := source.workflow.review.final_selection_error():
        from .errors import AgentBoxError
        raise AgentBoxError(problem)
    project = (project_config.load(project_config.effective_path(project_root))
               if project_root is not None else project_config.load())
    settings, names = personal_config.current(base, project_root)
    result = personal_config.layered(base, project, settings, names)
    if hasattr(base, "_network_policy"):
        result.box.network = copy.deepcopy(base._network_policy)
    if box_policy is not None:
        apply_box_policy(result, box_policy)
        if settings:
            # The rendered layer just gained this project's grants; the box admitted its own.
            apply_box_policy(result._project_base, box_policy)
    if cluster_policy is not None:
        result.box.k3s = K3sConfig.from_dict(cluster_policy)
        result._cluster_policy = cluster_policy
    if isinstance(agy_state, bool):
        result._agy_state_mounted = agy_state
    if isinstance(freehand_state, bool):
        result._freehand_state_mounted = freehand_state
    if env_forward is not None:
        result._env_forward = env_forward
    return launch_options.apply(result, launch) if launch else result


def effective_config_source() -> dict[str, str]:
    """Identify the source without dumping the credentials it may contain."""
    runtime_file = os.environ.get("AGENT_BOX_RUNTIME_CONFIG")
    if runtime_file:
        return {"kind": "runtime", "path": str(Path(runtime_file))}
    return {"kind": "host" if CONFIG_FILE.is_file() else "defaults", "path": str(CONFIG_FILE)}


def session_check_note() -> str | None:
    """Said after a project save checked against a session, whose settings can differ from the host's saved ones."""
    if effective_config_source()["kind"] != "runtime":
        return None
    return "Checked against this session's settings. A new launch on the host checks its saved settings again."


def session_snapshot_only() -> bool:
    """Whether the only configuration readable here is a rendered session snapshot.

    A workspace box does not mount the saved file; the snapshot carries only
    the sections that cross into a box (tracker, workflow), so reading the
    missing path as "no integrations" is how the 2026-09-13 wipe happened.
    """
    from .runtime import inside_box
    return inside_box() or (bool(os.environ.get("AGENT_BOX_RUNTIME_CONFIG")) and not CONFIG_FILE.is_file())
