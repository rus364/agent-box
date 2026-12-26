"""The small project subset of Config; credentials and host policy stay global."""
from __future__ import annotations

import copy
import json
from pathlib import Path

from . import migrations
from .config import Config, MODEL_ENTRY, TRACKER_PROVIDERS, TrackerConfig, TrackerConnection, candidate_list
from .errors import AgentBoxError
from .external_config import plain_copy
from .repo_binding import BINDING_FILE, direct_git_environment, launch_root, server_identity


def _fields(value, parts=()):
    if isinstance(value, dict) and parts != ("k3s", "registry_mirrors"):
        return {key: _fields(item, (*parts, key)) for key, item in value.items()}
    # A candidate list holds objects; a one-element list carries the entry's own rule.
    if candidate_list(parts):
        return [MODEL_ENTRY]
    if parts == ("k3s", "registry_mirrors"):
        return dict  # registry names are the user's own; K3sConfig.validate checks entries
    return type(value)


PROJECT_FIELDS = {
    "workflow": {key: _fields(value, ("workflow", key)) for key, value in Config().workflow.to_dict().items()
                 # Only the host can grant access, set delivery limits or manage subscriptions.
                 if key not in {"enabled", "delegation_grant", "text_max_bytes", "text_retention_days",
                                "reserve_percent", "balance"}},
    "box": {"tools": _fields(Config().box.tools.to_dict()), "browser": _fields(Config().box.browser.to_dict()), "k3s": _fields(Config().box.k3s.to_dict(), ("k3s",)),
            "podman": _fields(Config().box.podman.to_dict()), "persistent_cache": bool,
            "network": {"ports": list}},
    "tracker": {"provider": str, "project": str, "recursive": bool,
                "connections": {provider: {"url": str} for provider in TRACKER_PROVIDERS}},
}
# The same final reviewer applies when a repository substitutes its ordinary list.
for _key in ("final_review", "final_reviewer"):
    del PROJECT_FIELDS["workflow"]["review"][_key]
CREDENTIAL_FIELDS = {("host", "notifications", "telegram_token"), ("credentials", "github", "token"),
                     *(("tracker", "connections", provider, "token") for provider in TRACKER_PROVIDERS)}


def field_rule(rule, path):
    for part in path:
        if not isinstance(rule, dict) or part not in rule:
            return None
        rule = rule[part]
    return rule


def project_field(path):
    return field_rule(PROJECT_FIELDS, path)


def check_fields(value, rule, where, kind, parts=()):
    """Refuse unknown fields and wrong types in one sparse layer."""
    dotted = '.'.join(parts) or '<root>'
    if isinstance(rule, list):
        if not isinstance(value, list):
            raise AgentBoxError(f"{where}: {dotted} must be a list")
        for index, item in enumerate(value):
            check_fields(item, rule[0], where, kind, (*parts, str(index)))
    elif isinstance(rule, dict):
        if not isinstance(value, dict):
            raise AgentBoxError(f"{where}: {dotted} must be an object")
        for key, item in value.items():
            if key not in rule:
                raise AgentBoxError(f"{where}: {'.'.join((*parts, key))} is not {kind}")
            check_fields(item, rule[key], where, kind, (*parts, key))
    elif type(value) is not rule and not (rule in (int, float) and type(value) in (int, float)):
        raise AgentBoxError(f"{where}: {dotted} has an invalid type")
    elif parts and parts[-1] == 'effort' and not value:
        raise AgentBoxError(f"{where}: {dotted} must be nonempty")
    elif rule is list and any(not isinstance(item, str) for item in value):
        raise AgentBoxError(f"{where}: {dotted} must contain strings")


def merge(base, overrides):
    result = plain_copy(base)
    for key, value in overrides.items():
        result[key] = merge(result.get(key, {}), value) if isinstance(value, dict) else plain_copy(value)
    return result


def changed(data, assignments=(), resets=()):
    """A copy of project overrides with ``resets`` removed and ``assignments`` set.

    A reset is the menu's Reset to default: the path inherits again, and
    sections it empties disappear. Nothing is checked here; the whole result
    goes through ``validate``, so a change cannot pass a rule the file fails.
    """
    result = copy.deepcopy(data)
    for path in resets:
        chain, target = [], result
        for part in path[:-1]:
            if not isinstance(target.get(part), dict):
                break
            chain.append((target, part))
            target = target[part]
        else:
            target.pop(path[-1], None)
            for parent, part in reversed(chain):
                if parent[part]:
                    break
                del parent[part]
    for path, value in assignments:
        target = result
        for part in path[:-1]:
            if not isinstance(target.get(part), dict):
                target[part] = {}
            target = target[part]
        target[path[-1]] = copy.deepcopy(value)
    return result


def check_tracker_server(account_url, project_url):
    if account_url and project_url and server_identity(account_url) != server_identity(project_url):
        raise AgentBoxError("Repository binding targets a different tracker server; pass --tracker or update the project binding")


def validate(data, path, *, baseline=None):
    if not isinstance(data, dict):
        raise AgentBoxError(f"Invalid project configuration: {path}: expected a JSON object")
    data = migrations.PROJECT_CONFIG.prepare({"version": migrations.PROJECT_CONFIG.version, **data})
    data.pop("version")
    def credentials(value, parts=()):
        if not isinstance(value, dict):
            return
        for key, item in value.items():
            full = (*parts, key)
            if full == ("agents", "external_apis") or full in CREDENTIAL_FIELDS or (len(full) == 4 and full[:2] == ("tracker", "connections") and full[-1] == "token"):
                raise AgentBoxError(f"PROJECT_CREDENTIALS_FORBIDDEN: {path}: {'.'.join(full)}; stop, notify the user, and do not commit this file")
            credentials(item, full)

    credentials(data)
    check_fields(data, PROJECT_FIELDS, f"Invalid project configuration: {path}", "a project field")
    from . import networking
    import ipaddress
    for section in ("network", "k3s"):
        for value in data.get("box", {}).get(section, {}).get("ports", []):
            try:
                port = networking.parse_port(value)
            except ValueError as exc:
                raise AgentBoxError(f"box.{section}.ports: {exc}") from None
            if not ipaddress.ip_address(port.address).is_loopback:
                raise AgentBoxError(f"box.{section}.ports: non-loopback bindings are global/CLI only")
    tracker = data.get('tracker', {})
    if tracker.get('provider') and tracker['provider'] not in TRACKER_PROVIDERS:
        raise AgentBoxError(f"Invalid project configuration: {path}: tracker.provider is unsupported")
    if 'project' in tracker and not tracker['project']:
        raise AgentBoxError(f"Invalid project configuration: {path}: tracker.project must be nonempty")
    for provider, connection in tracker.get('connections', {}).items():
        if 'url' in connection:
            try:
                server_identity(connection['url'])
            except AgentBoxError:
                raise AgentBoxError(f"Invalid project configuration: {path}: tracker.connections.{provider}.url must be an HTTP(S) URL without credentials, query, or fragment") from None
    workflow = data.get("workflow", {})
    for key in ("merge_mode",):
        if key in workflow and not workflow[key]:
            raise AgentBoxError(f"Invalid project configuration: {path}: workflow.{key} must be nonempty")
    # A checked-in file must remain readable on another host, including for repair.
    # Check conflicts with the current host or session only when editing.
    merged = Config.from_dict(merge((baseline or Config()).to_dict(), data))
    errors = merged.workflow.validate(merged.agents.external_apis) + merged.box.validate()
    if baseline is not None and not errors:
        from .external_config import validate_candidates
        from .kubeconfigs import validate as check_kubeconfigs
        errors = validate_candidates(merged)
        check_kubeconfigs(merged)
        if merged.tracker.enabled:
            provider = merged.tracker.provider
            # A temporary --tracker account is not the host's saved server.
            account = baseline.tracker
            if hasattr(baseline, "_global_tracker_urls"):
                url = baseline._global_tracker_urls.get(provider, "")
                account = TrackerConfig(connections={provider: TrackerConnection(url)})
            url = account.connection(provider).url  # the address a launch resolves for an omitted URL
            check_tracker_server(url, tracker.get("connections", {}).get(provider, {}).get("url"))
    if errors:
        raise AgentBoxError(f"Invalid project configuration: {path}: {errors[0]}")


def project_path(cwd=None):
    """The same checkout as the owner's personal settings, whatever Git variables were inherited."""
    return launch_root(Path.cwd() if cwd is None else cwd) / BINDING_FILE


def effective_path(root=None):
    """A managed worktree can start from a commit older than repository setup."""
    path = project_path() if root is None else root / BINDING_FILE
    if path.exists() or path.is_symlink():
        return path
    from .workflow_state import managed_main_checkout

    main = managed_main_checkout(path.parent, environ=direct_git_environment())
    return main / BINDING_FILE if main is not None else path


def _unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("Duplicate project field")
        result[key] = value
    return result


def load(path=None):
    path = effective_path() if path is None else Path(path)
    if path.is_symlink():
        raise AgentBoxError(f"Refusing symlink: {path}")
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text(), object_pairs_hook=_unique_object)
    except (OSError, ValueError):
        raise AgentBoxError(f"Invalid project configuration: {path}: cannot read JSON object") from None
    data = migrations.PROJECT_CONFIG.prepare(data)
    validate(data, path)
    data.pop("version")
    return data


def save(path, data, *, baseline=None):
    from .config import effective_config
    if path.is_symlink():
        raise AgentBoxError(f"Refusing symlink: {path}")
    validate(data, path, baseline=baseline or effective_config(include_project=False))
    migrations.write(path, data, migrations.PROJECT_CONFIG,
                     mode=path.stat().st_mode & 0o777 if path.exists() else 0o644)


def apply(config, data):
    result = Config.from_dict(merge(config.to_dict(), data))
    # Preserve the selected account's address before overlaying project identity.
    result._project_base = getattr(config, '_project_base', config)
    if hasattr(config, "_session_container"):
        result._session_container = config._session_container
    review = data.get("workflow", {}).get("review", {})
    # An explicit list is still an override when its values equal the saved list.
    review_lists = {f"workflow.review.tiers.{tier}" for tier in review.get("tiers", ())}
    if "models" in review:
        review_lists.add("workflow.review.models")
    result._project_review_lists = frozenset(review_lists)
    errors = result.workflow.validate(result.agents.external_apis)
    if errors:
        raise AgentBoxError(errors[0])
    return result
