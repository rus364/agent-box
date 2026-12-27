"""Reconcile agent-box entries in the native Antigravity profile."""

from contextlib import contextmanager
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import stat

from . import agy, claude_settings, funes, paths
from .atomicio import (UnpublishedChange, atomic_write_json, json_bytes, parse_shared_json, read_shared_file, retire_shared_file,
                       write_shared_json, write_shared_text)
from .errors import AgentBoxError
from .mounts import verify_mounted_object

NOTIFY_KEY = "agent-box-notify"
TURN_KEY = "agent-box-turn-start"
HERDR_KEY = "agent-box-herdr"
NOTIFY_HOOK = {"enabled": True, "Stop": [{"type": "command", "command": "exec agent-box notify agy"}]}
# Keep separate ownership so adding a start hook never claims or rewrites a user's Stop group.
TURN_HOOK = {"enabled": True, "PreInvocation": NOTIFY_HOOK["Stop"]}
_STATUSLINE_COMMAND = {"type": "command", "command": claude_settings.STATUSLINE_COMMAND}
_STATUSLINE = {**_STATUSLINE_COMMAND, "enabled": True, "stack_with_default": True}
_HIDDEN_STATUSLINE = {**_STATUSLINE, "enabled": False}
_NATIVE_EMPTY_STATUSLINES = {
    f"statusLine:empty-command:{enabled}": {"type": "", "command": "", "enabled": enabled}
    for enabled in (True, False)
}
_STATUSLINE_KEY = "statusLine"
# Keep only the original empty shape in the two-phase record. These labels
# are distinct from generated permission rules and absolute skill paths.
_EMPTY_PERMISSIONS = "permissions:{}"
_EMPTY_ALLOW = "permissions.allow:[]"
_EMPTY_STATUSLINE = "statusLine:{}"
_NULL_STATUSLINE = "statusLine:null"
_EMPTY_ENTRIES = "entries:[]"
_PERMISSION_SLOTS = (_EMPTY_PERMISSIONS, _EMPTY_ALLOW)
_STATUSLINE_SLOTS = (_STATUSLINE_KEY, _EMPTY_STATUSLINE, _NULL_STATUSLINE, *_NATIVE_EMPTY_STATUSLINES)
_SETTINGS_SLOTS = {*_PERMISSION_SLOTS, *_STATUSLINE_SLOTS}
WORKSPACE_SETUP = ".agent-box-workspace-setup"
_WORKFLOW_FILE_RULES = ("read_file(", "write_file(")
_SANDBOX_PATH_HINT = "Use only ASCII letters, digits, spaces and ._-/ and avoid .git path components."


def _literal_sandbox_path(path):
    return (path.anchor == "/" and len(path.parts) >= 3 and ".." not in path.parts and ".git" not in path.parts
            and re.fullmatch(r"/[\w./ -]+", str(path), flags=re.ASCII) is not None)


def _sandbox_state():
    state = paths.WORKFLOW_STATE
    personal = paths.agy_workflow_excluded_paths()
    broad = (paths.HOST_HOME, paths.XDG_DATA_HOME, paths.XDG_CACHE_HOME, paths.XDG_STATE_HOME,
             paths.STATE_ROOT, paths.CONTAINER_WORKFLOW_STATE.parent)
    invalid = (f"Unsafe Antigravity workflow directory {state!s}. Choose a dedicated, unlinked "
               "AGENT_BOX_WORKFLOW_STATE outside personal configuration")
    try:
        resolved = state.resolve()
    except (OSError, RuntimeError) as exc:
        raise AgentBoxError(f"{invalid} ({exc})") from exc
    if (not _literal_sandbox_path(state) or resolved != state
            or any(state.is_relative_to(path) or path.is_relative_to(state) for path in personal)
            or any(path.is_relative_to(state) for path in broad)
            or state.parent == paths.HOST_HOME):
        raise AgentBoxError(invalid)
    try:
        info = state.stat()
    except FileNotFoundError:
        pass
    else:
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o022:
            raise AgentBoxError(f"Unsafe Antigravity workflow directory {state!s}. Use a directory "
                                "owned and writable only by you")
    return state


def _box_sandbox_state(box):
    # Inspect records the box's bind even when the host path at the same
    # destination means something else or is a symlink.
    destination = paths.CONTAINER_WORKFLOW_STATE
    if not _literal_sandbox_path(destination):
        raise AgentBoxError(f"Unsafe Antigravity workflow destination {destination}")
    box = box or {}
    unverified = f"Cannot verify a writable Antigravity workflow bind from {paths.WORKFLOW_STATE} to {destination}"
    retry = "Stop and relaunch the box with the intended workflow directory"
    overlapping = []
    for mount in box.get("Mounts", []):
        target = Path(os.path.normpath(mount["Destination"]))
        if target.is_relative_to(destination) or destination.is_relative_to(target):
            overlapping.append(mount)
    if len(overlapping) == 1:
        mount = overlapping[0]
        if (mount.get("Type") == "bind" and mount.get("Destination") == str(destination)
                and mount.get("RW") is True and mount.get("Source") == str(paths.WORKFLOW_STATE)):
            try:
                source = _sandbox_state()
                if source.is_dir() and os.access(source, os.W_OK | os.X_OK):
                    verify_mounted_object(box, source, destination)
                    return destination
            except (OSError, ValueError) as exc:
                raise AgentBoxError(f"{unverified} ({exc}). {retry}") from exc
    raise AgentBoxError(f"{unverified}. {retry}")


def workflow_permission_rules(*, container=False, workflow_box=None, report=None):
    if container:
        try:
            state = _box_sandbox_state(workflow_box)
        except (AgentBoxError, OSError, RuntimeError, KeyError, TypeError, ValueError) as exc:
            if report is not None:
                report.append(f"Antigravity workflow file permissions omitted: {exc}")
            state = None
    else:
        state = _sandbox_state()
    # Global locks and atomic updates of balance.json need the workflow root.
    file_rules = (f"read_file({state})", f"write_file({state})") if state is not None else ()
    return (
        "command(agent-box tracker)", "command(agent-box workflow)",
        *file_rules,
        *(f"command(git {operation})" for operation in (
            "status", "diff", "log", "branch", "checkout", "switch", "add", "commit",
            "rev-parse", "show", "merge", "fetch",
        )),
    )


def _read(path, *, allow_empty=False, provider="Antigravity"):
    try:
        original, info = read_shared_file(path)
        value = {} if original is None or (allow_empty and original == b"") else parse_shared_json(original)
        if not isinstance(value, dict):
            raise ValueError("expected a JSON object")
        return value, original, info
    except (OSError, ValueError) as exc:
        raise AgentBoxError(f"Cannot read {provider} configuration {path}: {exc}") from exc


def read_mcp_registry(path):
    """Accept the zero-byte registry agy initializes before registering servers."""
    return _read(path, allow_empty=True)


@contextmanager
def _locked(root, path, create):
    # Working directories are shared with running boxes. Lock their inode
    # without leaving a new lock file when there is nothing to reconcile.
    _check_directory(root, path)
    if create:
        root.mkdir(mode=0o700, parents=True, exist_ok=True)
        path.parent.mkdir(mode=0o700, exist_ok=True)
    try:
        fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    except FileNotFoundError:
        yield False
        return
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        if not os.path.samestat(os.fstat(fd), path.parent.stat(follow_symlinks=False)):
            raise AgentBoxError(f"Antigravity configuration directory changed: {path.parent}. Retry apply.")
        yield True
    finally:
        os.close(fd)


def _check_directory(root, path):
    for directory in (root, path.parent):
        if directory.is_symlink():
            raise AgentBoxError(f"Redirected Antigravity directory {directory}. Use a regular directory to apply settings")


def _string_list(value, path, key):
    if not isinstance(value, list) or any(not isinstance(item, str) for item in value):
        raise AgentBoxError(f"Invalid {key} in {path}: expected an array of strings")
    return value


def _permissions(data, path):
    permissions = data.get("permissions", {})
    if not isinstance(permissions, dict):
        raise AgentBoxError(f"Invalid permissions in {path}: expected an object")
    for key in ("allow", "ask", "deny"):
        _string_list(permissions.get(key, []), path, f"permissions.{key}")
    return permissions


def session_candidate(config, args):
    return ((config.agents.agy.workflow_permissions or config.agents.funes)
            and not os.environ.get("AGENT_BOX_MANAGED_ROLE") and agy.invocation(args).conversation)


def _funes_reads(config, spec, report):
    from .runtime import inside_box

    base = getattr(config, "_project_base", config)
    nested = getattr(base, "_funes_nested", False)
    if nested or getattr(base, "_funes_stale", False):
        # The named API wrapper reads the snapshot the box launcher already warned about.
        # Built-in --host uses a project overlay whose base describes the parent box.
        already_reported = nested and base is config and getattr(base, "_session_container", False)
        if spec is None and inside_box() and not already_reported:
            report.append(funes.NESTED_BOX if nested else funes.BOX_MEMORY_UNAVAILABLE)
        return ()
    reader, memory = paths.CONTAINER_FUNES, paths.CONTAINER_FUNES_HOME / "memory"
    if inside_box():
        if spec is not None:  # Launching an inner box, which has no Funes mounts.
            return ()
        # A named launch or --host in a box already sees the provider's mount namespace.
        mounted = {path: flags for path, flags in agy.mount_entries(Path("/proc/self/mountinfo"))}
        if (all(b"ro" in mounted.get(path, ()) for path in (reader, memory))
                and funes._matches_memory(reader, memory.parent)):
            return reader, memory
        report.append(funes.BOX_MEMORY_UNAVAILABLE)
        return ()
    selected = funes.mounts(config)
    if not selected:
        return ()
    if spec is not None:
        running = spec.mount_inspection if spec.admitted_id else None
        return (reader, memory) if funes.matches_mounts(selected, spec.binds, running) else ()
    source = selected[reader][0]
    return source.parent / "active", source, selected[memory][0]


def session_permissions(config, args, snapshot, *, spec=None, target=None, report):
    """Carry forward the selected profile's rules, including any removals since apply."""
    if not session_candidate(config, args):
        return None
    for name, _ in agy.native_options(args):
        if name in {"settings", "remote-agent", "app-data-dir", "app_data_dir", "cli_dir_name", "gemini-dir", "gemini_dir"}:
            report.append(f"Antigravity --{name} selects its own policy. Omit it to add session reads for workflow or Funes.")
            return None
    visible = target or snapshot
    try:
        if (not _literal_sandbox_path(visible) or visible.name != "config.json"
                or not snapshot.is_file() or snapshot.resolve(strict=True) != snapshot):
            raise ValueError
        if spec is not None and spec.admitted_id:
            verify_mounted_object(spec.mount_inspection, snapshot, visible)
    except (OSError, ValueError, RuntimeError):
        report.append("Antigravity session reads omitted. Check the snapshot mount and use an unlinked state path. "
                      + _SANDBOX_PATH_HINT)
        return None
    try:
        root = paths.CONTAINER_AGY_ROOT if spec is None else spec.binds[paths.CONTAINER_AGY_ROOT][0]
        profile = paths.agy_settings_path(root)
        _check_directory(root, profile)
        permissions = _permissions(_read(profile)[0], profile)
    except (AgentBoxError, OSError, ValueError):
        from .runtime import inside_box
        check = "Inside the workspace box, run" if spec is not None or inside_box() else "Run"
        report.append(f"Antigravity session reads omitted. {check} agent-box config check agy.")
        return None
    extra = ()
    if config.agents.funes:
        try:
            extra = _funes_reads(config, spec, report)
            if not all(_literal_sandbox_path(path) and (spec is not None or path.resolve(strict=True) == path)
                       for path in extra):
                raise ValueError
        except (OSError, ValueError, RuntimeError):
            report.append("Antigravity Funes reads omitted. Check the memory mounts and use unlinked paths. "
                          + _SANDBOX_PATH_HINT)
            extra = ()
    if not extra and not config.agents.agy.workflow_permissions:
        return None
    allowed = permissions.get("allow", [])
    explicit = {rule for key in ("allow", "ask", "deny") for rule in permissions.get(key, [])}
    reads = (f"read_file({path})" for path in (visible, *extra))
    additions = [rule for rule in reads if rule not in explicit]
    return {**permissions, "allow": [*allowed, *additions]} if additions else None


def session_settings(config, args, snapshot, *, spec=None, target=None, report):
    permissions = session_permissions(config, args, snapshot, spec=spec, target=target, report=report)
    if permissions is None:
        return None
    # Rules can contain private command arguments. Keep them off argv and
    # use the snapshot's lifetime and read-only box mount for detached sessions.
    path = snapshot.with_name("agy-settings.json")
    try:
        atomic_write_json(path, {"permissions": permissions}, 0o600, exclusive=True)
    except (AgentBoxError, OSError):
        report.append("Antigravity session reads omitted. Cannot create the private session settings file.")
        return None
    return str((target or snapshot).with_name(path.name))


def _skill_entries(data, path):
    entries = data.get("entries", [])
    if not isinstance(entries, list) or any(
        not isinstance(item, dict) or not isinstance(item.get("path"), str) for item in entries
    ):
        raise AgentBoxError(f"Invalid entries in {path}: expected an array of objects with paths")
    return entries


def _replace_owned(entries, owned, wanted, make_entry, key, *, add_missing=True):
    result = list(entries)
    for value in owned:
        if value not in wanted and make_entry(value) in result:
            # We append, so keep an earlier copy when a user now has duplicates.
            index = len(result) - 1 - result[::-1].index(make_entry(value))
            del result[index]
    if not add_missing:
        # An identical re-add after an observed deletion belongs to the user.
        return result, [value for value in owned if value in wanted and make_entry(value) in result]
    additions = []
    for value in wanted:
        item = make_entry(value)
        if not any(key(entry) == value for entry in result):
            result.append(item)
            additions.append(value)
        elif value in owned and item in result:
            additions.append(value)
    return result, additions


def _style(data, original):
    if original is None:
        return json.dumps(data, indent=2, ensure_ascii=True) + "\n"
    text = original.decode("utf-8")
    indent = re.search(r"\n([ \t]+)\x22", text)
    rendered = json.dumps(data, ensure_ascii=False, indent=indent[1] if indent else None,
                          separators=(",", ":") if ":" in text and ": " not in text else None)
    if "\r\n" in text:
        rendered = rendered.replace("\n", "\r\n")
    return rendered.encode("utf-8", "backslashreplace").decode("utf-8") + text[len(text.rstrip()):]


def _digest(contents):
    return None if contents is None else hashlib.sha256(contents).hexdigest()


def _write_marker(path, added, original, info):
    if added:
        write_shared_json(path, {"added": added}, original, info)
    elif original is not None:
        retire_shared_file(path, original, info)


def _receipt_exists(path):
    """Only confirmed absence permits skipping cleanup. A dangling receipt still needs validation."""
    try:
        path.lstat()
    except FileNotFoundError:
        return False
    return True


def _read_ownership(path, validate=_string_list, empty=None, *, provider="Antigravity"):
    marker, original, info = _read(path, provider=provider)
    if original is None:
        return [] if empty is None else empty, None, original, info
    added = validate(marker.get("added"), path, "added")
    pending = marker.get("pending")
    if "pending" in marker and (not isinstance(pending, dict) or not {"before", "after", "added"} <= pending.keys()):
        raise AgentBoxError(f"Invalid pending ownership update in {path}")
    return added, pending, original, info


def _published_ownership(path, added, pending, contents, validate=_string_list):
    if pending is None:
        return added
    current = _digest(contents)
    if current == pending["after"]:
        return validate(pending["added"], path, "pending.added")
    if current == pending["before"]:
        return added
    return None


def _ownership(path, primary, contents, *, validate=_string_list, empty=None, settle=True, provider="Antigravity",
               unchanged=None):
    """``unchanged`` finds exact copies of proposed entries, for a file whose edits it can tell apart."""
    added, pending, original, info = _read_ownership(path, validate, empty, provider=provider)
    if pending is not None:
        recorded, added = added, _published_ownership(path, added, pending, contents, validate)
        if added is None and unchanged is not None:
            exact = unchanged(validate(pending["added"], path, "pending.added"))
            if exact.keys() <= recorded.keys():
                # The saved file has nothing this update could have added, only entries it refreshed.
                added = {**recorded, **exact}
        if added is None:
            raise AgentBoxError(f"Interrupted {provider} update in {path}. Compare ownership with {primary} before retrying.")
        if settle:
            _write_marker(path, added, original, info)
            _, original, info = _read(path, provider=provider)
    return added, original, info


def verify_workflow_permissions(root, *, workflow_box=None):
    """Refuse active managed grants beyond the saved host choice without editing the profile."""
    from .config import load_config
    from .runtime import retry_shared_change

    path = paths.agy_settings_path(root)
    marker = paths.agy_permissions_marker_path(root)

    def verify():
        try:
            marker.lstat()
        except FileNotFoundError:
            return
        with _locked(root, path, create=False) as locked:
            if not locked:
                return
            added, pending, _, _ = _read_ownership(marker)
            possible = set(added)
            if pending is not None:
                possible.update(_string_list(pending["added"], marker, "pending.added"))
            possible.difference_update(_SETTINGS_SLOTS)
            if not possible:
                return
            data, original, _ = _read(path)
            published = _published_ownership(marker, added, pending, original)
            # An edit can invalidate both digests without removing the grants.
            # Inspect both candidates, leaving the ownership record for apply.
            owned = possible if published is None else set(published) - _SETTINGS_SLOTS
            active = owned.intersection(_permissions(data, path).get("allow", []))
            if not active:
                return
            report = []
            wanted = (workflow_permission_rules(container=workflow_box is not None, workflow_box=workflow_box,
                                                report=report)
                      if load_config().agents.agy.workflow_permissions else ())
            if active.difference(wanted):
                message = f"Managed workflow permissions in {path} exceed the saved host policy"
                raise AgentBoxError(". ".join([message, *report]))

    try:
        retry_shared_change(verify)
    except (AgentBoxError, OSError, RecursionError, ValueError) as exc:
        raise AgentBoxError(f"Cannot verify Antigravity workflow permissions. {str(exc).rstrip('.')}. "
                            "Resolve the reported problem and run agent-box config apply from a host terminal.") from exc


def _publish(path, data, changed, original, info, marker_path=None, ownership=None, added=None, *,
             validate=_string_list, temporary=False, provider="Antigravity"):
    write_options = {"temporary": True} if temporary else {}
    if ownership is not None:
        owned, marker, marker_info = ownership
        if owned != added:
            if changed:
                rendered = _style(data, original)
                # Commit ownership only after publication. A crash between the
                # two writes can be resolved from the exact shared-file bytes.
                pending = {"before": _digest(original), "after": _digest(rendered.encode()), "added": added}
                receipt = {"added": owned, "pending": pending}
                write_shared_json(marker_path, receipt, marker, marker_info)
                try:
                    write_shared_text(path, rendered, original, info, **write_options)
                except UnpublishedChange:
                    # An editor won before publication. Revoke only our pending claim, even
                    # when the editor saved exactly the entries we were about to install.
                    current, stamp = read_shared_file(marker_path)
                    if current == json_bytes(receipt):
                        _write_marker(marker_path, owned, current, stamp)
                    raise
                except Exception:
                    # A failed exchange can leave either version in place.
                    # Settle a known version and preserve evidence on ambiguity.
                    current, _ = read_shared_file(path)
                    if _digest(current) in (pending["before"], pending["after"]):
                        _ownership(marker_path, path, current, validate=validate, provider=provider)
                    raise
                _ownership(marker_path, path, rendered.encode(), validate=validate, provider=provider)
                return True
            _write_marker(marker_path, added, marker, marker_info)
    if changed:
        write_shared_text(path, _style(data, original), original, info, **write_options)
    return changed


def _empty_statusline_slot(value):
    if value is None:
        return _NULL_STATUSLINE
    if value == {}:
        return _EMPTY_STATUSLINE
    if isinstance(value, dict) and type(value.get("enabled")) is bool:
        return next((slot for slot, native in _NATIVE_EMPTY_STATUSLINES.items() if value == native), None)
    return None


def _owned_statusline(value):
    # The native toggle can drop the stack flag while changing visibility.
    # Explicit presentation and command edits still relinquish ownership.
    return (value == _STATUSLINE_COMMAND or isinstance(value, dict) and type(value.get("enabled")) is bool
            and value.get("stack_with_default", True) is True
            and {"stack_with_default": True, **value} in (_STATUSLINE, _HIDDEN_STATUSLINE))


def _custom_statusline(value, enabled, owned=False):
    active = _owned_statusline(value) and value == _STATUSLINE
    return (_empty_statusline_slot(value) is None and not active
            and not (owned and _owned_statusline(value))
            and (enabled or isinstance(value, dict) and value.get("command") == _STATUSLINE["command"]))


def reconcile_settings(root, *, workflow_permissions=None, statusline=None, container=False,
                       workflow_box=None, revoke_workflow_files=False, add_workflow_rules=True,
                       report=None, uninstall=False):
    statusline = False if uninstall else claude_settings.statusline_intent(statusline)
    if workflow_permissions is None and statusline is None and not revoke_workflow_files:
        return False
    path = paths.agy_settings_path(root)
    marker = paths.agy_permissions_marker_path(root)
    wanted = (workflow_permission_rules(container=container, workflow_box=workflow_box, report=report)
              if workflow_permissions else ())
    with _locked(root, path, (workflow_permissions is True and add_workflow_rules) or statusline is True) as locked:
        if not locked:
            return False
        data, original, info = _read(path)
        changed = False
        ownership = _ownership(marker, path, original)
        owned = ownership[0]
        owned_rules = [value for value in owned if value not in _SETTINGS_SLOTS]
        permission_slot = next((slot for slot in _PERMISSION_SLOTS if slot in owned), None)
        statusline_slot = next((slot for slot in _STATUSLINE_SLOTS if slot in owned), None)
        if workflow_permissions is not None or revoke_workflow_files:
            if workflow_permissions or owned_rules:
                permissions = _permissions(data, path)
                allowed = permissions.get("allow", [])
                if workflow_permissions is None:
                    wanted = [rule for rule in owned_rules if rule in allowed
                              and not rule.startswith(_WORKFLOW_FILE_RULES)]
                    if report is not None and any(rule in allowed and rule.startswith(_WORKFLOW_FILE_RULES)
                                                  for rule in owned_rules):
                        report.append(f"Antigravity workflow file permissions omitted in {path}: cannot verify "
                                      "the running workspace box. Stop and relaunch it to apply the workflow bind")
                result, retained_rules = _replace_owned(allowed, owned_rules, wanted, str, str,
                                                        add_missing=add_workflow_rules)
                if result != allowed:
                    # If the user removed all our rules, capture the slot as
                    # it stands before adding any again.
                    if not any(rule in allowed for rule in owned_rules):
                        permission_slot = None
                        if "allow" in permissions and not allowed:
                            permission_slot = _EMPTY_ALLOW
                        elif "permissions" in data and not permissions:
                            permission_slot = _EMPTY_PERMISSIONS
                    if result or permission_slot == _EMPTY_ALLOW:
                        permissions["allow"] = result
                    else:
                        permissions.pop("allow", None)
                    if permissions or permission_slot == _EMPTY_PERMISSIONS:
                        data["permissions"] = permissions
                    else:
                        data.pop("permissions", None)
                    changed = True
                owned_rules = retained_rules
        if statusline is not None:
            current = data.get(_STATUSLINE_KEY)
            vacant = _empty_statusline_slot(current)
            owned_line = bool(statusline_slot and _owned_statusline(current))
            if statusline and vacant:
                statusline_slot = vacant if _STATUSLINE_KEY in data else _STATUSLINE_KEY
                data[_STATUSLINE_KEY] = _STATUSLINE.copy()
                changed = True
            elif statusline and owned_line:
                if "stack_with_default" not in current:
                    data[_STATUSLINE_KEY] = {**_STATUSLINE, "enabled": current.get("enabled", True)}
                    changed = True
            else:
                if not statusline and owned_line:
                    if statusline_slot == _STATUSLINE_KEY:
                        del data[_STATUSLINE_KEY]
                    else:
                        empty = {} if statusline_slot == _EMPTY_STATUSLINE else _NATIVE_EMPTY_STATUSLINES.get(statusline_slot)
                        data[_STATUSLINE_KEY] = empty
                    changed = True
                statusline_slot = None
            if report is not None and _custom_statusline(current, statusline, owned_line):
                report.append(f"preserved custom Antigravity statusLine in {path}")
        added = list(owned_rules)
        if owned_rules and permission_slot:
            added.append(permission_slot)
        if statusline_slot:
            added.append(statusline_slot)
        return _publish(path, data, changed, original, info, marker, ownership, added)


def herdr_hook_command():
    from .herdr import IDENTITY_COMMAND
    # The native CLI expects a JSON response even when no Herdr session is active.
    return ('if test -z "${AGENT_BOX_HERDR_RUN:-}"; then printf \'{}\\n\'; '
            f'else {IDENTITY_COMMAND}; fi')


def herdr_hook_entry():
    from .herdr import AGY_EVENTS
    handler = {"type": "command", "command": herdr_hook_command()}
    return {"enabled": True, **{event: [handler.copy()] for event in AGY_EVENTS}}


def owns_hook(entry, expected):
    return isinstance(entry, dict) and entry.get("enabled") is True and entry == expected


def reconcile_hooks(root, *, notify=None, herdr_desktop=None, report=None):
    groups = ((NOTIFY_KEY, NOTIFY_HOOK, notify), (TURN_KEY, TURN_HOOK, notify),
              (HERDR_KEY, herdr_hook_entry(), herdr_desktop))
    if all(intent is None for _, _, intent in groups):
        return False
    path = paths.agy_hooks_path(root)
    marker = paths.agy_hooks_marker_path(root)
    with _locked(root, path, notify is True or herdr_desktop is True) as locked:
        if not locked:
            return False
        data, original, info = _read(path)
        ownership = _ownership(marker, path, original)
        added = list(ownership[0])
        changed = False
        for key, expected, intent in groups:
            if intent is None:
                continue
            if key == TURN_KEY and intent and not owns_hook(data.get(NOTIFY_KEY), NOTIFY_HOOK):
                continue
            if key in data:
                if not owns_hook(data[key], expected):
                    if key in added:
                        added.remove(key)
                    if report is not None:
                        report.append(f"preserved custom Antigravity {key} hook in {path}")
                elif not intent and key in added:
                    added.remove(key)
                    del data[key]
                    changed = True
            elif intent:
                data[key] = expected
                if key not in added:
                    added.append(key)
                changed = True
            elif key in added:
                added.remove(key)
        return _publish(path, data, changed, original, info, marker, ownership, added)


def reconcile_skills(root, skills_dir=None, *, uninstall=False, report=None):
    path = paths.agy_skills_config_path(root)
    marker = paths.agy_skills_marker_path(root)
    custom = not uninstall and skills_dir is not None and skills_dir != paths.DEFAULT_AGENTS_DIR / "skills"
    wanted = (str(Path(skills_dir).absolute()),) if custom else ()
    if not custom and not _receipt_exists(marker):
        return False
    with _locked(root, path, custom) as locked:
        if not locked:
            return False
        data, original, info = _read(path)
        entries = _skill_entries(data, path)
        ownership = _ownership(marker, path, original)
        owned = [value for value in ownership[0] if value != _EMPTY_ENTRIES]
        keep_empty = _EMPTY_ENTRIES in ownership[0]
        if report is not None:
            for entry in entries:
                if entry["path"] in owned and entry != {"path": entry["path"]}:
                    report.append(f"preserved customized Antigravity skill source {entry['path']} in {path}")
        result, added = _replace_owned(entries, owned, wanted,
                                       lambda value: {"path": value}, lambda item: item["path"])
        if result != entries:
            if not any({"path": value} in entries for value in owned):
                keep_empty = "entries" in data and not entries
            if result or keep_empty:
                data["entries"] = result
            else:
                data.pop("entries", None)
        if added and keep_empty:
            added.append(_EMPTY_ENTRIES)
        return _publish(path, data, result != entries, original, info, marker, ownership, added)


def workspace_states(state_root):
    directory = paths.agy_state_root(state_root, "")
    if directory.is_symlink() or not directory.is_dir():
        return
    for root in sorted(directory.iterdir()):
        if re.fullmatch(r"[0-9a-f]{16}", root.name) and not root.is_symlink() and root.is_dir():
            yield paths.agy_state_root(state_root, root.name)


def cleanup(root, *, report=None):
    errors = []
    for receipt, reconcile, options in (
        (paths.agy_permissions_marker_path(root), reconcile_settings,
         {"workflow_permissions": False, "uninstall": True}),
        (paths.agy_hooks_marker_path(root), reconcile_hooks, {"notify": False, "herdr_desktop": False}),
        (paths.agy_skills_marker_path(root), reconcile_skills, {"uninstall": True}),
    ):
        try:
            if not _receipt_exists(receipt):
                continue
            if reconcile(root, report=report, **options) and report is not None:
                report.append(f"removed Antigravity integration entries from {root}")
        except (AgentBoxError, OSError, ValueError) as exc:
            errors.append(str(exc))
    return errors


def cleanup_workspace_states(state_root, *, report=None):
    errors = []
    for root in workspace_states(state_root):
        errors.extend(cleanup(root, report=report))
        try:
            clear_workspace_setup(root)
        except (AgentBoxError, OSError, ValueError) as exc:
            errors.append(str(exc))
    return errors


def read_workspace_setup(root):
    marker = root / WORKSPACE_SETUP
    _check_directory(root, marker)
    return read_shared_file(marker)


def clear_workspace_setup(root):
    original, info = read_workspace_setup(root)
    if original is not None and re.fullmatch(rb"[0-9a-f]{64}\n", original):
        retire_shared_file(root / WORKSPACE_SETUP, original, info)


def check_profile(root=None):
    from . import agy_bridge
    from .config import effective_config, session_snapshot_only
    from .runtime import retry_shared_change

    warnings, errors = [], []
    config = effective_config(include_project=False)
    check_saved_permissions = (root is None and not getattr(config, "_session_container", False)
                               and not session_snapshot_only())
    root = paths.CONTAINER_AGY_ROOT if root is None else root

    def snapshot(path, marker):
        with _locked(root, path, create=False) as locked:
            if not locked:
                return None
            if marker is None:
                return agy_bridge._read_registry(path, settle=False)[0], None
            content, original, _ = _read(path)
            owned, _, _ = _ownership(marker, path, original, settle=False)
            return content, owned

    for name, path, marker in (
        ("settings", paths.agy_settings_path(root), paths.agy_permissions_marker_path(root)),
        ("hooks", paths.agy_hooks_path(root), paths.agy_hooks_marker_path(root)),
        ("MCP", paths.agy_mcp_path(root), None),
        ("skills", paths.agy_skills_config_path(root), paths.agy_skills_marker_path(root)),
    ):
        try:
            checked = retry_shared_change(snapshot, path, marker)
            if checked is None:
                continue
            content, owned = checked
            if name == "settings":
                _permissions(content, path)
                statusline = content.get("statusLine")
                if statusline is not None and not isinstance(statusline, dict):
                    errors.append(f"Invalid statusLine in {path}: expected an object")
                else:
                    owned_line = any(slot in owned for slot in _STATUSLINE_SLOTS) and _owned_statusline(statusline)
                    hidden = statusline == _HIDDEN_STATUSLINE or (owned_line and statusline.get("enabled") is False)
                    if hidden and config.agents.agy.statusline:
                        warnings.append(f"Antigravity status line is hidden in {path}. Use /statusline to show it.")
                    elif _custom_statusline(statusline, config.agents.agy.statusline, owned_line):
                        warnings.append(f"Custom Antigravity statusLine in {path}")
                if check_saved_permissions:
                    verify_workflow_permissions(root)
            elif name == "hooks":
                events = {"SessionStart", "PreInvocation", "PostInvocation", "Stop", "PreToolUse", "PostToolUse"}
                for group, entry in content.items():
                    if (not isinstance(entry, dict)
                            or ("enabled" in entry and type(entry["enabled"]) is not bool)
                            or any(not isinstance(entry[event], list) or
                                   any(not isinstance(handler, dict) for handler in entry[event])
                                   for event in events & entry.keys())):
                        errors.append(f"Invalid hook group {group} in {path}")
                for key, expected in ((NOTIFY_KEY, NOTIFY_HOOK), (TURN_KEY, TURN_HOOK),
                                      (HERDR_KEY, herdr_hook_entry())):
                    if key in content and not owns_hook(content[key], expected):
                        errors.append(f"Customized or disabled {key} hook in {path}")
            elif name == "MCP":
                servers = content.get("mcpServers", {})
                if any(not isinstance(server, dict) for server in servers.values()):
                    errors.append(f"Invalid mcpServers in {path}: expected named objects")
                else:
                    for key in agy_bridge.server_names():
                        if key in servers and (problem := agy_bridge.server_conflict(servers[key], key, path)):
                            errors.append(problem)
            else:
                _skill_entries(content, path)
        except (AgentBoxError, OSError, RecursionError, ValueError) as exc:
            errors.append(f"{path}: {exc}" if isinstance(exc, RecursionError) else str(exc))
    if paths.AGENTS_DIR != paths.DEFAULT_AGENTS_DIR:
        warnings.append(f"AGENT_BOX_AGENTS_DIR uses {paths.AGENTS_DIR}. Antigravity also discovers native shared skills.")
    return root, warnings, errors
