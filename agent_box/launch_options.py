"""Launch options: one table parses them, renders their help and applies them.

Session overrides travel in the launch's configuration snapshot under
``launch`` and are applied after the project configuration, so for that
session they win over both configuration files without being written to
either. A per-option environment variable was the rejected alternative: it
spread one launch's choices over as many spellings as there were settings.
"""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

from . import agy
from .config import AGENT_EFFORTS, AGENT_PROVIDERS, API_EFFORTS, TrackerConnection, model_entry, parse_env_spec, valid_name
from .errors import AgentBoxError
from .external_config import EFFORTS
from .speed import SPEEDS, configuration_error

SPEC = "PROVIDER[@API]:MODEL[:EFFORT][:SPEED]"
SPEED_HELP = ("Speed defaults to inherit. Append :fast or :standard for managed Codex or Claude "
              "without @API. For IDs that allow colons, :default preserves a literal suffix. "
              "In chat the coordinator repeats your choice until you change it. Changing speed alone "
              "keeps the model and effort.")
LITERAL_SUFFIX = "If the suffix is part of the model ID, append :default"


@dataclass(frozen=True)
class Option:
    name: str
    group: str
    help: str
    metavar: str = ""
    #: "switch" is --NAME, "negated" only --no-NAME, "pair" both spellings.
    form: str = "switch"
    container: bool = False
    #: Carried into the session snapshot, as opposed to shaping this launch only.
    session: bool = True
    choices: tuple[str, ...] = ()


LAUNCH, WORKFLOW, TRACKER, ACCESS = "Launch", "Workflow for this session", "Tracker for this session", "Access for this session"
OPTIONS = (
    Option("host", LAUNCH, "Run the host's agent CLI, without a container", session=False),
    Option("workspace", LAUNCH, "Workspace root instead of the Git top level", "PATH", session=False),
    Option("mount", LAUNCH, "Also bind-mount a host directory; repeatable", "PATH[:ro]", container=True, session=False),
    Option("network", LAUNCH, "Workspace network; host shares localhost and host ports", "default|host",
           container=True, session=False, choices=("default", "host")),
    Option("publish", LAUNCH, "Publish a workspace port; repeatable, replaces saved list", "[IP:]HOST:CONTAINER[/tcp|udp]",
           form="pair", container=True, session=False),
    Option("host-port", LAUNCH, "Forward a host service into workspace localhost; repeatable", "HOST:WORKSPACE[/tcp|udp]",
           container=True, session=False),
    Option("host-ports", LAUNCH, "Clear selected host-service forwards", form="negated", container=True, session=False),
    Option("env", LAUNCH, "Set NAME, or forward it from this shell by name; repeatable", "NAME[=VALUE]", session=False),
    Option("tmux", LAUNCH, "Start directly, without a detachable tmux session", form="negated", session=False),
    Option("kvm", LAUNCH, "Do not pass /dev/kvm through", form="negated", container=True, session=False),
    Option("worker", WORKFLOW, "Pin the worker model", "SPEC"),
    Option("reviewer", WORKFLOW, "Pin the reviewer model", "SPEC"),
    Option("sync", WORKFLOW, "Pin the sync model", "SPEC"),
    Option("scout", WORKFLOW, "Pin the scout model", "SPEC"),
    Option("tiers", WORKFLOW, "Select worker, reviewer and sync models by task tier", form="pair"),
    Option("review", WORKFLOW, "When review is required", "off|auto|always", choices=("off", "auto", "always")),
    Option("rounds", WORKFLOW, "Review attempt limit per task", "N"),
    Option("merge", WORKFLOW, "Delivery route", "github|local", choices=("github", "local")),
    Option("push", WORKFLOW, "Back up task branches and publish integrated work", form="pair"),
    Option("workflow", WORKFLOW, "Start without workflow and tracker", form="negated"),
    Option("tracker", TRACKER, "Tracker server; the token is read from VIKUNJA_TOKEN by name", "URL"),
    Option("project", TRACKER, "Tracker project ID", "ID"),
    Option("gh-token", ACCESS, "GitHub token", form="pair", container=True),
    Option("gh-config", ACCESS, "Copy of the host gh configuration", form="pair", container=True),
    Option("glab-config", ACCESS, "Copy of the host glab configuration", form="pair", container=True),
    Option("git-config", ACCESS, "Copy of the full host Git configuration", form="pair", container=True),
    Option("registries", ACCESS, "Container registry and Helm logins chosen in agent-box config",
           form="pair", container=True),
    Option("kubeconfigs", ACCESS, "Kubeconfig files chosen in agent-box config", form="pair", container=True),
    Option("cloud-profiles", ACCESS, "Cloud CLI profiles chosen in agent-box config", form="pair", container=True),
    Option("k3s", ACCESS, "This project's shared k3s cluster (host or container)", form="pair"),
    Option("freehand-state", ACCESS, "Share the Freehand home with a new shell box", container=True, session=False),
    Option("links", ACCESS, "Host web-link broker and temporary localhost callback forwarding", form="pair", container=True),
    Option("api-keys", ACCESS, "Provider API key variables", form="pair", container=True),
    Option("personal-browser", ACCESS, "Connect to the desktop browser through its Playwright extension", form="pair"),
    Option("personal-browser-profile", ACCESS, "Desktop browser profiles for this launch, such as chrome:Default,Profile 2, all or last (last used); does not enable access", "PROFILES"),
    Option("browser", ACCESS, "Do not start the agent browser MCP server", form="negated"),
    Option("remote-control", ACCESS, "Claude, Codex or agy. Turn off for Telegram follow-ups to Claude or agy",
           form="pair"),
    Option("notify", ACCESS, "Telegram notifications; turning them on needs them set up in agent-box config",
           form="pair"),
)
BY_NAME = {option.name: option for option in OPTIONS}
FLAGS = {**{f"--{o.name}": (o, True) for o in OPTIONS if o.form != "negated"},
         **{f"--no-{o.name}": (o, False) for o in OPTIONS if o.form != "switch"}}
WORKFLOW_KEYS = {o.name for o in OPTIONS if o.group == WORKFLOW and o.name != "workflow"}
CREDENTIAL_SELECTIONS = {"registries": "registries", "kubeconfigs": "kubernetes", "cloud-profiles": "cloud"}
CREDENTIAL_SNAPSHOTS = {"git-config": ("git", "full_config"), "gh-config": ("github", "config"),
                        "glab-config": ("gitlab", "config")}


@dataclass
class LaunchOptions:
    host: bool = False
    workspace: str = ""
    mounts: list[str] = field(default_factory=list)
    env: list[tuple[str, str | None]] = field(default_factory=list)
    tmux: bool = True
    kvm: bool = True
    #: Session overrides by key; the snapshot stores exactly this mapping.
    overrides: dict[str, object] = field(default_factory=dict)
    network: str | None = None
    publish: list[str] | None = None
    host_ports: list[str] | None = None
    freehand_state: bool = False

    def given(self):
        """The options used, for refusing those that cannot apply where they were given."""
        used = {"host": self.host, "workspace": self.workspace, "mount": self.mounts,
                "env": self.env, "tmux": not self.tmux, "kvm": not self.kvm,
                "freehand-state": self.freehand_state}
        names = [name for name, value in used.items() if value] + list(self.overrides)
        names += [name for name, value in (("network", self.network), ("publish", self.publish),
                                           ("host-port", self.host_ports)) if value is not None]
        return [BY_NAME[name] for name in dict.fromkeys(names)]


def spelling(option):
    return {"switch": f"--{option.name}", "negated": f"--no-{option.name}",
            "pair": f"--[no-]{option.name}"}[option.form]


def parse_spec(flag, text):
    """Read speed before effort so :default can escape either suffix in a model ID."""
    head, _, rest = text.partition(":")
    provider, at, api = head.partition("@")
    prefix, colon, speed = rest.rpartition(":")
    if colon and speed in SPEEDS:
        rest = prefix
    else:
        speed = "inherit"
    model, colon, effort = rest.rpartition(":")
    if not colon or (provider != "agy" and effort not in EFFORTS):
        model, effort = rest, "default"
    if provider not in AGENT_PROVIDERS or not model or (at and not valid_name(api)):
        raise AgentBoxError(f"{flag} expects {SPEC}, for example claude:opus:high")
    if provider == "agy":
        if reason := agy.managed_model_error(model, external=bool(api)):
            raise AgentBoxError(f"{flag}: {reason}")
    allowed = (API_EFFORTS if api else AGENT_EFFORTS)[provider]
    if effort not in allowed:
        detail = f"Use {', '.join(allowed)}" if provider == "agy" else LITERAL_SUFFIX
        raise AgentBoxError(f"{flag}: {head} does not support effort {effort or '(empty)'}. {detail}")
    spec = model_entry({"provider": provider, "model": model, "effort": effort, "api_provider": api, "speed": speed})
    if reason := configuration_error(provider, spec):
        if provider != "agy" and (provider != "mcode" or api):
            reason += ". " + LITERAL_SUFFIX
        raise AgentBoxError(f"{flag}: {reason}")
    return [spec]


def convert(option, flag, text):
    if option.choices and text not in option.choices:
        raise AgentBoxError(f"{flag} expects {option.metavar}")
    if option.name in ("worker", "reviewer", "scout", "sync"):
        parse_spec(flag, text)
    if option.name == "rounds":
        if not text.isdigit() or int(text) < 1:
            raise AgentBoxError(f"{flag} expects a positive integer")
        return int(text)
    if option.name == "tracker":
        from .repo_binding import server_identity
        return server_identity(text)
    return text


def parse(argv: list[str]) -> tuple[LaunchOptions, list[str]]:
    """Leading agent-box options, and the untouched rest.

    Options end at the first token that is not one of ours or a bare ``--``,
    so an agent's own ``--model`` after ``claude``/``codex``, or directly
    after the options when the default agent starts, is never ours. A
    misspelled option therefore reaches the agent, which rejects it.
    """
    options = LaunchOptions()
    index = 0
    while index < len(argv):
        token = argv[index]
        if token == "--":
            return options, argv[index + 1:]
        flag, inline, text = token.partition("=")
        option, positive = FLAGS.get(flag, (None, None))
        if option is None:
            break
        if not option.metavar or not positive:
            if inline:
                raise AgentBoxError(f"{flag} takes no value")
            value = positive
        else:
            if not inline:
                index += 1
                text = argv[index] if index < len(argv) else ""
            if not text:
                raise AgentBoxError(f"{flag} requires {option.metavar}")
            value = convert(option, flag, text)
        index += 1
        if option.name in ("publish", "host-port", "host-ports"):
            attr = "publish" if option.name == "publish" else "host_ports"
            previous = getattr(options, attr)
            clear = not positive
            # Repeating --no-NAME says the same thing; only clearing and adding contradict.
            if previous is not None and clear != (previous == []):
                raise AgentBoxError(f"{flag} conflicts with an earlier network list option")
            if clear:
                setattr(options, attr, [])
            else:
                from .networking import parse_port
                try:
                    parse_port(value, forward=attr == "host_ports")
                except ValueError as exc:
                    raise AgentBoxError(f"{flag}: {exc}") from None
                setattr(options, attr, [*(previous or []), value])
        elif option.name == "network":
            if options.network not in (None, value):
                raise AgentBoxError("--network is given twice with different values")
            options.network = value
        elif option.name == "mount":
            options.mounts.append(value)
        elif option.name == "env":
            try:
                options.env.append(parse_env_spec(value))
            except ValueError as exc:
                raise AgentBoxError(str(exc)) from None
        elif not option.session:
            setattr(options, option.name.replace("-", "_"), value)
        else:
            if options.overrides.get(option.name, value) != value:
                raise AgentBoxError(f"{flag} is given twice with different values")
            options.overrides[option.name] = value
    return options, argv[index:]


def apply(config, overrides):
    """Apply session overrides in place; applying the same mapping again changes nothing."""
    workflow = config.workflow
    if "workflow" in overrides and overrides.keys() & {"tracker", "project"}:
        raise AgentBoxError("--tracker and --project contradict --no-workflow")
    for key, value in overrides.items():
        if key in ("worker", "reviewer", "scout", "sync"):
            workflow.pins[key] = parse_spec(f"--{key}", value)
        elif key == "review":
            workflow.review.policy = value
        elif key == "rounds":
            workflow.review.max_rounds = value
        elif key == "merge":
            workflow.merge_mode = value
        elif key == "push":
            workflow.auto_push = value
        elif key == "tiers":
            workflow.use_tiers = value
        elif key == "workflow":
            workflow.enabled = config.tracker.enabled = False
        elif key == "tracker":
            config.tracker.connections.setdefault(config.tracker.provider, TrackerConnection()).url = value
        elif key == "gh-token":
            config.credentials.github.token = value
        elif key in CREDENTIAL_SNAPSHOTS:
            section, setting = CREDENTIAL_SNAPSHOTS[key]
            setattr(getattr(config.credentials, section), setting, value)
        elif key in CREDENTIAL_SELECTIONS:
            getattr(config.credentials, CREDENTIAL_SELECTIONS[key]).enabled = value
        elif key == "k3s":
            config.box.k3s.enabled = value
        elif key == "links":
            config.box.links.enabled = value
        elif key == "api-keys":
            config.agents.host_env.api_keys = value
        elif key == "personal-browser":
            config.host.personal_browser.enabled = value
        elif key == "personal-browser-profile":
            from .personal_browser import names
            if not (chosen := names(value)):
                raise AgentBoxError("--personal-browser-profile needs a profile, such as chrome:Default, all or last (last used)")
            config.host.personal_browser.profiles = [] if chosen == ["last"] else chosen
        elif key == "browser":
            config.box.browser.off = True
        elif key == "remote-control":
            config.agents.claude.remote_control = config.agents.codex.remote_control = value
            config.agents.agy.remote_control = value
        elif key == "notify" and not value:
            config.host.notifications.enabled = False
    used = [key for key in overrides if key in WORKFLOW_KEYS]
    if used and not workflow.enabled:
        raise AgentBoxError(f"--{used[0]} needs workflow; enable it in agent-box config"
                            + (" and drop --no-workflow" if "workflow" in overrides else ""))
    tracker_keys = [key for key in ("tracker", "project") if key in overrides]
    if tracker_keys and not config.tracker.enabled:
        # A session may point the tracker elsewhere, never open a gate the saved configuration keeps closed.
        raise AgentBoxError(f"--{tracker_keys[0]} needs the tracker; enable it in agent-box config")
    for role, models in workflow.pins.items():
        api = models[0]["api_provider"]
        if api and not (api in config.agents.external_apis and config.agents.external_apis[api].enabled):
            raise AgentBoxError(f"--{role} names API provider {api}, which is not an enabled external provider")
    errors = workflow.validate(config.agents.external_apis) if used else []
    if errors:
        raise AgentBoxError(errors[0])
    config._launch = dict(overrides)
    return config


def ineffective(config, overrides, *, session=False):
    """Flags accepted for this launch that change nothing; the launch goes on without them."""
    lines = []
    if overrides.get("registries") and not config.credentials.registries.active:
        lines.append("--registries has nothing to forward; choose registry hosts or Helm repositories "
                     "in agent-box config (Credentials > Container registries)")
    if overrides.get("kubeconfigs") and not config.credentials.kubernetes.active:
        lines.append("--kubeconfigs has nothing to forward; choose kubeconfig files "
                     "in agent-box config (Credentials > Kubernetes configs)")
    if overrides.get("cloud-profiles") and not config.credentials.cloud.active:
        lines.append("--cloud-profiles has nothing to forward; choose cloud profiles "
                     "in agent-box config (Credentials > Cloud CLI profiles)")
    if overrides.get("notify"):
        if session:
            lines.append("--notify ignored: it applies to launches from the host; "
                         "a session cannot turn notifications on")
        elif not config.host.notifications.usable:
            lines.append("--notify ignored: enable and set up Telegram notifications in agent-box config")
    return lines


def bind_tracker_account(config, url, environ=None):
    """Put the ``--tracker`` account beneath the project overlay, where the snapshot renders it from.

    The effective provider decides, since the project may select one the
    saved configuration does not. The token is read by name from the
    launching shell, so its value never enters an argv.
    """
    environ = os.environ if environ is None else environ
    if not config.tracker.provider:
        raise AgentBoxError("--tracker needs the vikunja provider selected with agent-box config or in the project configuration")
    if config.tracker.provider != "vikunja":
        raise AgentBoxError(f"--tracker supports the vikunja tracker; this configuration selects {config.tracker.provider}")
    token = environ.get("VIKUNJA_TOKEN", "")
    if not token.strip():
        raise AgentBoxError("--tracker needs VIKUNJA_TOKEN exported in this shell; the token is never passed as an argument")
    for target in {id(c): c for c in (getattr(config, "_project_base", config), config)}.values():
        target.tracker.connections["vikunja"] = TrackerConnection(url, token)


def describe(overrides):
    """The session's overrides as the flags that set them."""
    parts = []
    for key, value in overrides.items():
        parts.append(f"--{key} {value}" if BY_NAME[key].metavar else
                     f"--{key}" if value is True else f"--no-{key}")
    return " ".join(parts)


def session_overrides():
    """This session's launch overrides, read from its snapshot; empty outside a session."""
    from .atomicio import read_json
    path = os.environ.get("AGENT_BOX_RUNTIME_CONFIG")
    try:
        launch = read_json(Path(path)).get("launch") if path else None
    except (OSError, ValueError, AttributeError):
        return {}
    return launch if isinstance(launch, dict) else {}


def help_text():
    lines = []
    for group in (LAUNCH, WORKFLOW, TRACKER, ACCESS):
        lines += ["", f"{group}:"]
        for option in (o for o in OPTIONS if o.group == group):
            usage = f"{spelling(option)} {option.metavar}".rstrip()
            suffix = " (container)" if option.container else ""
            if len(usage) > 22:
                lines += [f"  {usage}", f"  {'':22}  {option.help}{suffix}"]
            else:
                lines.append(f"  {usage:22}  {option.help}{suffix}")
    return "\n".join(lines[1:])
