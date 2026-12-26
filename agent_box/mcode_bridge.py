"""Tie MiniMax's profile-wide registrations to one live provider process."""
import contextlib
import errno
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import resource
import select
import shlex
import socket
import stat
import struct
import subprocess
import sys

from .browser_client import MCODE_EVENT_LINE_LIMIT, address, peer_pid
from . import atomicio, herdr, mcode, mcode_account, notify, paths, personal_browser, pidfd
from .errors import AgentBoxError, SharedFileConflict


LOCK = paths.MCODE_LOCK
NOTICE_EVENTS = ("Stop", "PermissionRequest", "UserPromptSubmit")
HOOK_EVENTS = tuple(dict.fromkeys(NOTICE_EVENTS + herdr.EVENTS))
HOOK_BYTES = 256 * 1024


def check_account_location(directory):
    """Reject disposable storage before even a login or an observer can create a file."""
    from . import runtime
    target = directory.resolve()
    snapshots = runtime.git_snapshot_mounts(runtime.legacy_runtime_state())
    roots = runtime.rendered_credential_roots() + tuple(source for source, _, _ in snapshots)
    # Resolve the candidate's own workspace without enumerating unrelated boxes.
    workspaces = runtime.workspace_state_root("").resolve()
    if target != workspaces and target.is_relative_to(workspaces):
        workspace = workspaces / target.relative_to(workspaces).parts[0]
        roots += tuple(workspace / source.name for source, _, _ in snapshots)
    if runtime.inside_box() and runtime.KEEPER_PATH.is_file():
        roots += tuple(destination for _, destination, _ in snapshots)
        roots += (paths.YC_CONFIG_DIR, paths.KUBECONFIG_DIR, paths.CONTAINER_TRACKER_RUNTIME_DIR,
                  paths.CONTAINER_POLICY_RUNTIME_DIR, paths.AWS_CONFIG_DIR,
                  paths.CONTAINER_HELM_CONFIG_DIR, paths.CONTAINER_CONTAINERS_CONFIG_DIR)
    if any(target.is_relative_to(root.resolve()) for root in roots):
        raise AgentBoxError(f"Choose a MiniMax account outside the rendered credential store: {directory}")


def refuse_account_store(folder, names, directory, *, store_root=True):
    # A nested cache may have version directories such as v2. Check for
    # account evidence before interpreting their names as MiniMax state.
    state = store_root or LOCK in names or names.get("auth")
    if ((state and any(names.get(key) for key in ("auth", "v2", "sessions", "preferences", paths.MCODE_SCOUT_RECOVERY)))
            or "config.yaml" in names and mcode_account.staged_config(folder)):
        raise AgentBoxError(
            f"MiniMax account at {directory} shares a disposable credential store. "
            "Move the account out of that store before continuing.")


@contextlib.contextmanager
def check_credential_dir(folder, location, *, store_root=True):
    """Check the opened directory and hold any admission lock during refresh."""
    with os.scandir(folder) as entries:
        names = {entry.name: entry.is_dir(follow_symlinks=False) for entry in entries}
    refuse_account_store(folder, names, location, store_root=store_root)
    has_lock = LOCK in names and stat.S_ISREG(os.stat(LOCK, dir_fd=folder, follow_symlinks=False).st_mode)
    with purge_guard(folder, location, named_credentials=True) if has_lock else contextlib.nullcontext():
        yield


def check_credential_store(directory, *, child=None):
    """Protect existing accounts on refresh, including the nested YC credentials directory."""
    from .workflow_state import open_directory
    with contextlib.ExitStack() as stack:
        parent = None
        for name in (directory, child):
            if name is None:
                break
            try:
                folder = stack.enter_context(open_directory(name, parent))
            except OSError as exc:
                if exc.errno in (errno.ENOENT, errno.ENOTDIR, errno.ELOOP):
                    return
                raise
            location = directory if parent is None else directory / name
            stack.enter_context(check_credential_dir(folder, location))
            parent = folder


def shared_skills():
    source = paths.AGENT_SKILLS_DIR
    if source.parent != paths.DEFAULT_AGENTS_DIR and source.is_dir():
        return str(source.absolute())


def command(argv, browsers, *, container=False, notifications=False, desktop=False, skills=None):
    if mcode.invocation(argv[1:]).info:
        return argv
    from . import runtime
    launcher = runtime.BOX_HELPER if container else runtime.helper()
    options = {"browsers": browsers, "notifications": notifications, "desktop": desktop}
    if container:
        # Nested launches must inherit this client's selection, including a return to the default.
        root = paths.AGENT_SKILLS_DIR.parent
        options["agents_dir"] = str(root.absolute()) if root != paths.DEFAULT_AGENTS_DIR else None
    if desktop and (replacement := herdr.mcode_replacement()):
        options["replacement"] = replacement
    if skills:
        options["skills"] = skills
    if container and (skills or (root == paths.DEFAULT_AGENTS_DIR and paths.AGENT_SKILLS_DIR.is_dir())):
        info = os.stat(skills or paths.AGENT_SKILLS_DIR)
        options["skills_identity"] = [info.st_dev, info.st_ino]
    return [*launcher, "_mcode-start", json.dumps(options), *argv]


# Every process resolves the same profile links against its own directory.
# Reserve the slot even for the default tree so it cannot later point at
# an unrelated directory opened by MiniMax.
SKILLS_FD = 192
SKILLS_VIEW = Path(f"/proc/self/fd/{SKILLS_FD}")


def verify_skills_mount(source, expected, fd=None):
    # MiniMax discovers the native tree by path. Custom links use the pinned descriptor.
    try:
        info = os.stat(source if fd is None else fd)
        if [info.st_dev, info.st_ino] == expected:
            return
    except OSError:
        pass
    raise AgentBoxError(
        f"MiniMax skills directory {source} is unavailable or different in the box. "
        "Finish active sessions, run agent-box stop, then start with "
        "--mount for each additional agents directory.")


@contextlib.contextmanager
def skill_view(source, inherit, expected=None):
    warning = None
    if expected and not source:
        verify_skills_mount(paths.DEFAULT_AGENTS_DIR / "skills", expected)
    limit = resource.getrlimit(resource.RLIMIT_NOFILE)[0]
    if limit != resource.RLIM_INFINITY and limit <= SKILLS_FD:
        message = f"MiniMax: shared skills need a file descriptor limit above {SKILLS_FD}"
        if expected and source:
            raise AgentBoxError(message)
        yield message if source else None
        return
    try:
        fd = os.open(source or os.devnull, os.O_PATH | (os.O_DIRECTORY if source else 0))
    except OSError as exc:
        warning = f"MiniMax: cannot open shared skills: {exc}"
        fd = os.open(os.devnull, os.O_PATH)
    try:
        if expected and source:
            verify_skills_mount(source, expected, fd)
        if fd != SKILLS_FD:
            slot = fcntl.fcntl(fd, fcntl.F_DUPFD_CLOEXEC, SKILLS_FD)
            if slot != SKILLS_FD:
                os.close(slot)
                if not os.path.samestat(os.fstat(fd), os.fstat(SKILLS_FD)):
                    raise AgentBoxError("MiniMax shared skills descriptor is already in use")
                yield warning
                return
            os.close(fd)
            fd = slot
        os.set_inheritable(fd, inherit)
        yield warning
    finally:
        os.close(fd)


def skill_link_name(source):
    return "agent-box-shared-" + hashlib.sha256(os.fsencode(source)).hexdigest()


def reconcile_skills(directory, source, retiring, check):
    """MiniMax only follows immediate skill links. Bind ownership to the exact target."""
    target = directory / "skills"
    if target.is_symlink() or (target.exists() and not target.is_dir()):
        return [f"MiniMax: preserved non-directory or linked skills path {target}"] if source else []
    if not target.exists():
        if not source or check:
            return []
        target.mkdir(mode=0o700)
    fd = os.open(target, os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        pinned = Path(f"/proc/self/fd/{fd}")
        return [notice.replace(str(pinned), str(target))
                for notice in sync_skill_links(pinned, source, retiring, check)]
    except SharedFileConflict as exc:
        raise SharedFileConflict(str(exc).replace(str(pinned), os.readlink(pinned))) from None
    finally:
        os.close(fd)


def sync_skill_links(target, source, retiring, check):
    if retiring and not check:
        for link in target.glob("agent-box-shared-*"):
            atomicio.retire_shared_symlink(link, lambda dest: Path(dest).parent == SKILLS_VIEW
                                          and link.name == skill_link_name(dest))
    if not source or target.samefile(source):
        return []
    report = []
    for skill in sorted(Path(source).iterdir()):
        if not (skill / "SKILL.md").is_file():
            continue
        skill = SKILLS_VIEW / skill.name
        link = target / skill_link_name(skill)
        if link.is_symlink() and os.readlink(link) == str(skill):
            continue
        existing = target / skill.name
        if existing.exists() or existing.is_symlink() or link.exists() or link.is_symlink():
            report.append(f"MiniMax: preserved existing skill entry for {skill.name} in {target}")
        elif not check:
            link.symlink_to(skill)
    return report


def pending_registration(path):
    return path.with_name(f".agent-box-{path.name}.pending")


def update_registry(path, doc, data, info, *, publishing, check, compact=False):
    # If an editor subsequently corrupts this registry we need to distinguish
    # unfinished cleanup from an unrelated user file in a login-only profile.
    if publishing:
        marker = pending_registration(path)
        if not os.path.lexists(marker):
            if check:
                return
            marker.symlink_to(path.name)
        if not marker.is_symlink() or os.readlink(marker) != path.name:
            raise ValueError(f"conflicting registration marker {marker}")
    if not check:
        atomicio.write_shared_json(path, doc, data, info, compact=compact)


def reconcile(directory, names, events=(), retiring=False, skills=None, only_pending=False, scout=None, preserved=None,
              active_scout=None, retry=True, *, check=False, report=None):
    from .runtime import retry_shared_change
    if report is None:
        report = []

    def registry(operation, wanted, retiring, **options):
        return retry_shared_change(operation, directory, wanted, retiring, check, pinned=directory,
                                   retry=retry, **options)

    def reconcile_scout():
        from .agent_profiles import sync_mcode
        try:
            report.extend(sync_mcode(directory, scout, check=check, preserved=preserved, active_scout=active_scout))
        except (OSError, ValueError) as exc:
            report.append(f"MiniMax: cannot reconcile ab-scout in {directory}: {exc}")

    # The last observer can lose a moved directory on any later conflict.
    # Publication, conversely, must wait for successful registration.
    if not scout and (retiring or active_scout is not None):
        reconcile_scout()
    if names or events:
        # This launcher already runs the client imports with -I -S. Verify that
        # its executable can still be launched, including in a uv installation.
        try:
            usable = (os.path.isabs(sys.executable) and os.access(sys.executable, os.X_OK)
                      and os.path.samefile(sys.executable, "/proc/self/exe"))
        except OSError:
            usable = False
        if not usable:
            report.append("MiniMax: cannot relaunch the agent-box Python interpreter for browsers and hooks")
            names = events = ()
    added = []
    for filename, wanted in (("mcp.json", names), ("hooks.json", events)):
        if not wanted and not retiring:
            continue
        marker = pending_registration(directory / filename)
        pending = False
        try:
            pending = marker.is_symlink() and os.readlink(marker) == filename
            if only_pending and not pending:
                continue
            if filename == "mcp.json":
                report.extend(registry(reconcile_servers, names, retiring, added=added))
            else:
                report.extend(registry(reconcile_hooks, events, retiring))
            if retiring and not wanted and pending and not check:
                atomicio.retire_shared_symlink(marker, lambda dest: dest == filename)
        except SharedFileConflict as exc:
            if added:
                # A sibling can still need other registrations, even when
                # this launch failed before acquiring its observer.
                try:
                    registry(reconcile_servers, (), True, scope=added)
                except (AgentBoxError, OSError, ValueError) as rollback:
                    exc.add_report([f"MiniMax: cannot roll back browser registrations: {rollback}"])
            raise
        except (ValueError, OSError, AgentBoxError) as exc:
            if wanted or pending:
                report.append(f"MiniMax: cannot update {directory / filename}: {exc}")
    if skills or retiring:
        try:
            report.extend(reconcile_skills(directory, skills, retiring, check))
        except (ValueError, OSError) as exc:
            report.append(f"MiniMax: cannot update shared skills in {directory}: {exc}")
    if retiring and scout:
        reconcile_scout()
    return report


CLIENT = Path(__file__).with_name("browser_client.py").read_text()


def client_command(*args, interpreter=None, source=None):
    """Bind ownership to the exact command, independently of the current package."""
    python = interpreter or sys.executable
    if source is None:
        source = CLIENT
    digest = hashlib.sha256(json.dumps([python, source, *args]).encode()).hexdigest()
    return [python, "-I", "-S", "-c", f"# agent-box mcode {digest}\n{source}", *args]


def owned_client(command, *args):
    if (not isinstance(command, list) or len(command) != 5 + len(args)
            or not all(isinstance(item, str) for item in command)):
        return False
    _, _, source = command[4].partition("\n")
    return command == client_command(*args, interpreter=command[0], source=source)


def hook_group(command):
    return {"hooks": [{"type": "command", "command": command}]}


def hook_entry(*, preserve_empty=False):
    # Keep the original key's presence in the digest-bound command so a
    # later cleanup can restore it even after the installer was interrupted.
    args = ["--mcode-event", "--preserve-empty"] if preserve_empty else ["--mcode-event"]
    return hook_group("exec " + shlex.join(client_command(*args)))


def registered_hook(item):
    """A customized group can still deliver the event, but must never be removed."""
    handlers = item.get("hooks") if isinstance(item, dict) else None
    if isinstance(handlers, list):
        for handler in handlers:
            if not isinstance(handler, dict) or handler.get("type") != "command":
                continue
            command = handler.get("command")
            if not isinstance(command, str) or not command.startswith("exec "):
                continue
            try:
                argv = shlex.split(command[5:])
            except ValueError:
                continue
            if ((owned_client(argv, "--mcode-event") or owned_client(argv, "--mcode-event", "--preserve-empty"))
                    and command == "exec " + shlex.join(argv)):
                return command


def remove_owned_hook(hooks, event):
    items = hooks.get(event, [])
    for item in items:
        command = registered_hook(item)
        if command and item == hook_group(command):
            items.remove(item)
            if not items and not command.endswith(" --preserve-empty"):
                del hooks[event]
            return True
    return False


def server_entry(name):
    python, *args = client_command("--mcode-client", name)
    return {"type": "stdio", "command": python, "args": args, "enabled": True}


def owned_server(entry, name):
    return (isinstance(entry, dict) and set(entry) == {"type", "command", "args", "enabled"}
            and entry["type"] == "stdio" and entry["enabled"] is True and isinstance(entry["args"], list)
            and owned_client([entry["command"], *entry["args"]], "--mcode-client", name))


def handler_count(hooks):
    count = 0
    for event, groups in hooks.items():
        if not isinstance(groups, list):
            raise ValueError("expected a list of hook groups")
        for group in groups:
            if not isinstance(group, dict) or not isinstance(group.get("hooks"), list):
                raise ValueError("expected a list of hook handlers")
            matcher = group.get("matcher", "*")
            if not isinstance(matcher, str) or not matcher.strip() or len(matcher) > 256:
                raise ValueError(f"invalid {event} hook matcher")
            for handler in group["hooks"]:
                if not isinstance(handler, dict) or handler.get("type") != "command":
                    raise ValueError(f"expected a command handler for {event}")
                command = handler.get("command")
                timeout = handler.get("timeout", 5)
                if (not isinstance(command, str) or not command.strip()
                        or not isinstance(handler.get("enabled", True), bool)
                        or type(timeout) not in (int, float) or timeout not in range(1, 11)
                        or handler.get("async", False) is not False
                        or {"asyncRewake", "args", "shell", "if"}.intersection(handler)):
                    raise ValueError(f"invalid {event} hook command, options or timeout")
                count += 1
    return count


def reconcile_hooks(directory, events, retiring, check):
    path = directory / "hooks.json"
    data, info = atomicio.read_shared_file(path)
    if data is not None and len(data) > HOOK_BYTES:
        # Reformatting an ignored file could activate unrelated commands.
        raise ValueError("hook settings exceed 256 KiB")
    doc = atomicio.parse_shared_json(data) if data is not None else {"enabled": True, "hooks": {}}
    if not isinstance(doc, dict) or not isinstance(doc.get("hooks"), dict):
        raise ValueError("expected a hooks object")
    hooks = doc["hooks"]
    changed = False
    report = []
    if "enabled" in doc and not isinstance(doc["enabled"], bool):
        raise ValueError("expected a boolean enabled setting")
    if events and doc.get("enabled") is not True:
        report.append(f"MiniMax: hooks disabled in {path}. Session events unavailable.")
        events = ()
    for event in HOOK_EVENTS:
        items = hooks.get(event, [])
        if not isinstance(items, list):
            raise ValueError(f"expected a list for {event}")
        if retiring and remove_owned_hook(hooks, event):
            changed = True
        if event in events:
            for item in items:
                command = registered_hook(item)
                if command:
                    if item != hook_group(command):
                        report.append(f"MiniMax: preserved customized {event} hook in {path}")
                    break
            else:
                hooks[event] = [*items, hook_entry(preserve_empty=event in hooks and not items)]
                changed = True
    if handler_count(hooks) > 64 and events:
        raise ValueError("hook settings would exceed 64 handlers per file")
    if changed:
        # Even removing a hook can grow a file edited compactly during a session.
        compact = len(atomicio.json_bytes(doc)) > HOOK_BYTES
        if compact and len(atomicio.json_bytes(doc, compact=True)) > HOOK_BYTES:
            raise ValueError("hook settings would exceed 256 KiB")
        update_registry(path, doc, data, info, publishing=bool(events), check=check, compact=compact)
    return report


def reconcile_servers(directory, names, retiring, check, *, added=None, scope=None):
    """Only the last launch removes exact registrations. Preserve edited entries."""
    from .runtime import BROWSER_MCP_SERVER_NAME
    path = directory / "mcp.json"
    data, info = atomicio.read_shared_file(path)
    doc = atomicio.parse_shared_json(data) if data is not None else {}
    if not isinstance(doc, dict) or not isinstance(doc.setdefault("mcpServers", {}), dict):
        raise ValueError("expected an mcpServers object")
    servers = doc["mcpServers"]
    report = []
    changed = False
    installing = []
    if scope is None:
        scope = (BROWSER_MCP_SERVER_NAME, personal_browser.SERVER)
    for name in scope:
        entry = server_entry(name)
        if retiring and owned_server(servers.get(name), name):
            del servers[name]
            changed = True
        if name in names:
            if name not in servers:
                servers[name] = entry
                installing.append(name)
                changed = True
            elif not owned_server(servers[name], name):
                report.append(f"MiniMax: preserved existing {name} in {path}. Cannot register this browser.")
    if changed:
        update_registry(path, doc, data, info, publishing=bool(installing), check=check)
        if added is not None and not check:
            added.extend(installing)
    return report


def _session_lock(stack, folder, flags):
    lock = os.open(LOCK, flags | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600, dir_fd=folder)
    stack.callback(os.close, lock)
    info = os.fstat(lock)
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_uid != os.getuid():
        raise ValueError("invalid MiniMax session lock")
    return lock


@contextlib.contextmanager
def purge_guard(folder, directory, *, named_credentials=False):
    """Observer-free launches hold only the admission byte locks through exec."""
    with contextlib.ExitStack() as stack:
        lock = _session_lock(stack, folder, os.O_RDONLY if named_credentials else os.O_RDWR)
        try:
            fcntl.flock(folder, fcntl.LOCK_EX | fcntl.LOCK_NB)
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            if named_credentials:
                # An arbitrary credential copy can share the lock name and
                # be read-only. The directory lock already fences admissions.
                # Probe existing byte locks with Linux's 64-bit struct flock.
                layout = struct.Struct("hhqqi0q")
                probe = layout.pack(fcntl.F_WRLCK, os.SEEK_SET, 0, 0, 0)
                if layout.unpack(fcntl.fcntl(lock, fcntl.F_GETLK, probe))[0] != fcntl.F_UNLCK:
                    raise BlockingIOError
            else:
                fcntl.lockf(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise AgentBoxError(f"MiniMax: finish the active session in {directory} before purge") from None
        yield


@contextlib.contextmanager
def profile_lock(directory, *, create):
    with contextlib.ExitStack() as stack:
        folder = os.open(directory, os.O_DIRECTORY | os.O_NOFOLLOW)
        stack.callback(os.close, folder)
        lock = _session_lock(stack, folder, os.O_CREAT | os.O_RDWR if create else os.O_RDONLY)
        fcntl.flock(folder, fcntl.LOCK_EX | (0 if create else fcntl.LOCK_NB))
        verify_profile(directory, profile_identity(folder, lock))
        yield folder, lock


def profile_identity(folder, lock):
    return [[info.st_dev, info.st_ino] for info in (os.fstat(folder), os.fstat(lock))]


def verify_profile(directory, expected):
    # Keep the spelling of native aliases. MiniMax keys its login by path.
    try:
        actual = [directory.stat(), (directory / LOCK).lstat()]
        if [[info.st_dev, info.st_ino] for info in actual] == expected:
            return
    except FileNotFoundError:
        pass
    raise ValueError("MiniMax directory changed during launch. Retry with a stable profile path.")


def claim_byte(lock, start, byte, stop, conflict):
    """Directory flock serializes admission. Probe both sides of the shared byte."""
    for offset, length in ((start, byte - start), (byte + 1, stop - byte - 1)):
        if not length:
            continue  # A zero length lock would reach the end of the file.
        try:
            fcntl.lockf(lock, fcntl.LOCK_EX | fcntl.LOCK_NB, length, offset)
        except BlockingIOError:
            raise AgentBoxError(
                f"MiniMax data directory already in use by agent-box {conflict}. "
                "Finish the other session or choose a separate MINIMAX_DATA_DIR.") from None
        fcntl.lockf(lock, fcntl.LOCK_UN, length, offset)
    fcntl.lockf(lock, fcntl.LOCK_SH | fcntl.LOCK_NB, 1, byte)


def claim_skills(lock, skills):
    # Linux nsfs inodes occupy offsets below 2**32.
    # Claim by device and inode so two paths to the same tree can coexist.
    source = Path(skills) if skills else paths.DEFAULT_AGENTS_DIR / "skills"
    try:
        info = os.fstat(SKILLS_FD) if skills else source.stat()
        identity = f"{info.st_dev}/{info.st_ino}".encode()
    except OSError:
        identity = os.fsencode(source)
    slot = int.from_bytes(hashlib.sha256(identity).digest()[:8], "big") >> 2
    claim_byte(lock, 1 << 32, (1 << 32) + slot, (1 << 32) + (1 << 62),
               "with a different shared skills directory (AGENT_BOX_AGENTS_DIR)")


def idle(lock):
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return True
    except BlockingIOError:
        return False


def profile_idle(directory):
    """A read-only check must never create a lock or wait behind a launch."""
    try:
        with profile_lock(directory, create=False) as (_, lock):
            return idle(lock)
    except FileNotFoundError:
        return True
    except BlockingIOError:
        return False


def selected_directory(args=(), *, environment=None):
    """Accept account aliases outside private workspace profile storage."""
    from . import runtime
    directory = mcode_account.profile_directory(os.environ if environment is None else environment, args)
    if directory.is_symlink():
        try:
            if (runtime.inside_box() and runtime.KEEPER_PATH.is_file()
                    and paths.mcode_profile_name(directory) is not None):
                return directory
            return directory.resolve(strict=True)
        except (OSError, RuntimeError) as exc:
            raise AgentBoxError(f"Cannot resolve MiniMax account directory {directory}: {exc}") from None
    return directory


def check_profile():
    """Exercise both planners without creating files, starting tools or reading credentials."""
    from .runtime import BROWSER_MCP_SERVER_NAME
    directory = selected_directory(environment=mcode_account.configured_environment())
    if directory.is_symlink() or (directory.exists() and not directory.is_dir()):
        raise AgentBoxError(f"MiniMax: expected a regular profile directory at {directory}")
    # Simulate the next idle launch. Existing owned commands can otherwise
    # mask a conflict that would prevent republishing after a crash.
    return directory, reconcile(directory, (BROWSER_MCP_SERVER_NAME, personal_browser.SERVER), HOOK_EVENTS,
                                retiring=True, skills=shared_skills(), check=True)


def apply_profile(directory, folder, names=(), events=(), retiring=True, skills=None, *, only_pending=False, scout=None,
                  preserved=None, active_scout=None, retry=True):
    """An account can be renamed while we hold its lock. Never edit the replacement."""
    from . import runtime
    pinned = Path(f"/proc/self/fd/{folder}")
    try:
        notices = [] if preserved is not None else None
        session = (pinned, names, events, retiring, skills, only_pending, scout, notices, active_scout, retry)
        report = runtime.apply_config(None, mcode_session=session)
    except SharedFileConflict as exc:
        raise SharedFileConflict(str(exc).replace(str(pinned), os.readlink(pinned))) from None
    if preserved is not None:
        preserved.extend(line.replace(str(pinned), str(directory)) for line in notices)
    return [notice.replace(str(pinned), str(directory)) for notice in report]


def cleanup_profile(directory, *, only_pending=False, preserved=None):
    """A stopped box can leave a registration. Never create state during maintenance."""
    try:
        # Opening without O_CREAT distinguishes an absent lock from an
        # inaccessible one even where Path.exists() suppresses both errors.
        with profile_lock(directory, create=False) as (folder, lock):
            if not idle(lock):
                return []
            # Host apply already retries the whole scan. Uninstall stops on a contested file.
            return apply_profile(directory, folder, only_pending=only_pending, preserved=preserved, retry=False)
    except (FileNotFoundError, BlockingIOError):
        return []
    except SharedFileConflict:
        raise
    except (OSError, ValueError) as exc:
        return [f"MiniMax: preserved {directory}: {exc}"]


@contextlib.contextmanager
def _preserve_unavailable(path, report):
    """One unavailable account must not prevent cleanup of independent registrations."""
    try:
        yield
    except OSError as exc:
        if exc.errno not in (errno.ENOENT, errno.ENOTDIR, errno.ELOOP):
            report.append(f"MiniMax: preserved {path}: {exc}")


def _workspace_directories(parent, report):
    # Unlike native aliases, private workspace links are never followed.
    with _preserve_unavailable(parent, report):
        for entry in parent.iterdir():
            with _preserve_unavailable(entry, report):
                if stat.S_ISDIR(entry.lstat().st_mode):
                    yield entry


def cleanup_profiles(state_root, config=None, *, preserved=None):
    """Include named native profiles even if the interrupted launch used --profile."""
    report = []

    def cleanup(directory, *, only_pending=False):
        try:
            report.extend(cleanup_profile(directory, only_pending=only_pending, preserved=preserved))
        except SharedFileConflict as exc:
            exc.add_report(report)
            raise

    try:
        selected = selected_directory(environment=mcode_account.configured_environment(config))
    except AgentBoxError:
        selected = None
    if selected is not None:
        cleanup(selected)
    try:
        for profile in mcode.native_profile_paths():
            # An unselected native alias may point outside the profile tree.
            # Require per-file publication evidence as well as exact ownership.
            with _preserve_unavailable(profile, report):
                if not stat.S_ISDIR(profile.stat().st_mode):
                    continue
                linked = stat.S_ISLNK(profile.lstat().st_mode)
                if linked:
                    profile = Path(os.path.realpath(profile, strict=True))
                if profile != selected:
                    cleanup(profile, only_pending=linked)
    except SharedFileConflict:
        raise
    except OSError as exc:
        report.append(f"MiniMax: preserved native profiles: {exc}")
    try:
        root = paths.mcode_state_root(state_root, "")
        for workspace in _workspace_directories(root, report):
            if re.fullmatch("[0-9a-f]{16}", workspace.name):
                for profile in _workspace_directories(workspace, report):
                    cleanup(profile)
    except SharedFileConflict:
        raise
    except (OSError, AgentBoxError) as exc:
        report.append(f"MiniMax: preserved workspace profiles: {exc}")
    return report


def retire_profile(directory, folder, lock, active_scout):
    """The account and a moved scout directory can have different last observers."""
    last = idle(lock)
    if last or (active_scout.detached(folder) and idle(active_scout.fd)):
        return apply_profile(directory, folder, retiring=last, active_scout=active_scout)
    return []


@contextlib.contextmanager
def registrations(directory, names, events=(), skills=None, *, session=True, launch=None, scout=None, observer=None):
    """Serialize short edits separately from the shared lifetime of overlapping sessions."""
    from .agent_profiles import ScoutDirectory, warn_preserved_edits
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    with profile_lock(directory, create=True) as (folder, lock), contextlib.ExitStack() as stack:
        claim_byte(lock, 0, os.stat("/proc/self/ns/pid").st_ino, 1 << 32, "in another PID namespace")
        if launch is not None:
            launch["account"] = profile_identity(folder, lock)
            os.set_inheritable(lock, True)
        if not session:
            fcntl.flock(folder, fcntl.LOCK_UN)
            yield []
            return
        warn_preserved_edits(folder, directory)
        expected = launch.get("skills_identity") if launch else None
        warning = stack.enter_context(skill_view(skills, launch is not None, expected))
        claim_skills(lock, None if warning else skills)
        retiring = idle(lock)
        if launch is not None and not (names or events or skills or scout):
            # A plain client has no observer to retire a sibling's registrations.
            report = apply_profile(directory, folder) if retiring else []
            fcntl.flock(lock, fcntl.LOCK_UN)
            fcntl.flock(folder, fcntl.LOCK_UN)
            yield report
            return
        fcntl.flock(lock, fcntl.LOCK_SH | fcntl.LOCK_NB)
        installed = False
        try:
            source = SKILLS_VIEW if skills and not warning else None
            lifetime = stack.enter_context(contextlib.ExitStack())
            active_scout = ScoutDirectory(lifetime)
            if not retiring:
                active_scout.join(folder)
            report = apply_profile(directory, folder, names, events, retiring, source, scout=scout,
                                   active_scout=active_scout if retiring else None)
            if warning:
                report.append(warning)
            installed = True
            verify_profile(directory, profile_identity(folder, lock))
            fcntl.flock(folder, fcntl.LOCK_UN)
            try:
                if observer:
                    observer(directory, dict(launch or {}, scout_fd=active_scout.fd))
            except (OSError, ValueError, AgentBoxError) as exc:
                if not scout or names or events or skills:
                    raise
                report.append(f"MiniMax: scout observer unavailable, using managed scouting: {exc}")
            else:
                if observer and scout and active_scout.fd is not None:
                    # Reused profiles bypass publication, including its check
                    # for unattended removal. Gate new and overlapping runs alike.
                    try:
                        supported = atomicio.profile_leases_supported(Path(f"/proc/self/fd/{active_scout.fd}"))
                    except OSError:
                        supported = False
                    if supported:
                        os.environ[mcode.SCOUT_PID] = str(os.getpid())
                    else:
                        report.append("MiniMax: cannot verify file leases, using managed scouting.")
                yield report
                return
        finally:
            fcntl.flock(folder, fcntl.LOCK_EX)
            if installed:
                report.extend(retire_profile(directory, folder, lock, active_scout))

        # Without an observer we must not hold a sibling's registrations
        # alive. Keep the same account and namespace/skill byte locks through exec.
        lifetime.close()
        fcntl.flock(lock, fcntl.LOCK_UN)
        fcntl.flock(folder, fcntl.LOCK_UN)
        yield report


def serve(pid, life, server, browsers, events):
    from .herdr_identity import parent_pid
    children = []
    try:
        # The observer is the provider's direct child. Reparenting also
        # identifies its exit on kernels without pidfd support.
        readers = [server] if life is None else [server, life]
        while os.getppid() == pid:
            ready = select.select(readers, [], [], 1 if life is None else None)[0]
            if life in ready or os.getppid() != pid:
                break
            if server not in ready:
                continue
            peer, _ = server.accept()
            with peer, contextlib.suppress(OSError, ValueError):
                peer.settimeout(2)
                if parent_pid(peer_pid(peer)) != pid or os.getppid() != pid:
                    continue
                with peer.makefile("rb") as stream:
                    line = stream.readline(MCODE_EVENT_LINE_LIMIT + 1)
                if len(line) > MCODE_EVENT_LINE_LIMIT or not line.endswith(b"\n"):
                    continue
                name = line[:-1].decode("ascii")
                kind, _, detail = name.partition(" ")
                session, _, body = detail.partition(" ")
                if kind in events and herdr.conversation(session, "mcode"):
                    # UserPromptSubmit serves both integrations through the same temporary hook.
                    if kind in herdr.EVENTS and "SessionStart" in events:
                        herdr.save_conversation(os.environ[herdr.RUN_ENV].split("/"), session)
                    if kind in NOTICE_EVENTS and "Stop" in events:
                        data = json.loads(body)
                        if isinstance(data, list) and len(data) == 2 and all(isinstance(item, str) for item in data):
                            # A headless provider can exit as soon as its hook returns.
                            # Queue the event on the host before acknowledging it.
                            notify.notify_mcode(kind, *data)
                    peer.sendall(b"1")
                elif name in browsers:
                    peer.settimeout(None)
                    children = [child for child in children if child.poll() is None]
                    env = {k: v for k, v in os.environ.items() if k not in notify.PRIVATE_KEYS}
                    try:
                        children.append(subprocess.Popen(browsers[name], stdin=peer, stdout=peer, env=env))
                    except (OSError, ValueError):
                        peer.sendall(b"0")
                    else:
                        peer.sendall(b"1")
    finally:
        for child in children:
            if child.poll() is None:
                child.terminate()


def session_events(settings, pid):
    events = ()
    if settings["notifications"] and notify.event_granted(os.environ):
        # Headless exec can emit PermissionRequest before continuing on its own.
        events = NOTICE_EVENTS if settings.get("interactive") else ("Stop",)
    if (settings.get("desktop") and re.fullmatch(r"mcode/[0-9a-f]{32}", os.environ.get(herdr.RUN_ENV, ""))
            and os.environ.get(herdr.ROOT_PID_ENV) == str(pid)):
        events += tuple(event for event in herdr.EVENTS if event not in events)
    return events


def watch():
    """A detached observer follows the provider through exec and tmux detach."""
    pid = os.getppid()
    # Release the role descriptor before unlocking the account for the
    # next observer, including when we inherited it before opening the lock.
    with contextlib.ExitStack() as stack, contextlib.ExitStack() as lifetime:
        request = json.load(sys.stdin)
        if request["pid"] != pid:
            return
        browsers = request["browsers"]
        events = session_events(request, pid)
        directory = Path(request["directory"])
        from .agent_profiles import ScoutDirectory
        active_scout = ScoutDirectory(lifetime)
        try:
            # Validate inherited descriptors before opening any other files.
            if (fd := request.get("scout_fd")) is not None:
                if type(fd) is not int or fd < 3 or not stat.S_ISDIR(os.fstat(fd).st_mode):
                    raise AgentBoxError("MiniMax: invalid scout directory")
                lifetime.callback(os.close, fd)
                os.set_inheritable(fd, False)
                active_scout.fd = fd
            try:
                life = pidfd.open_process(pid)
            except OSError:
                life = None
            else:
                stack.callback(os.close, life)
            if os.getppid() != pid:
                return
            server = stack.enter_context(socket.socket(socket.AF_UNIX))
            server.bind(address(pid))
            server.listen()
            folder, lock = stack.enter_context(profile_lock(directory, create=True))
            if profile_identity(folder, lock) != request["account"]:
                raise AgentBoxError("MiniMax directory changed before observer startup")
            if active_scout.fd is None:
                active_scout.join(folder)
            fcntl.flock(folder, fcntl.LOCK_UN)
        except (AgentBoxError, OSError, ValueError) as exc:
            print(json.dumps({"error": str(exc)}), flush=True)
            return
        print("[]", flush=True)
        try:
            serve(pid, life, server, browsers, events)
        finally:
            fcntl.flock(folder, fcntl.LOCK_EX)
            retire_profile(directory, folder, lock, active_scout)


def start_observer(directory, settings):
    from . import runtime
    # Reopening by name here can miss a move between publication and
    # acknowledgement. Only the observer inherits the directory, never mcode.
    fd = settings.get("scout_fd")
    observer = subprocess.Popen([*runtime.helper(), "_mcode-watch"], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                stderr=subprocess.DEVNULL, start_new_session=True,
                                pass_fds=() if fd is None else (fd,))
    with observer.stdin:
        observer.stdin.write(json.dumps({"pid": os.getpid(), "directory": str(directory),
                                         **settings}).encode())
    with observer.stdout:
        if not select.select([observer.stdout], [], [], 10)[0]:
            observer.terminate()
            raise AgentBoxError("timed out waiting for the MiniMax profile")
        line = observer.stdout.readline()
    if not line:
        raise AgentBoxError(f"check MiniMax settings and access to {directory}")
    result = json.loads(line)
    if result != []:
        error = result.get("error") if isinstance(result, dict) else None
        raise AgentBoxError(error or "invalid MiniMax observer acknowledgement")


def scout_models(binary, notices=None):
    """Only publish a role for a compatible CLI and the saved, built-in route."""
    from . import agent_profiles, runtime
    from .external_launch import BASELINE_ENV
    if os.environ.get(BASELINE_ENV) or not os.environ.get("AGENT_BOX_RUNTIME_CONFIG"):
        return None
    workflow = runtime.runtime_config_base().workflow
    if not workflow.enabled or not agent_profiles.mcode_scout(workflow.scout.models):
        return None
    # The box was already checked before launch. Probe the actual host command.
    if binary != mcode.BINARY or not (runtime.inside_box() and runtime.KEEPER_PATH.is_file()):
        probe = {k: os.environ[k] for k in ("PATH", "HOME", "MISE_DATA_DIR", "XDG_DATA_HOME", "XDG_CONFIG_HOME",
                                             "XDG_STATE_HOME", "XDG_CACHE_HOME") if k in os.environ}
        try:
            mcode.probe_version(binary, env=probe | {"MCODE_OFFLINE": "1"})
        except AgentBoxError as exc:
            if notices is not None:
                notices.append(f"Native scout unavailable. {exc}")
            return None
    return workflow.scout.models


def start(options, argv):
    from .runtime import warn
    try:
        directory = selected_directory(argv[1:])
        check_account_location(directory)
        settings = json.loads(options)
        if "agents_dir" in settings:
            if settings["agents_dir"] is None:
                os.environ.pop("AGENT_BOX_AGENTS_DIR", None)
            else:
                os.environ["AGENT_BOX_AGENTS_DIR"] = settings["agents_dir"]
        session = mcode.interactive(argv[1:], batch=True)
        settings["interactive"] = mcode.interactive(argv[1:]) and sys.stdin.isatty() and sys.stdout.isatty()
        skills = settings.get("skills")
        events = session_events(settings, os.getpid())
        os.environ.pop(mcode.SCOUT_PID, None)
        notices = []
        scout = scout_models(argv[0], notices) if session else None
        # A successful exec leaves the claim on the provider. The observer
        # retires registrations after exit. A failed exec unwinds them here.
        with registrations(directory, settings["browsers"], events, skills, session=session, launch=settings,
                           scout=scout, observer=start_observer) as report:
            for notice in (*notices, *report):
                warn(notice)
            for key in notify.PRIVATE_KEYS:
                os.environ.pop(key, None)
            if "replacement" in settings:
                root, expected = settings["replacement"]
                if (not expected or argv[-2:] != ["--session", root]
                        or mcode_account.recovery_policy(Path.cwd(), os.environ, root) != expected):
                    raise AgentBoxError("MiniMax conversation, account or settings changed during Herdr recovery")
            verify_profile(mcode_account.profile_directory(os.environ, argv[1:]), settings["account"])
            mcode.remember_account(os.environ)
            os.execvp(argv[0], argv)
    except (OSError, ValueError, AgentBoxError) as exc:
        raise SystemExit(f"agent-box: cannot start MiniMax safely: {exc}") from None
