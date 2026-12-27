"""Command-line dispatch. Kept free of business logic beyond argument parsing."""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path
from typing import NoReturn

from . import claude_settings, herdr
from . import notify as notify_module
from . import statusline as statusline_module
from . import usage as usage_module
from .atomicio import read_json
from .config import (
    EXTERNAL_AGENTS,
    LAUNCH_AGENTS,
    effective_config,
    effective_config_source,
    load_config,
    save_config,
    session_check_note,
    session_snapshot_only,
)
from .errors import AgentBoxError
from .paths import CLAUDE_HOME

BOX_STOP = "agent-box [--workspace PATH] stop [--cluster-data] [--podman-data]"
HOST_STOP = "agent-box --host [--workspace PATH] stop"
CONFIG_SET = "agent-box config set --project|--personal|--global [--dry-run] (PATH=JSON | --reset PATH)..."
WORKSPACES = "agent-box workspaces [(rm ID|PATH... | prune | revoke-recovery ID) [--yes]]"


def die(message: str) -> NoReturn:
    print(f"agent-box: {message}", file=sys.stderr)
    raise SystemExit(1)


def usage_text() -> None:
    from .launch_options import SPEC, SPEED_HELP, help_text
    agents = "|".join(LAUNCH_AGENTS)
    external = "|".join(EXTERNAL_AGENTS)
    print(f"""Usage:
  agent-box [OPTIONS] [{agents}] [AGENT ARGS...]
  agent-box [OPTIONS] ext API [{external}] [AGENT ARGS...]
  agent-box [OPTIONS] shell [BASH ARGS...]
  agent-box [OPTIONS] doctor
  agent-box [--host] [--workspace PATH] attach [SESSION]
  {BOX_STOP}
  {HOST_STOP}
  {WORKSPACES}
  agent-box config [--project | --personal | show | describe [PATH] | check [mcode|agy] | apply]
  {CONFIG_SET}
  agent-box config proposal [apply | discard]
  agent-box usage [{"|".join(usage_module.PROVIDERS)}|all] [--no-cache] [--json]
  agent-box usage --panel
  agent-box notify test
  agent-box links open URL
  agent-box funes recall QUERY | get SESSION [--from N] [--to N] | sessions | status
  agent-box build | update | rebuild
  agent-box uninstall [--purge] [--yes]
  agent-box completion bash|zsh
  agent-box tracker COMMAND | workflow COMMAND | text COMMAND
  agent-box selftest | help
  agent-box version | --version | -v | -V

Options go before the agent; everything after it reaches the agent unchanged,
and '--' ends them early. Without an agent name the default agent starts
(agents.default) and receives only options: a prompt needs the agent named,
so an unknown word is refused as a command instead of becoming a prompt. Launch options shape only this launch. Options in the
"for this session" groups travel with the session, are never saved, and
'agent-box config show' inside the session lists them.
SPEC is {SPEC}, for example codex:gpt-6.3-astra:xhigh:fast or agy@lab:gemini-test:low.
{SPEED_HELP}
Antigravity workflow roles always run managed and need CLI 1.5.30 or newer.
Host MiniMax and Antigravity logins are forwarded into every new box while
keeping databases, sessions and settings per workspace.
For Gemini API-key billing in a box, use --env GEMINI_API_KEY or grant the key
in box.env.forward or box.env.set.

{help_text()}

Sessions:
  {", ".join(LAUNCH_AGENTS)}
                          Start the agent in this workspace's box, or on the host with --host
  freehand                Requires box.tools.freehand in a box. Shares ~/.freehand with the host.
  shell, doctor           A shell in the box; check the box and its integrations
                          Create from current settings, or enter the running box;
                          explicit shared-access conflicts require agent-box stop
  ext API                 Start {"/".join(EXTERNAL_AGENTS)} against an enabled external API provider
  attach [SESSION]        Reattach to a detached session; detach with C-\\ d
  stop [--cluster-data] [--podman-data]
                          Remove the box and its sessions and stop its k3s cluster; --cluster-data also
                          deletes the cluster's data, --podman-data the nested Podman data even when
                          box.podman.persistent_data keeps it
  --host stop             End this project's host sessions
  workspaces [(rm ID|PATH... | prune) [--yes]]
                          Every project's box, k3s cluster, nested Podman data and state on this host;
                          rm deletes all of it for the named workspaces, prune for every workspace
                          whose directory is gone; both confirm first unless --yes
  workspaces revoke-recovery ID [--yes]
                          Inspect one abandoned Herdr host recovery. Add --yes to revoke it

Configuration:
  config                  Interactive setup, saved to ~/.config/agent-box/config.json and applied
  config --project        Edit this repository's .agent-box.json
  config --personal       Edit your own settings for this project, kept on this host outside the repository
  config show             Effective settings, tokens redacted
  config describe [PATH]  Redacted JSON overview or setting details, with help, layered values and API catalog drill-down
  config set --project    Validate, diff and save .agent-box.json changes; values are JSON, --reset inherits again
  config set --personal   The same for your own project settings; runs in a host terminal outside agent sessions
  config set --global     Record checked global changes as this checkout's proposal; credentials stay in the menu
  config proposal         Show the proposal; apply saves and applies it on the host after a y/N confirmation
  config check            Check notification settings and show setup guidance
  config check mcode      Check MiniMax hooks, browsers and shared skills without starting tools
  config check agy        Check Antigravity settings, hooks, MCP and skills without starting tools
  config apply            Apply the saved file after editing it by hand
  usage                   Remaining subscription limits (--panel for widgets)
  notify test             Send a test Telegram notification

Installation:
  build                   Build the workspace image; update refreshes its tools,
                          rebuild also pulls the base image
  uninstall               Remove agent-box integrations and every box
                          --purge also deletes config, state and listed Podman volumes
                          --yes skips purge confirmation
  completion bash|zsh     Print a shell completion script; --help says how to load it

Other:
  tracker, workflow       Task tracker and workflow; see their --help
  text                    Temporary UTF-8 page delivery; see text --help
  funes                   Search local cross-project memory (opt in under Agents > General)
  selftest                Fast checks without Podman
  statusline, notify claude|codex|agy|freehand
                          Entry points for agent status lines and notification hooks

Environment:
  AGENT_BOX_ENV_NAME=VALUE  --env NAME=VALUE as a shell prefix
  AGENT_BOX_IMAGE           Workspace image (default localhost/agent-box:latest)
  AGENT_BOX_CONFIG_DIR      Instead of ~/.config/agent-box
  AGENT_BOX_STATE_DIR       Instead of ~/.local/share/agent-box
  AGENT_BOX_AGENTS_DIR      Instead of ~/.agents
  AGENT_BOX_STATUSLINE=0    Leave the Claude and Antigravity status lines alone when applying

Examples:
  agent-box
  agent-box --host codex
  agent-box --reviewer claude:opus:high --review always codex
  agent-box --mount /srv/specs:ro --env DATABASE_URL claude
  export VIKUNJA_TOKEN=...; agent-box --tracker https://tasks.example.org --project 12 codex

Details: README.md and docs/.""")


# -- usage -----------------------------------------------------------------

def statusline_command(args: list[str]) -> None:
    if args:
        die("agent-box statusline takes no arguments")
    print(statusline_module.render(sys.stdin.read()))


USAGE_HELP = ("Usage: agent-box usage [codex|claude|mcode|agy|all] [--no-cache] [--json]\n"
              "       agent-box usage --panel\n"
              "Bare usage and --panel each advance their own rotation. Use all to see every value.")

#: Commands without a parser of their own; tracker, workflow, text, links and completion print their own help.
COMMAND_HELP = {
    "usage": USAGE_HELP,
    "statusline": "Usage: agent-box statusline\nRender the agent status line from the JSON payload on stdin.",
    "notify": "Usage: agent-box notify test\nSend a test Telegram notification.\n"
              "notify claude|codex|agy|freehand are entry points for notification hooks.",
    "config": "Usage: agent-box config [--project | --personal | show | describe [PATH] | check [mcode|agy] | apply]\n"
              f"       {CONFIG_SET}\n"
              "       agent-box config proposal [apply | discard]\n"
              "Without arguments: interactive setup. See agent-box help for each form.",
    "selftest": "Usage: agent-box selftest\nFast checks without Podman.",
    "version": "Usage: agent-box version\nPrint the package version.",
    "build": "Usage: agent-box build\nBuild the workspace image.",
    "update": "Usage: agent-box update\nRebuild the workspace image with refreshed tools.",
    "rebuild": "Usage: agent-box rebuild\nPull the base image and rebuild with refreshed tools.",
    "uninstall": "Usage: agent-box uninstall [--purge] [--yes]\nRemove agent-box integrations and every box.\n"
                 "--purge also deletes config, state and listed Podman volumes; --yes skips its confirmation.",
    "workspaces": f"Usage: {WORKSPACES}\n"
                  "List or delete every project's box, k3s cluster, nested Podman data and state on this host.",
    "attach": "Usage: agent-box [--host] [--workspace PATH] attach [SESSION]\n"
              "Reattach to a detached session; detach with C-\\ d.",
    "stop": f"Usage: {BOX_STOP}\n"
            f"       {HOST_STOP}\n"
            "Remove the box and its sessions and stop its k3s cluster.\n"
            "--cluster-data also deletes the cluster's data, --podman-data the nested Podman data.\n"
            "--host stop ends this project's host sessions.",
    "ext": f"Usage: agent-box [--host] ext API [{'|'.join(EXTERNAL_AGENTS)}] [AGENT ARGS...]\n"
           "Start an agent against an enabled external API provider.",
    "shell": "Usage: agent-box [OPTIONS] shell [BASH ARGS...]\nOpen a shell in this workspace's box.\n"
             "Bash's own help: agent-box shell -c 'bash --help'.",
    "doctor": "Usage: agent-box [OPTIONS] doctor\nCheck this workspace's box and its integrations.",
}


def command_help(argv: list[str]) -> str:
    """The help to print instead of running: empty unless ``argv`` asks an agent-box command for it.

    Agent arguments pass through by design, so ``claude --help`` stays the
    agent's. A shell takes bash's arguments, but nobody starts a box to read
    bash's usage, so a lone help flag after it is ours.
    """
    from . import launch_options
    try:
        _, args = launch_options.parse(argv)
    except AgentBoxError:
        return ""
    if not args or args[0] not in COMMAND_HELP:
        return ""
    name, rest = args[0], args[1:]
    if name == "shell":
        asked = rest in (["--help"], ["-h"])
    else:
        # ext and notify carry another program's arguments after their first words.
        rest = rest[:1] if name == "ext" else rest[:2] if name == "notify" else rest
        asked = bool({"--help", "-h"}.intersection(rest))
    return COMMAND_HELP[name] if asked else ""


def usage_command(args: list[str]) -> None:
    """How much of each subscription is left. Session state lives in
    `agent-box statusline`, which is the only caller Claude Code's payload
    reaches; this command answers from the cache or OAuth and takes no input.
    """
    if args in (["--help"], ["-h"]):
        print(USAGE_HELP)
        return
    from .usage_process import stop_with_command
    stop_with_command()
    if "--panel" in args:
        if args != ["--panel"]:
            die("usage --panel takes no provider or other options")
        from . import usage_panel
        line, diagnostics = usage_panel.render()
        print(line)
        for diagnostic in diagnostics:
            print(diagnostic, file=sys.stderr)
        return
    rest = [arg for arg in args if arg.startswith("-")]
    positional = [arg for arg in args if not arg.startswith("-")]
    if len(positional) > 1:
        die("usage accepts one provider: codex, claude, mcode, agy, or all")
    provider = positional[0] if positional else "all"
    if provider != "all" and provider not in usage_module.PROVIDERS:
        die(f"unsupported usage provider '{provider}'; expected codex, claude, mcode, agy, or all")
    if set(rest) - {"--no-cache", "--json"}:
        die("usage accepts --no-cache and --json, or --panel on its own")
    if rest:
        import json
        providers = usage_module.PROVIDERS if provider == "all" else (provider,)
        if provider == "all":
            layout = usage_module.configured_usage_layout()
            providers = tuple(p for p in providers if layout.provider_enabled(p))
        snapshots = usage_module.usage_snapshots(providers, no_cache="--no-cache" in rest, allow_refresh=True)
        if "--json" in rest:
            print(json.dumps(snapshots if provider == "all" else snapshots[0], indent=2))
        else:
            for snapshot in snapshots:
                line = f"{snapshot['provider']}: {usage_module.format_snapshot(snapshot)}"
                if provider == "all":
                    line = usage_module.colorize(line, usage_module.PROVIDER_COLORS[snapshot["provider"]])
                print(line)
                if snapshot.get("error"):
                    print(snapshot["error"], file=sys.stderr)
        if "--no-cache" in rest and any(not snapshot["fresh"] for snapshot in snapshots):
            raise SystemExit(1)
        return
    if provider != "all":
        collect = getattr(usage_module, f"{provider}_usage")
        print(collect(report=lambda message: print(message, file=sys.stderr)))
    elif positional:
        print(usage_module.join_segments(*usage_module.usage_segments()))
    else:
        from . import usage_panel
        line, diagnostics = usage_panel.render(panel=False)
        print(line)
        for diagnostic in diagnostics:
            print(diagnostic, file=sys.stderr)


# -- notify ----------------------------------------------------------------
#
# Setup lives in `agent-box config`; what stays here is the hook entry points
# the container calls and explicit host actions.

def notify_command(args: list[str]) -> None:
    if not args:
        die("notify action required; expected test, claude, codex, agy, or freehand")
    action, rest = args[0], args[1:]
    if action == "test":
        if rest:
            die("agent-box notify test takes no arguments")
        from . import runtime
        if runtime.inside_box():
            die("Run agent-box notify test on the host")
        if os.environ.get(notify_module.NOTIFY_OFF_ENV):
            die("Telegram notifications are disabled in this shell")
        config = load_config()
        settings = config.host.notifications
        credentials = notify_module.configured_credentials(settings)
        if credentials is None:
            die("Telegram notifications are not configured; run 'agent-box config'")
        proxy = notify_module.telegram_proxy(config.agents.proxy, os.environ)
        if not notify_module.telegram_send("🧪 <b>agent-box</b>\nTest notification", credentials=credentials, proxy=proxy):
            die("Telegram test failed")
        print("agent-box: test notification sent")
    elif action == "claude":
        if rest:
            die("agent-box notify claude takes no arguments")
        notify_module.notify_claude()
    elif action == "codex-turn":
        from . import remote_control

        if len(rest) != 1:
            die("agent-box notify codex-turn expects SOCKET")
        outcome = remote_control.codex_turn(Path(rest[0]), sys.stdin.buffer.read().decode("utf-8"))
        if outcome is None:
            raise SystemExit(remote_control.TURN_UNCONFIRMED)
        print(outcome)
    elif action == "codex":
        if len(rest) > 1:
            die("agent-box notify codex expects a single hook payload")
        notify_module.notify_codex(rest[0] if rest else sys.stdin.read())
    elif action == "freehand":
        if rest:
            die("agent-box notify freehand takes no arguments")
        notify_module.notify_freehand()
    elif action == "agy":
        if not rest:
            notify_module.notify_agy()
            return
        import argparse
        parser = argparse.ArgumentParser(prog="agent-box notify agy")
        parser.add_argument("--event", required=True, choices=("blocked",))
        parser.add_argument("--kind", required=True, choices=tuple(notify_module.AGY_BLOCKED_NOTICES))
        parser.add_argument("--message")
        notify_module.notify_agy(**vars(parser.parse_args(rest)))
    else:
        die(f"unsupported notify action '{action}'; expected test, claude, codex, agy, or freehand")


# -- config ----------------------------------------------------------------

def _statusline_note(config) -> str:
    """Say so when Claude's status line is somebody else's, not agent-box's.

    Reconciliation never overwrites a status line it does not own, so "on"
    alone could otherwise look like a promise agent-box is not keeping.
    """
    if not config.agents.claude.statusline.enabled:
        return ""
    settings_path = CLAUDE_HOME / "settings.json"
    try:
        settings = read_json(settings_path) if settings_path.is_file() else {}
    except (OSError, ValueError):
        return ""
    if not isinstance(settings, dict) or "statusLine" not in settings:
        return " (installs on the next 'agent-box config apply')"
    if claude_settings.statusline_is_ours(settings):
        return ""
    return " (left alone: another status line is configured)"


def _image_note(config) -> str:
    """Say when the built image no longer matches what is configured."""
    from . import runtime
    try:
        missing, extra = runtime.image_tool_drift(config)
    except Exception:
        return ""
    if missing:
        return f" (image lacks {', '.join(missing)}; builds before next new workspace)"
    if extra:
        return f" (image still has {', '.join(extra)}; builds before next new workspace)"
    return ""


def _browser_note(config) -> str:
    """Host mode also needs Podman when the isolated browser is enabled."""
    if not config.box.browser.enabled:
        return ""
    return " (isolated browser container per session; local Podman required, including --host)"


def _k3s_note(config) -> str:
    if not config.box.k3s.enabled:
        return ""
    return " (shared sidecar cluster per project; host and container sessions)"


def _show_notes(config) -> dict[str, str]:
    """Explanations derived from state, keyed by the dotted path they qualify.

    Only these are written by hand. Every value comes from walking the schema,
    so a new setting appears in ``config show`` without code here; the
    rejected alternative, one print per field, silently lost fields.
    """
    notes = {
        # The status line's two settings print as one row, so the note qualifies the row.
        "agents.claude.statusline": _statusline_note(config),
        "box.tools": _image_note(config),
        "box.browser.enabled": _browser_note(config),
        "box.k3s.enabled": _k3s_note(config),
        "workflow.auto_push": (" (task backups and accepted local base)" if config.workflow.merge_mode == "local"
                               else " (task backups and parent publication after subtask integration)"),
    }
    return notes


def _show_value(value, at) -> str:
    from .usage_config import STORAGE
    if at == STORAGE:
        return "(set)" if value else "(not set)"
    hidden = _hidden(at, value)
    if isinstance(value, bool):
        return "on" if value else "off"
    if isinstance(value, list):
        # A hidden list holds variable names (box.env.forward), never their values.
        from .config import candidate_label
        return ", ".join(candidate_label(item) if isinstance(item, dict) else str(item) for item in value) or "(none)"
    if isinstance(value, dict):
        return ", ".join(f"{key}=<configured>" if hidden else f"{key}={json.dumps(item)}"
                         for key, item in value.items()) or "(none)"
    if hidden:
        return "(set)" if value else "(not set)"
    return str(value) if value != "" else "(not set)"


def _hidden(at, value=None) -> bool:
    from . import config_menu
    # A command line routinely carries a bearer token and a literal env value
    # may be one despite its help; the menu shows both for editing.
    from .usage_config import STORAGE
    return config_menu.secret(at, value) or at[:len(STORAGE)] == STORAGE or at[:2] == ("box", "env")


def _hidden_parent(at) -> bool:
    from . import config_menu
    for depth in range(1, len(at)):
        parent = at[:depth]
        if config_menu.json_field(parent) and _hidden(parent):
            return True
    return False


def _show_rows(data, path=(), tree=None):
    """``(depth, key, value or None for a heading, dotted path)`` in menu order.

    Below a section's first level, a mapping of plain values renders on one
    line, so a model candidate or a tracker connection stays one row.
    """
    from . import config_menu

    def leaf(value, at):
        return not isinstance(value, dict) or config_menu.json_field(at)

    if tree is None:
        tree = data
    model_values = config_menu.menu_model_values(data, path, tree)
    for key in config_menu.menu_keys(data, path, include_storage=True):
        value, at = data[key], (*path, key)
        if leaf(value, at):
            shown = _show_value(model_values[key] if model_values is not None else value, at)
            if model_values is not None and value is None:
                shown += f" [{config_menu.model_source(data, key, model_values[key], path, tree)}]"
            yield len(path), key, shown, at
        elif len(at) > 2 and all(leaf(item, (*at, name)) for name, item in value.items()):
            shown = "; ".join(f"{name} {_show_value(item, (*at, name))}" for name, item in value.items())
            if len(path) == 3 and path[:2] == config_menu.EXTERNAL and key == "agy":
                shown += f" [{config_menu.agy_route_label(data)}]"
            yield len(path), key, shown, at
        else:
            yield len(path), key, None, at
            yield from _show_rows(value, at, tree)


def _rendered_only(data, rendered, path=()):
    """``data`` narrowed to the keys the snapshot carries, level by level.

    A free-keyed value such as ``registry_mirrors`` stays whole: its entries
    are the project's data, not settings, and a snapshot rendered for another
    project would hide them. ``tracker.connections`` is not one, so its
    accounts still narrow to the snapshot's.
    """
    from .config_menu import json_field
    return {key: _rendered_only(value, rendered[key], (*path, key))
            if isinstance(value, dict) and isinstance(rendered[key], dict) and not json_field((*path, key))
            else value for key, value in data.items() if key in rendered}


def _snapshot_sections(source) -> dict:
    """What a runtime snapshot renders; its `launch` key holds this session's flags, not settings."""
    rendered = read_json(Path(source["path"]))
    return {key: value for key, value in rendered.items() if key != "launch"} if isinstance(rendered, dict) else {}


_DESCRIBED_TYPES = {bool: "boolean", int: "integer", float: "number", str: "string", list: "list", dict: "object"}


def _masked(value, at):
    """Whether a secret is set, without the secret."""
    from .usage_config import STORAGE
    if at == STORAGE:
        return "<redacted>" if value else {}
    if _hidden_parent(at):
        return "<redacted>"
    if not _hidden(at, value) or isinstance(value, (bool, list)):
        # A switch is its own value, and a hidden list holds variable names (box.env.forward).
        return value
    if isinstance(value, dict):
        return {key: "<redacted>" for key in value}
    return "<redacted>" if value else ""


def config_description(prefix: str = "") -> dict:
    """Every setting as data for an agent: help, values by layer, project eligibility.

    Help, masking, order and eligibility follow ``agent-box config`` and
    the project loader. External API settings, model IDs and individual model
    settings have separate paths so an API's catalog does not flood its
    settings view. Sections omitted from a snapshot keep help and defaults
    but claim no global value.
    """
    from . import config_menu, personal_config, project_config
    from .config import TRACKER_PROVIDERS, Config, TrackerConnection
    from .launch_options import describe as describe_launch
    from .model_catalog import BUNDLED_MODELS
    source = effective_config_source()
    baseline = effective_config(include_project=False)
    project_file = project_config.effective_path()
    project = project_config.load(project_file)
    defaults = Config().to_dict()
    known = baseline.to_dict()
    # Session flags apply last. Comparing with the same resolution without them
    # attributes a value to the session; loader normalization never does.
    actual = effective_config().to_dict()
    personal, _ = personal_config.current(baseline)
    unlaunched = personal_config.layered(baseline, project, personal).to_dict()
    launch = getattr(baseline, "_launch", {})
    # The editor's baseline: a session's --tracker account is not a global value.
    global_urls = baseline._global_tracker_urls
    connections = known["tracker"]["connections"]
    # A session bound to another URL does not carry the global token, so its presence is unknown here.
    accounts = {
        name: dict(connections[name]) if connections.get(name, {}).get("url") == url
        else {"url": url} for name, url in global_urls.items()}
    known["tracker"]["connections"] = accounts
    resolved = actual
    if source["kind"] == "runtime":
        rendered = _snapshot_sections(source)
        known, resolved = _rendered_only(known, rendered), _rendered_only(actual, rendered)
        # Read from the host's file when this session changed projects, unlike the copy a session starts with.
        personal = personal_config.rendered(personal)
        # A snapshot carries every global URL on its own, but a token only for an account it renders.
        rendered_accounts = rendered.get("tracker", {}).get("connections", {})
        if "tracker" in known:
            known["tracker"]["connections"] = {name: row if name in rendered_accounts else {"url": row["url"]}
                                              for name, row in accounts.items()}
    # As in the menu, a tracker without a global account has an empty row by default.
    for name in TRACKER_PROVIDERS:
        defaults["tracker"]["connections"].setdefault(name, TrackerConnection().to_dict())
        if "tracker" in known and name not in global_urls:
            known["tracker"]["connections"].setdefault(name, TrackerConnection().to_dict())
    defaults["tracker"]["connections"]["jira"]["username"] = ""
    tree = project_config.merge(project_config.merge(project_config.merge(defaults, known), project), personal)
    tree.pop("version")
    tree["tracker"].setdefault("project", "")
    tree["tracker"].setdefault("recursive", False)
    fields = []

    def external_summary(rel, dotted, value):
        if not rel or dotted == prefix:
            return None
        command = f"Run `agent-box config describe {dotted}`"
        if len(rel) == 1 and not prefix:
            return f"{command} for this API's settings."
        if rel[1:2] == ("models",):
            if len(rel) == 2:
                count = len(value)
                return f"{count} {'model' if count == 1 else 'models'}. {command} to list model IDs."
            if len(rel) == 3:
                return f"{command} for this model's settings."
        return None

    def walk(data, at=()):
        model_values = config_menu.menu_model_values(data, at, tree)
        for key in config_menu.menu_keys(data, at, include_storage=True):
            value, full = data[key], (*at, key)
            dotted = ".".join(full)
            leaf = not isinstance(value, dict) or config_menu.json_field(full)
            selected = not prefix or dotted == prefix or dotted.startswith(prefix + ".")
            if selected:
                rel = config_menu.external(full) if not leaf else None
                summary = external_summary(rel, dotted, value)
                if summary and len(rel) == 3:
                    fields.append({"path": dotted, "type": "section", "help": summary})
                    continue
                shown = model_values[key] if model_values is not None else value
                entry = {"path": dotted, "type": _DESCRIBED_TYPES[type(shown)] if leaf else "section",
                         "project_allowed": project_config.project_field(full) is not None,
                         "personal_allowed": personal_config.personal_field(full) is not None}
                if leaf:
                    choices = config_menu.value_choices(full, data, tree, include_model_ids=dotted == prefix)
                    if choices:
                        entry["choices"] = list(choices)
                    if config_menu.candidate_list(full):
                        entry["suggestions"] = {provider: list(models) for provider, models in BUNDLED_MODELS.items()}
                    layers = {layer: _lookup(values, full) for layer, values in
                              (("default", defaults), ("global", known), ("project", project), ("personal", personal))}
                    for layer, found in layers.items():
                        if found is not _MISSING:
                            entry[layer] = _masked(found, full)
                    layered = next((layers[name] for name in ("personal", "project")
                                    if layers[name] is not _MISSING), layers["global"])
                    # Project identity has no Config field: the file sets it, or the session's --project.
                    underlying, effective = _lookup(unlaunched, full), _lookup(actual, full)
                    underlying = layered if underlying is _MISSING else underlying
                    effective = underlying if effective is _MISSING else effective
                    if full == ("tracker", "project") and launch.get("project"):
                        effective = launch["project"]
                    # A --tracker account is bound beneath the project overlay rather than applied as a flag.
                    # Compared in the loader's normalization, which strips strings a project file may pad.
                    bound = (full[:2] == ("tracker", "connections")
                             and underlying != (layered.strip() if isinstance(layered, str) else layered))
                    # Unknowable here: no layer carries it and the session renders no value of its own.
                    if layered is _MISSING and layers["default"] is not _MISSING and _lookup(resolved, full) is _MISSING:
                        entry["source"] = "host-only"
                    elif effective is _MISSING:
                        entry["source"] = "unset"
                    elif effective is None and model_values is not None:
                        entry["effective"] = _masked(shown, full)
                        source = config_menu.model_source(data, key, shown, at, tree)
                        entry["source"] = {"API": "model list", "inherited": "model defaults",
                                           "adjusted": "effort settings", "API limits": "model list limits"}[source]
                    else:
                        entry["effective"] = _masked(effective, full)
                        if effective != underlying or bound:
                            entry["source"] = "session"
                        elif layers["personal"] is not _MISSING:
                            entry["source"] = "personal"
                        elif layers["project"] is not _MISSING:
                            entry["source"] = "project"
                        else:
                            entry["source"] = "default" if layered == layers["default"] else "global"
                entry["help"] = summary or config_menu.help_for(full)
                fields.append(entry)
                if summary:
                    continue
            if not leaf and (selected or prefix.startswith(dotted + ".")):
                walk(value, full)

    walk(tree)
    if not fields:
        raise AgentBoxError(f"no setting {prefix}; start with 'agent-box config describe'")
    result = {"source": source, "project_file": str(project_file)}
    if personal:
        result["personal_file"] = str(personal_config.file_for(personal_config.project_root()))
    if getattr(baseline, "_launch", None):
        result["session_options"] = describe_launch(baseline._launch)
    return {**result, "fields": fields}


def config_describe(prefix: str = "") -> None:
    """One setting per line, so an agent can read a section without paging a dump."""
    description = config_description(prefix)
    fields = description.pop("fields")
    print(json.dumps(description, ensure_ascii=False)[:-1] + ', "fields": [')
    print(",\n".join(json.dumps(field, ensure_ascii=False) for field in fields))
    print("]}")


CONFIG_SET_USAGE = f"expected: {CONFIG_SET}"
CONFIG_PROPOSAL_USAGE = "expected: agent-box config proposal [apply | discard]"


def _setting_path(text: str, baseline: dict | None) -> tuple[str, ...]:
    from . import config_proposal
    path = config_proposal.setting_path(baseline, text) if baseline is not None else tuple(text.split("."))
    if not all(path):
        die(f"config set: invalid setting path {text!r}; start with 'agent-box config describe'")
    return path


def _refuse_personal_edit_in_session() -> None:
    # These settings can grant credentials, so an agent may read them but only the owner writes them.
    if _inside_session():
        die("personal project settings can grant access, so only you can change them: run this in your own "
            "host terminal, outside agent sessions; nothing changed")


def _show_setting_changes(before: dict, after: dict, source: Path, file: Path) -> bool:
    import difflib

    def lines(data):
        shown = project_masked(data)
        return (json.dumps(shown, indent=2, ensure_ascii=False) + "\n").splitlines(keepends=True)

    def project_masked(data, at=()):
        # Literal environment values may be secrets; a changed one still shows as changed below.
        return {key: project_masked(value, (*at, key)) if isinstance(value, dict) and at + (key,) != ("box", "env", "set")
                else _masked(value, (*at, key)) for key, value in data.items()}

    if before == after:
        print(f"No changes: {file}")
        return False
    diff = "".join(difflib.unified_diff(lines(before), lines(after), f"{source} (current)", f"{file} (proposed)"))
    print(diff or "Only hidden values changed: box.env.set\n", end="")
    return True


def config_set(args: list[str]) -> None:
    """``config set`` validates and previews edits from the setup skill.

    JSON preserves types and each scope validates the whole proposed change.
    A global proposal requires a separate host confirmation to take effect.
    """
    from . import personal_config, project_config
    project = personal = global_scope = dry_run = False
    assignments, resets = [], []
    rest = list(args)
    while rest:
        arg = rest.pop(0)
        if arg == "--project":
            project = True
        elif arg == "--personal":
            personal = True
        elif arg == "--global":
            global_scope = True
        elif arg == "--dry-run":
            dry_run = True
        elif arg == "--reset":
            # Taking `--reset --dry-run` as a path would turn a preview into a write.
            if not rest or rest[0].startswith("-"):
                die(CONFIG_SET_USAGE)
            resets.append(rest.pop(0))
        elif "=" in arg and not arg.startswith("-"):
            name, text = arg.split("=", 1)
            try:
                value = json.loads(text)
            except ValueError:
                # The value may be a secret typed into the wrong place; name the setting only.
                die(f'config set: the value for {name} must be JSON, for example true, 5, "text" or ["a"]')
            assignments.append((name, value))
        elif not arg.startswith("-"):
            # `PATH VALUE` is the usual slip; the stray word may be a secret, so it is not quoted back.
            die("config set: give each setting as one PATH=JSON argument, for example "
                "'workflow.language=\"English\"'; a value is never a separate argument")
        else:
            die(CONFIG_SET_USAGE)
    if project + personal + global_scope != 1 or not assignments and not resets:
        die(CONFIG_SET_USAGE)
    baseline = effective_config(include_project=False).to_dict() if global_scope else None
    assignments = [(_setting_path(name, baseline), value) for name, value in assignments]
    resets = [_setting_path(name, baseline) for name in resets]
    paths = [path for path, _ in assignments] + resets
    # A section and a field inside it would make the result depend on argument order.
    if any(a[:len(b)] == b for i, a in enumerate(paths) for j, b in enumerate(paths) if i != j):
        die("config set: each setting path may appear once, and not together with a section containing it")
    if global_scope:
        _propose_global(baseline, assignments, resets, dry_run)
        return
    if personal:
        _refuse_personal_edit_in_session()
        root = personal_config.project_root()
        source = file = personal_config.file_for(root)
        before = personal_config.load(root)
        after = project_config.changed(before, assignments, resets)
        layers = {"baseline": effective_config(include_project=False), "project": project_config.load()}
        personal_config.validate(after, f"{file} (proposed change; file unchanged)", **layers)
        if _show_setting_changes(before, after, source, file) and not dry_run:
            _save_personal(root, before, after, **layers)
        elif dry_run and before != after:
            print("Dry run: nothing written")
        return
    file = project_config.project_path()
    source = project_config.effective_path(file.parent)
    before = project_config.load(source)
    after = project_config.changed(before, assignments, resets)
    # The refusal is about the proposal; the file on disk was not changed and holds no such value.
    baseline = effective_config(include_project=False)
    project_config.validate(after, f"{file} (proposed change; file unchanged)", baseline=baseline)
    if not _show_setting_changes(before, after, source, file):
        return
    if dry_run:
        print("Dry run: nothing written")
        return
    project_config.save(file, after, baseline=baseline)
    print(f"Saved project configuration: {file}")
    if note := session_check_note():
        print(note)


_MISSING = object()


def _lookup(data, path):
    for part in path:
        if not isinstance(data, dict) or part not in data:
            return _MISSING
        data = data[part]
    return data


def _checked_global(baseline: dict, proposal: dict):
    """The configuration a global proposal makes of ``baseline``, or an error naming the setting.

    Credentials, environment policy, installation and shell commands stay
    with the menu. Each value must keep the baseline's type and the menu's
    choices, and the whole result must pass the menu's validation.
    """
    from . import config_menu, config_proposal
    from .config import Config, check_workflow_list
    defaults = Config().to_dict()
    for dotted in [*proposal["set"], *proposal["reset"]]:
        path = config_proposal.setting_path(baseline, dotted)
        current = _lookup(baseline, path)
        rel = config_menu.external(path)
        # A switch can forward a saved secret, and a new endpoint can redirect it.
        if (path == ("version",) or _hidden(path) or _hidden_parent(path)
                or path[0] == "credentials" or path[:2] in {
                    ("agents", "host_env"), ("agents", "proxy"), ("tracker", "enabled"), ("tracker", "connections")}
                # Native Codex options can hold literal headers and commands started with the key in their environment.
                or rel and (rel[1:] == ("enabled",)
                            or len(rel) > 2 and rel[1] in config_menu.EXTERNAL_ENDPOINTS
                            and rel[2] in ("url", "provider_options", "config"))):
            raise AgentBoxError(f"config set --global: {dotted} is a credential, environment, installation or execution "
                                "setting; change it in 'agent-box config'")
        if (current is _MISSING or isinstance(current, dict) and not config_menu.json_field(path)
                or rel and rel[1:2] == ('models',) and rel[3:4] == ('discovered',)):
            raise AgentBoxError(f"config set --global: {dotted} is not a setting; start with 'agent-box config describe'")
        override = config_proposal.model_override(path)
        if dotted in proposal["reset"] and not override and _lookup(defaults, path) is _MISSING:
            raise AgentBoxError(f"config set --global: {dotted} has no built-in value to reset to")
        if dotted in proposal["set"]:
            value = proposal["set"][dotted]
            if override:
                if value is None:
                    continue
                current = config_menu.menu_model_values(_lookup(baseline, path[:-1]), path[:-1], baseline)[path[-1]]
            if type(value) is not type(current) and not {type(value), type(current)} <= {int, float}:
                raise AgentBoxError(f"config set --global: {dotted} has an invalid type")
            if path[0] == "workflow" and isinstance(value, list):
                try:
                    check_workflow_list(path, value)
                except AgentBoxError as exc:
                    raise AgentBoxError(f"config set --global: {exc}") from None
            choices = config_menu.value_choices(path, _lookup(baseline, path[:-1]), baseline)
            if choices and value not in choices:
                raise AgentBoxError(f"config set --global: {dotted} must be one of: {', '.join(map(str, choices))}")
    config = Config.from_dict(config_proposal.applied(baseline, proposal))
    errors = config_menu.validate(config)
    if errors:
        raise AgentBoxError(f"config set --global: {errors[0]}")
    return config


def _change_lines(before: dict, after: dict, proposal: dict) -> list[str]:
    """Only the proposed settings: a whole-file diff of config.json would print its credentials.

    Launch flags, the project and the running box replace values in a session's
    snapshot, so only the host can tell that a proposed value is already saved.
    """
    from . import config_proposal
    source = effective_config_source()
    session = source["kind"] == "runtime"
    known = _rendered_only(before, _snapshot_sections(source)) if session else before
    lines = []
    for dotted in [*proposal["reset"], *proposal["set"]]:
        path = config_proposal.setting_path(before, dotted)
        old, new = _lookup(known, path), _lookup(after, path)
        if session and old == new:
            old = _MISSING
        if old != new:
            previous = "<unknown>" if old is _MISSING else json.dumps(_masked(old, path), ensure_ascii=False)
            lines += [f"- {dotted} = {previous}",
                      f"+ {dotted} = {json.dumps(_masked(new, path), ensure_ascii=False)}"]
    return lines


def _propose_global(baseline, assignments, resets, dry_run: bool) -> None:
    """Record global changes as a proposal; only ``config proposal apply`` on the host saves them.

    A box cannot write config.json, and a host write needs the user's own
    terminal confirmation, so both places propose instead of writing.
    """
    from . import config_proposal
    file = config_proposal.proposal_path()
    proposal = config_proposal.merged(baseline, config_proposal.load(file), assignments, resets)
    config = _checked_global(baseline, proposal)
    lines = _change_lines(baseline, config.to_dict(), proposal)
    if not lines:
        if not dry_run:
            config_proposal.discard(file)
        print("No changes to the global configuration")
        return
    where = ("this session's global snapshot" if effective_config_source()["kind"] == "runtime"
             else "the saved global configuration")
    print(f"Proposed global changes, checked against {where}:")
    print("\n".join(lines))
    if dry_run:
        print("Dry run: nothing written")
        return
    config_proposal.save(file, proposal)
    print(f"Saved global proposal: {file}")
    print("Nothing is applied until 'agent-box config proposal apply' runs on the host and the user confirms.")


def config_proposal_command(args: list[str]) -> None:
    """Show, apply after the user's terminal confirmation, or discard this checkout's global proposal."""
    from . import config_proposal
    if args not in ([], ["apply"], ["discard"]):
        die(CONFIG_PROPOSAL_USAGE)
    file = config_proposal.proposal_path()
    if not file.is_file():
        print(f"No pending global proposal: {file}")
        return
    if args == ["discard"]:
        config_proposal.discard(file)
        print(f"Discarded the global proposal: {file}")
        return
    # Any agent session, in a box or --host, reads a snapshot; consent belongs to the user's own terminal.
    session = _inside_session()
    if args == ["apply"] and session:
        die("config proposal apply runs in your own host terminal, outside agent sessions; nothing changed")
    proposal = config_proposal.load(file)
    # The host rechecks against the saved file: it may have changed since the proposal.
    baseline = (effective_config(include_project=False) if session else load_config()).to_dict()
    try:
        config = _checked_global(baseline, proposal)
    except AgentBoxError as exc:
        die(f"{exc}; nothing changed. The proposal is kept: change it with 'agent-box config set --global' "
            "or remove it with 'agent-box config proposal discard'")
    print(f"Global proposal {file}:")
    print("\n".join(_change_lines(baseline, config.to_dict(), proposal)) or "(no effect on the current global configuration)")
    if args != ["apply"]:
        print("Apply on the host with 'agent-box config proposal apply'; remove with 'agent-box config proposal discard'.")
        return
    if not sys.stdin.isatty():
        die("config proposal apply asks for confirmation in a terminal; nothing changed")
    try:
        answer = input("Save and apply these global changes? [y/N] ")
    except EOFError:
        print("\nNo answer; nothing changed")
        return
    if answer.strip().lower() not in ("y", "yes"):
        config_proposal.discard(file)
        print("Declined: the proposal was discarded and nothing changed")
        return
    save_config(config)
    from . import upgrades
    for line in upgrades.reconcile(force=True):
        print(line)
    config_proposal.discard(file)
    print("Saved and applied the global proposal")


def _inside_session() -> bool:
    """A workspace box or an agent session reading a rendered snapshot."""
    return Path("/run/.containerenv").is_file() or effective_config_source()["kind"] == "runtime"


def config_show() -> None:
    config = effective_config()
    source = effective_config_source()
    print(f"Config source: {source['kind']} ({source['path']})")
    data = config.to_dict()
    data.pop("version")
    if source["kind"] == "runtime":
        print("Rendered container configuration; host-only settings are not included.")
        # Omitted settings would otherwise print as defaults, including
        # host-only switches within rendered sections.
        data = _rendered_only(data, _snapshot_sections(source))
    if getattr(config, "_launch", None):
        from .launch_options import describe
        print(f"Session options: {describe(config._launch)}")
    print()
    notes = _show_notes(config)
    rows = list(_show_rows(data))
    width = max((2 * depth + len(key) for depth, key, value, _ in rows if value is not None), default=0) + 2
    for depth, key, value, at in rows:
        name = "  " * (depth + 1) + key
        note = notes.get(".".join(at), "")
        print(name + note if value is None else name.ljust(width + 2) + value + note)
    from . import runtime
    from .external_config import model_warnings
    for problem in (runtime.k3s_warnings(config) + runtime.browser_warnings(config, config.agents.default)
                    + model_warnings(config)):
        print(f"agent-box: warning: {problem}", file=sys.stderr)


def config_check() -> None:
    """Report notification setup without loading hooks or exposing the bot token."""
    from . import runtime
    if runtime.inside_box():
        if notify_module.event_granted(os.environ):
            print("This session has a Telegram event route. Run agent-box notify test on the host to check delivery.")
        else:
            print("This session has no Telegram event route. Check Host > Notifications on the host.")
        return
    notifications = load_config().host.notifications
    if not notifications.enabled:
        print("Telegram notifications are disabled. Enable Host > Notifications in agent-box config.")
        return
    if not notifications.usable:
        die("Set the Telegram bot token and chat ID under Host > Notifications in agent-box config")
    print("Telegram notifications are configured for outbound delivery through the host service. Run agent-box notify test to check delivery.")
    if notifications.control_user:
        print("Telegram session control is configured. Relaunch eligible sessions and send /help to the bot.")
        print("For local Codex dialogs, trust the agent-box PermissionRequest and PreToolUse hooks with /hooks.")
    elif notifications.telegram_control:
        print("Telegram session control is inactive. Set a numeric chat ID and a positive numeric user ID under Host > Notifications.")
    else:
        print("Telegram session control is off.")
    print("Codex notices require native hooks to be enabled. Open /hooks in Codex and trust the agent-box "
          "UserPromptSubmit and Stop hooks if prompted.")


def _save_personal(root, before: dict, after: dict, **layers) -> None:
    from . import personal_config, upgrades
    first = not personal_config.used()
    personal_config.save(root, after, **layers)
    print(f"Saved your settings for {root}: {personal_config.file_for(root)}. New launches use them.")
    if first or personal_config.shared_switches(before) != personal_config.shared_switches(after):
        # Skills and agent profiles are installed on the host, not at launch; the first settings bring ab-setup.
        for line in upgrades.reconcile(force=True):
            print(line)


def config_personal(*, baseline=None) -> None:
    from . import config_menu, personal_config, project_config
    _refuse_personal_edit_in_session()
    baseline = baseline or load_config()
    project = project_config.load()
    root = personal_config.project_root()
    before = personal_config.load(root)
    result = config_menu.edit(baseline, project=project, personal=before)
    if result is None:
        print("Configuration unchanged.")
        return
    _save_personal(root, before, result.personal, baseline=baseline, project=project)


def config_interactive(project=False, *, baseline=None) -> None:
    if not project and session_snapshot_only():
        die("refusing to edit the saved configuration: this session cannot manage host settings here; "
            "run 'agent-box config' on the host")
    from . import config_menu
    from . import project_config
    if project:
        path = project_config.project_path()
        from_session = baseline is None
        baseline = baseline or effective_config(include_project=False)
        result = config_menu.edit(baseline, project=project_config.load(project_config.effective_path(path.parent)))
    else:
        result = config_menu.edit(load_config())
    if result is None:
        print("Configuration unchanged.")
        return
    if result.open_personal:
        config_personal(baseline=load_config())
        return
    if result.open_project:
        config_interactive(project=True, baseline=load_config())
        return
    if project:
        project_config.save(path, result.project, baseline=baseline)
        print(f"Saved project configuration: {path}")
        # The host menu passes the saved settings, even inside a session.
        if from_session and (note := session_check_note()):
            print(note)
        return
    config = result.config
    save_config(config)
    from . import upgrades
    for line in upgrades.reconcile(force=True, from_host_menu=True):
        print(line)
    config_show()


def config_apply() -> None:
    """``agent-box config apply``: apply the saved file, asking nothing.

    Run it after editing config.json by hand or to retry application. The
    interactive menu also applies saved settings, including Antigravity changes
    explicitly saved from a host session. Installer upgrades refresh configured
    integrations on the next host launch.

    Inside a workspace box the saved file is not mounted, so the command
    applies what the rendered session snapshot describes -- the shipped
    skills and the configured agent profiles -- and leaves the host-only
    sections alone; see :func:`agent_box.runtime.apply_config`.
    """
    from . import runtime, upgrades
    session = session_snapshot_only()
    rendered = bool(os.environ.get("AGENT_BOX_RUNTIME_CONFIG"))
    if session and not rendered:
        die("config apply requires a rendered session configuration inside a workspace box. "
            "Run agent-box config apply from a host terminal outside agent-box")
    config = effective_config() if session else load_config()
    if session:
        print(f"agent-box: applying the rendered session configuration "
              f"{effective_config_source()['path']}: skills and profiles. "
              "Host-only integrations are untouched")
    if rendered:
        print("agent-box: skipping Antigravity settings and Funes setup in this session. "
              "Run agent-box config apply from a host terminal outside agent-box")
    report = runtime.apply_config(config, session=True) if session else upgrades.reconcile(force=True)
    for line in report or ([] if rendered else ["configuration applied"]):
        print(f"agent-box: {line}")
    from .external_config import model_warnings
    for problem in (runtime.tracker_warnings(config) + runtime.audio_warnings(config)
                    + runtime.k3s_warnings(config) + model_warnings(config)):
        print(f"agent-box: warning: {problem}", file=sys.stderr)


def config_command(args: list[str]) -> None:
    if not args:
        config_interactive()
    elif args == ["--project"]:
        config_interactive(project=True)
    elif args == ["--personal"]:
        config_personal()
    elif args == ["show"]:
        config_show()
    elif args[:1] == ["describe"] and len(args) <= 2:
        config_describe(*args[1:])
    elif args[:1] == ["set"]:
        config_set(args[1:])
    elif args[:1] == ["proposal"]:
        config_proposal_command(args[1:])
    elif args == ["check"]:
        config_check()
    elif args == ["check", "mcode"]:
        from . import mcode_bridge
        directory, problems = mcode_bridge.check_profile()
        if source := mcode_bridge.shared_skills():
            print(f"MiniMax: agent-box shares {source}. MiniMax can also load ~/.agents/skills "
                  "through skills.external.sources.user-agents.enabled in config.yaml.")
        if problems:
            die("\n".join(problems))
        print(f"MiniMax: no hook or browser registration conflicts in {directory}")
    elif args == ["check", "agy"]:
        from . import agy_settings
        directory, warnings, errors = agy_settings.check_profile()
        for warning in warnings:
            print(f"agent-box: {warning}", file=sys.stderr)
        if errors:
            die("\n".join(errors))
        print(f"Antigravity: no blocking settings or registration conflicts in {directory}")
    elif args == ["apply"]:
        config_apply()
    else:
        die("expected: agent-box config [--project|--personal|show|describe [PATH]|set --project|--personal|--global ...|proposal|check|apply]")


# -- completion --------------------------------------------------------

def completion_command(args: list[str]) -> None:
    from . import completion
    asks_help = args[-1:] in (["-h"], ["--help"])
    if not args or asks_help and (len(args) == 1 or len(args) == 2 and args[0] in completion.SHELLS):
        print(completion.HELP)
    elif len(args) == 1 and args[0] in completion.SHELLS:
        print(completion.script(args[0]), end="")
    else:
        die("expected: agent-box completion bash|zsh; see agent-box completion --help")


# -- selftest ----------------------------------------------------------

def selftest() -> None:
    from .selftest import run_selftest
    n = run_selftest()
    print(f"agent-box: {n} self-tests passed")


# -- main ----------------------------------------------------------------

NON_RUNTIME = {
    "usage", "statusline", "notify", "config", "selftest", "version", "help", "-h", "--help",
    "build", "update", "rebuild", "tracker", "workflow", "text", "attach", "stop", "uninstall",
    "completion", "links", "workspaces", "funes",
}


def unknown_command(args: list[str], known, launch: str) -> str:
    """Why ``args`` cannot start: an empty string when its first word is known or an option.

    A word that names no command used to reach the default agent as its prompt,
    so a typo started a paid session with the typo as the request. Prompts now
    need the agent named, and only options still reach the default agent.
    """
    if not args or args[0].startswith("-") or args[0] in known:
        return ""
    import difflib
    close = difflib.get_close_matches(args[0], sorted(known), n=1)
    hint = f"; did you mean '{close[0]}'?" if close else ""
    names = "|".join(agent for agent in LAUNCH_AGENTS if agent in known and agent not in {"agy", "freehand"})
    examples = [f"{launch} {names} PROMPT"] if names else []
    for agent in ("agy", "freehand"):
        if agent in known:
            examples.append(f"{launch} {agent} --print PROMPT")
    return (f"unknown command '{args[0]}'{hint}\n"
            f"A prompt needs the agent named: {' or '.join(examples)}; see agent-box help")


def _agent_and_rest(args: list[str]) -> tuple[str | None, list[str]]:
    """An explicit agent name, or None so the launch resolves the default agent."""
    return (args[0], args[1:]) if args and args[0] in LAUNCH_AGENTS else (None, args)


def _read_only_launch(args):
    from . import agy, freehand, runtime

    agent, rest = _agent_and_rest(args)
    if agent is None:
        if not rest or not rest[0].startswith("-"):
            return False
        agent = effective_config().agents.default
    if agent == "freehand":
        return freehand.invocation(rest).read_only
    if agent == "agy":
        return agy.invocation(rest).read_only
    return runtime.information_invocation(agent, rest)


def version_command(args: list[str]) -> None:
    if args:
        die("agent-box version takes no arguments; name the agent to ask for its version: agent-box codex --version")
    from .runtime_bundle import package_version
    print(package_version(Path(__file__).parent) or "unknown")


@herdr.host_publisher
def main() -> None:
    # Before configuration loads: help must work in a broken project and never start anything.
    if text := command_help(sys.argv[1:]):
        print(text)
        return
    # Any other leading option reaches the default agent, so "-v" would start a box to
    # ask that agent, and Codex refuses it.
    if sys.argv[1:2] in (["version"], ["--version"], ["-v"], ["-V"]):
        version_command(sys.argv[2:])
        return
    if sys.argv[1:2] in (["_agy-start"], ["_agy-watch"]):
        from . import agy_bridge
        if sys.argv[1] == "_agy-start" and len(sys.argv) >= 4:
            agy_bridge.start(sys.argv[2], sys.argv[3:])
        elif sys.argv[1:] == ["_agy-watch"]:
            agy_bridge.watch()
        else:
            die("Invalid Antigravity integration arguments")
        return
    if sys.argv[1:2] in (["_mcode-start"], ["_mcode-watch"]):
        from . import mcode_bridge
        if sys.argv[1] == "_mcode-start" and len(sys.argv) >= 4:
            mcode_bridge.start(sys.argv[2], sys.argv[3:])
        elif sys.argv[1:] == ["_mcode-watch"]:
            mcode_bridge.watch()
        else:
            die("Invalid MiniMax integration arguments")
        return
    if sys.argv[1:2] in (["_herdr-restore"], ["_herdr-identity"], ["_herdr-pane"], ["_herdr-watch"],
                         ["_herdr-collect"], ["_herdr-start"], ["_herdr-provider"], ["_herdr-policy"], ["_herdr-process"], ["_herdr-record"]):
        from . import herdr_pane, runtime
        try:
            if sys.argv[1] == "_herdr-process" and len(sys.argv) == 3 and runtime.inside_box():
                print("gone" if herdr.process_gone(sys.argv[2]) else "unconfirmed")
                return
            if sys.argv[1] == "_herdr-record" and len(sys.argv) >= 4:
                if sys.argv[2] == "--host-scope" and len(sys.argv) >= 6:
                    raise SystemExit(herdr_pane.record(sys.argv[4], sys.argv[5:], scope=sys.argv[3]))
                raise SystemExit(herdr_pane.record(sys.argv[2], sys.argv[3:]))
            if sys.argv[1] == "_herdr-collect" and len(sys.argv) == 5 and runtime.inside_box():
                from .herdr_identity import collect
                environment = os.environ | herdr.read_environment(sys.stdin.buffer)
                route_names = herdr.read_environment(sys.stdin.buffer)
                collect(*sys.argv[2:5], environment, route_names)
                return
            if sys.argv[1:3] == ["_herdr-policy", "mcode"] and len(sys.argv) in (3, 4):
                from .mcode_account import recovery_policy
                session = sys.argv[3] if len(sys.argv) == 4 else None
                print(recovery_policy(Path.cwd(), os.environ | herdr.read_environment(sys.stdin.buffer), session) or "")
                return
            if sys.argv[1] == "_herdr-policy" and sys.argv[2:] in (
                    ["claude"], ["codex"], ["codex", "confirmed"], ["agy"], ["agy", "confirmed"]):
                print(herdr.provider_settings(sys.argv[2], Path.cwd(), os.environ | herdr.read_environment(sys.stdin.buffer), confirmed=len(sys.argv) == 4) or "")
                return
            if sys.argv[1] == "_herdr-start" and len(sys.argv) >= 5 and runtime.inside_box():
                from .herdr_identity import start_provider
                start_provider(sys.argv[2], sys.argv[3], sys.argv[4:])
                return
            if sys.argv[1] == "_herdr-provider" and len(sys.argv) >= 3:
                herdr_pane.exec_provider(sys.argv[2:])
                return
            if sys.argv[1] == "_herdr-watch" and len(sys.argv) == 3:
                key = sys.argv[2]
                herdr.watch_exit(key)
                return
            if sys.argv[1:] == ["_herdr-identity"]:
                herdr.identity_hook()
                return
            if sys.argv[1] == "_herdr-restore" and len(sys.argv) == 3:
                raise SystemExit(herdr.restore(sys.argv[2]))
            if sys.argv[1] == "_herdr-pane" and len(sys.argv) >= 4:
                raise SystemExit(herdr_pane.run(sys.argv[2], sys.argv[3:]))
            die("Invalid Herdr launcher arguments")
        except (AgentBoxError, OSError, ValueError) as exc:
            die(str(exc))
    if sys.argv[1:2] in (["_usage_refresh"], ["_usage_snapshot"]):
        from . import usage_refresh
        if sys.argv[1] == "_usage_snapshot":
            usage_refresh.snapshot_command()
        else:
            usage_refresh.main(*sys.argv[2:])
        return
    if sys.argv[1:] == ["_funes-refresh"]:
        from . import funes
        funes.refresh()
        return
    if sys.argv[1:2] == ["_browser"]:
        from . import browser
        raise SystemExit(browser.main(sys.argv[2:]))
    if sys.argv[1:2] == ["_external"]:
        from . import external_launch
        try:
            raise SystemExit(external_launch.main(sys.argv[2:]))
        except (AgentBoxError, OSError) as exc:
            die(str(exc))
    if sys.argv[1:2] == ["_session"]:
        from . import remote_control
        try:
            raise SystemExit(remote_control.main(sys.argv[2:]))
        except (AgentBoxError, OSError) as exc:
            die(str(exc))
    if sys.argv[1:2] == ["_complete"]:
        # Before the project configuration loads: a broken .agent-box.json must not break Tab.
        from . import completion
        completion.main(sys.argv[2:])
        return
    if sys.argv[1:2] == ["notify"] and sys.argv[2:3] in (["agy"], ["claude"], ["codex"], ["codex-turn"], ["freehand"]):
        # Native hooks use their payload and rendered credentials even in a project with broken configuration.
        notify_command(sys.argv[2:])
        return
    from . import launch_options
    try:
        options, args = launch_options.parse(sys.argv[1:])
    except AgentBoxError as exc:
        die(str(exc))
    if args[:1] in (["tracker"], ["workflow"]):
        # A host session checks the invoking checkout before either command starts.
        from .repo_binding import one_command
        with one_command():
            return _run_command(options, args)
    return _run_command(options, args)


def _run_command(options, args) -> None:
    from . import launch_options, mcode, personal_config
    try:
        personal_config.leave_session()
        mcode.restore_account(os.environ)
        if args[:2] == ["workflow", "sync"]:
            from .provider_runner import require_sync_coordinator
            require_sync_coordinator()
        # A redraw has its own Git budget and reads usage settings without project overrides.
        # A version query works in a broken project. Live attach uses its admitted policy.
        # Tracker and workflow commands follow Git to another checkout and check that one's settings themselves.
        # Help and shell startup files must not depend on the project either.
        asks_help = args[:1] in (["help"], ["-h"], ["--help"]) or (
            args[:1] and args[0] in NON_RUNTIME and bool({"-h", "--help"}.intersection(args[1:])))
        if not asks_help and args[:1] not in (["attach"], ["statusline"], ["version"], ["tracker"], ["workflow"],
                                              ["completion"]):
            from . import project_config
            project_config.load()
    except AgentBoxError as exc:
        die(str(exc))
    from .paths import PACKAGE_ROOT
    script_dir = PACKAGE_ROOT
    try:
        from .completion import COMMANDS, HIDDEN
        refused = unknown_command(args, COMMANDS.keys() | HIDDEN, "agent-box")
        if refused:
            die(refused)
        given = options.given()
        if args and args[0] in NON_RUNTIME:
            allowed = {"host", "workspace"} if args[0] in {"attach", "stop"} else set()
            refused = [option for option in given if option.name not in allowed]
            if refused:
                die(f"{launch_options.spelling(refused[0])} is not valid before {args[0]}; "
                    + ("it accepts only --host and --workspace" if allowed else "it applies only when starting an agent"))
        if options.host:
            refused = [option for option in given if option.container]
            if refused:
                die(f"{launch_options.spelling(refused[0])} needs a container; it does not apply with --host")
        if args and args[0] == "usage":
            usage_command(args[1:]); return
        if args and args[0] == "statusline":
            statusline_command(args[1:]); return
        if args and args[0] == "notify":
            notify_command(args[1:]); return
        if args and args[0] == "links":
            from . import links
            raise SystemExit(links.main(args[1:]))
        if args and args[0] == "funes":
            from . import funes
            raise SystemExit(funes.main(args[1:]))
        if args and args[0] == "config":
            config_command(args[1:]); return
        if args and args[0] == "completion":
            completion_command(args[1:]); return
        if args and args[0] == "selftest":
            if len(args) != 1: die("agent-box selftest takes no arguments")
            selftest(); return
        if args and args[0] in {"help", "-h", "--help"}:
            usage_text(); return
        if args and args[0] == "version":  # after "--"
            version_command(args[1:]); return
        if args and args[0] in {"build", "update", "rebuild"}:
            if len(args) != 1: die(f"agent-box {args[0]} takes no arguments")
            from . import host_podman, runtime
            host_podman.require()
            command = args[0]
            raise SystemExit(runtime.build_image(script_dir, command != "build", command == "rebuild"))
        if args and args[0] == "tracker":
            from .tracker import cli as tracker_cli
            raise SystemExit(tracker_cli.main(args[1:]))
        if args and args[0] == "workflow":
            from . import workflow
            raise SystemExit(workflow.main(args[1:]))
        if args and args[0] == "text":
            from . import text_delivery
            raise SystemExit(text_delivery.main(args[1:]))
        if args and args[0] == "uninstall":
            from . import runtime
            raise SystemExit(runtime.uninstall_main(args[1:]))
        if args and args[0] == "workspaces":
            from . import workspaces
            raise SystemExit(workspaces.main(args[1:]))
        if args and args[0] in {"attach", "stop"}:
            from . import runtime
            if options.host:
                raise SystemExit(runtime.host_session_main(args[1:], stop=args[0] == "stop",
                                                           workspace_root=options.workspace))
            if args[0] == "attach":
                raise SystemExit(runtime.attach_main(args[1:], options.workspace))
            raise SystemExit(runtime.stop_main(args[1:], options.workspace))
        if args and args[0] == "ext":
            if len(args) < 2:
                die(f"usage: agent-box [--host] ext NAME [{'|'.join(EXTERNAL_AGENTS)}] [CLI args]")
            from .external_config import valid_name
            name, rest = args[1], args[2:]
            if not valid_name(name):
                die("External launch requires a valid provider name")
            if rest and rest[0] in {"shell", "doctor"}:
                die(f"ext runs {' or '.join(EXTERNAL_AGENTS)}; {rest[0]} does not use an API provider")
            if rest == ["freehand", "models"]:
                from .external_launch import connection
                spec, _ = connection(effective_config(include_project=False), name, "freehand")
                for model in spec.models:
                    print(model)
                return
            refused = unknown_command(rest, EXTERNAL_AGENTS, f"agent-box ext {name}")
            if refused:
                die(refused)
            api_provider, args = name, rest
        else:
            api_provider = ""
        if options.host and args and args[0] in {"shell", "doctor"}:
            die("--host runs an agent CLI; shell/doctor are container-only")
        from . import runtime, upgrades
        refresh = None if args[:1] == ["doctor"] or _read_only_launch(args) else upgrades.before_launch
        if options.host:
            raise SystemExit(runtime.host_main(*_agent_and_rest(args), options, api_provider=api_provider,
                                               before_launch=refresh))
        runtime.runtime_main(args, script_dir, options, api_provider=api_provider, before_launch=refresh)
    except AgentBoxError as exc:
        die(str(exc))
    except (KeyboardInterrupt, EOFError):
        raise SystemExit(130)
