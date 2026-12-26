"""Local execution locks and launch allocation, never authoritative task state."""
import errno
import fcntl
import hashlib
import json
import os
import re
import stat
from contextlib import ExitStack, contextmanager, suppress
from contextvars import ContextVar
from datetime import datetime, timezone
from functools import lru_cache
from pathlib import Path

from .atomicio import atomic_write_json, read_json
from .config import ScoutConfig
from .errors import AgentBoxError
from .migrations import Schema
from .paths import MANAGED_WORKTREES, STATE_ROOT, WORKFLOW_STATE


BALANCE_FORMAT = Schema("workflow balance counters")


HANDOFF_DIR_ENV = "AGENT_BOX_HANDOFF_DIR"
CHECKOUT_HASH = r"[0-9a-f]{24}"
CHECKOUT_KEY = rf"(?:{CHECKOUT_HASH}\.)?{CHECKOUT_HASH}"
_CHECKOUT_CONTEXT = ContextVar("workflow_checkout", default=None)
_WORK_LOCK_NOTE = ContextVar("workflow_work_lock_note", default=None)
_COMMON_DIRS = ContextVar("workflow_common_dirs", default=None)


def repository_key(root):
    return hashlib.sha256(str(Path(root).resolve()).encode("utf-8", "surrogateescape")).hexdigest()[:24]


@contextmanager
def one_command():
    """Ask Git once per command which repository a checkout belongs to.

    Every record, lock and receipt path starts with that answer, and heads and
    branches move while a checkout's shared Git directory does not. The memory
    ends with the command: a later one may find another repository at the path.
    """
    token = _COMMON_DIRS.set({})
    try:
        yield
    finally:
        _COMMON_DIRS.reset(token)


def common_git_dir(root, *, environ=None):
    from .repo_binding import git_dir

    # A caller's own environment can point Git elsewhere, so only the process's is remembered.
    known = None if environ is not None else _COMMON_DIRS.get()
    if known is None:
        return git_dir(root, common=True, environ=environ)
    path = os.path.abspath(root)
    if path not in known:
        known[path] = git_dir(root, common=True)
    return known[path]


def repository_family_key(root, *, common_dir=None, environ=None):
    return repository_key(common_dir if common_dir is not None else common_git_dir(root, environ=environ))


def family_directory(root, *, common_dir=None, environ=None):
    return Path("families") / repository_family_key(root, common_dir=common_dir, environ=environ)


@lru_cache(maxsize=8)
def _cwd_key(cwd):
    from .repo_binding import repository_root
    return repository_key(repository_root(cwd, fallback=True, require_inside=True))


def _in_worktree_directory(path):
    layout = MANAGED_WORKTREES.parts
    return any(parent.parts[-len(layout):] == layout for parent in path.parents)


def managed_checkout_key(root, common_dir):
    """Keep a planned checkout addressable before Git creates it."""
    return f"{repository_key(common_dir)}.{repository_key(root)}"


def managed_main_checkout(root, *, environ=None):
    """Find the main checkout for a registered managed task worktree."""
    marker = root / ".git"
    if not _in_worktree_directory(root) or marker.is_symlink() or not marker.is_file():
        return None

    from .git_workflow import task_worktree, worktree_inventory, worktree_location_task

    main, worktrees = worktree_inventory(root, environ=environ)
    branch = worktrees.get(root)
    if branch is None:
        # A rebase or bisect leaves HEAD detached while existing sessions still own checkout locks.
        if root not in worktrees or worktree_location_task(main, root) is None or root.resolve() != root:
            return None
    else:
        path, ownership = task_worktree(branch, main, worktrees)
        if path != root or ownership != "managed":
            return None
    return main


def managed_storage_key(root, *, common_dir=None, environ=None):
    """Put only registered task worktrees inside the family grant."""
    if managed_main_checkout(root, environ=environ) is None:
        return None
    return managed_checkout_key(root, common_dir if common_dir is not None else common_git_dir(root, environ=environ))


def checkout_storage_key(root, *, common_dir=None, environ=None):
    return managed_storage_key(root, common_dir=common_dir, environ=environ) or repository_key(root)


@contextmanager
def checkout_context(root):
    """Use the resolved task checkout for handoff storage without changing the caller's cwd."""
    token = _CHECKOUT_CONTEXT.set(root)
    try:
        yield
    finally:
        _CHECKOUT_CONTEXT.reset(token)


def checkout_key():
    if (root := _CHECKOUT_CONTEXT.get()) is not None:
        return managed_storage_key(root) or (repository_key(root) if os.environ.get(HANDOFF_DIR_ENV) else "")
    # Resolve the current checkout because a coordinator can change directories after launch.
    cwd = Path.cwd()
    if _in_worktree_directory(cwd):
        from .repo_binding import repository_root
        if key := managed_storage_key(repository_root(cwd, fallback=True, require_inside=True)):
            return key
    return _cwd_key(cwd) if os.environ.get(HANDOFF_DIR_ENV) else ""


def checkout_directory(key):
    family, _, checkout = key.rpartition(".")
    if family:
        return Path("families") / family / "worktrees" / checkout
    return Path("workspaces") / checkout


def scratch(state, key=None):
    key = checkout_key() if key is None else key
    if not key:
        return state
    relative = checkout_directory(key)
    path = state / relative
    if path.resolve() != state.resolve() / relative:
        raise AgentBoxError(f"Refusing a linked workflow storage directory: {path}")
    return path


@contextmanager
def open_directory(path, parent=None):
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent)
    try:
        yield fd
    finally:
        os.close(fd)


@contextmanager
def owned_storage_directory(path, state, default_state, *, create=False):
    """Tighten agent-box directories left writable by a shared umask, preserving custom roots."""
    try:
        resolved = path.resolve()
    except (RuntimeError, OSError) as exc:
        raise AgentBoxError(f"Cannot resolve workflow storage directory {path}: {exc}") from exc
    if resolved != path.absolute():
        raise AgentBoxError(f"Refusing a linked workflow storage directory: {path}")
    if create:
        path.mkdir(mode=0o700, parents=True, exist_ok=True)
    with open_directory(path) as fd:
        info = os.fstat(fd)
        if info.st_uid != os.getuid():
            raise AgentBoxError(f"Workflow storage belongs to another user: {path}")
        if info.st_mode & 0o022:
            if path == state and state != (default_state or STATE_ROOT / "workflow"):
                raise AgentBoxError(f"Custom workflow storage is writable by other users: {path}")
            os.fchmod(fd, stat.S_IMODE(info.st_mode) & ~0o022)
        yield fd


def _storage_children(root, directory):
    with suppress(OSError), open_directory(directory, root) as parent:
        for name in os.listdir(parent):
            if re.fullmatch(CHECKOUT_HASH, name):
                with suppress(OSError), open_directory(name, parent) as child:
                    yield child


def storage_directories(root):
    """Anchor maintenance to opened directories, including retired task worktrees."""
    yield root
    yield from _storage_children(root, "workspaces")
    for family in _storage_children(root, "families"):
        yield from _storage_children(family, "worktrees")


def _lock_path(state, scope, purpose):
    key = "global" if scope is None else repository_key(scope)
    return state / "locks" / f"{key}-{purpose}.lock"


@contextmanager
def _open_lock(path, *, read_only=False, create=True):
    flags = (os.O_RDONLY if read_only else os.O_RDWR) | os.O_NOFOLLOW | os.O_NONBLOCK
    try:
        fd = os.open(path, flags)
    except FileNotFoundError:
        if not create:
            raise
        if not path.parent.exists():
            path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        fd = os.open(path, flags | os.O_CREAT, 0o600)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_nlink != 1:
            raise AgentBoxError(f"Expected an owned regular workflow lock: {path}")
        yield fd
    finally:
        os.close(fd)


def checkout_directories(root, *, common_dir=None, environ=None):
    key = checkout_storage_key(root, common_dir=common_dir, environ=environ)
    return [checkout_directory(key), family_directory(root, common_dir=common_dir, environ=environ)]


def checkout_locks(state, root, *, managed=False):
    if managed:
        # Managed checkout locks can be created inside the existing family grant.
        return [_lock_path(state, "/", "texts")]
    locks = [(root, "work")]
    # A project may raise its scout limit while the session can only read these locks.
    locks.extend((root, f"scout-{index}") for index in range(ScoutConfig.MAX_LIMIT))
    locks.append(("/", "texts"))
    return [_lock_path(state, scope, purpose) for scope, purpose in locks]


def prepare_checkout(state, root, *, default_state=None, common_dir=None, environ=None):
    """Share transfer files for this checkout. Locks keep their existing inodes across runtimes."""
    checkout, family = checkout_directories(root, common_dir=common_dir, environ=environ)
    directories = [Path("."), Path("locks"), family.parent, family, checkout.parent, checkout]
    for relative in dict.fromkeys(directories):
        with owned_storage_directory(state / relative, state, default_state, create=True):
            pass
    for path in checkout_locks(state, root, managed=checkout.is_relative_to(family)):
        with _open_lock(path, read_only=True):
            pass
    return [checkout, family]


def weighted_turn(weights, credits):
    """Smooth weighted round-robin over whole weights; input order breaks ties."""
    for vendor, weight in weights.items():
        credits[vendor] = credits.get(vendor, 0) + weight
    winner = max(weights, key=credits.__getitem__)
    credits[winner] -= sum(weights.values())
    return winner


def _balance_keys(data):
    """Validate every key before a write, including allocations unused by this launch."""
    data = BALANCE_FORMAT.prepare(data)
    keys = data.get("keys")
    if set(data) != {"format_version", "keys"} or not isinstance(keys, dict):
        raise ValueError("expected a keys object")
    for key, entry in keys.items():
        role, _, tier = key.partition(":")
        if (role not in ("worker", "reviewer", "sync", "scout")
                or tier not in (("none",) if role == "scout" else ("none", "1", "2", "3"))
                or not isinstance(entry, dict) or set(entry) != {"weights", "credits"}):
            raise ValueError("invalid role/tier entry")
        weights, credits = entry.get("weights"), entry.get("credits")
        if (not isinstance(weights, dict) or len(weights) < 2 or not isinstance(credits, dict)
                or weights.keys() != credits.keys()
                or any(not name or type(weight) is not int or weight <= 0 for name, weight in weights.items())
                or any(type(credit) is not int for credit in credits.values())):
            raise ValueError("invalid weights or credits")
    return keys


def balance_vendor(role, tier, weights):
    """Consume one global turn for this role/tier, resetting only changed eligible weights."""
    path = WORKFLOW_STATE / "balance.json"
    with lock(None, "balance", blocking=True):
        try:
            if path.is_symlink():
                raise ValueError("refusing a symlink")
            try:
                data = read_json(path)
            except FileNotFoundError:
                data = {"format_version": BALANCE_FORMAT.version, "keys": {}}
            keys = _balance_keys(data)
        except (OSError, ValueError, AgentBoxError) as exc:
            raise AgentBoxError(f"Cannot read workflow balance counters {path}: {exc}; nothing written") from None
        key = f"{role}:{tier if tier is not None else 'none'}"
        previous = keys.get(key, {})
        credits = previous.get("credits", {}) if previous.get("weights") == weights else {}
        winner = weighted_turn(weights, credits)
        keys[key] = {"weights": dict(weights), "credits": credits}
        try:
            atomic_write_json(path, {"format_version": BALANCE_FORMAT.version, "keys": keys}, mode=0o600)
        except (OSError, ValueError) as exc:
            raise AgentBoxError(f"Cannot write workflow balance counters {path}: {exc}") from None
        return winner


class BusyWorkflowLock(AgentBoxError):
    """A live operation still owns the reservation."""


def _work_note_path(path):
    return path.with_suffix(".holder")


def _write_work_note(path, note):
    # Diagnostic metadata must never interfere with a valid reservation.
    with suppress(OSError):
        atomic_write_json(_work_note_path(path), note, mode=0o600)


def note_work_child(pid):
    if holder := _WORK_LOCK_NOTE.get():
        path, note = holder
        _write_work_note(path, {**note, "child_pid": pid})


def _clear_work_note(path):
    # A managed child may still own the inherited lock. Leave its note available
    # until the lock is free, when readers ignore it and the next owner overwrites it.
    with suppress(AgentBoxError, OSError), _open_lock(path, create=False) as fd:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        _work_note_path(path).unlink(missing_ok=True)


def _read_work_note(path):
    with suppress(AgentBoxError, OSError, ValueError):
        with _open_lock(_work_note_path(path), read_only=True, create=False) as fd:
            note = json.loads(os.pread(fd, 4096, 0))
        if (isinstance(note, dict) and isinstance(note.get("pid"), int)
                and isinstance(note.get("operation"), str) and isinstance(note.get("started"), str)):
            return note
    return None


def _locked_work_holder(path):
    try:
        with ExitStack() as locks:
            try:
                # NFS needs a writable descriptor for an exclusive probe.
                fd = locks.enter_context(_open_lock(path, create=False))
            except OSError as exc:
                if not isinstance(exc, PermissionError) and exc.errno != errno.EROFS:
                    raise
                fd = locks.enter_context(_open_lock(path, read_only=True, create=False))
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except FileNotFoundError:
        return None
    except BlockingIOError:
        return _read_work_note(path) or "unknown"
    return None


def work_lock_holder(scope, common_dir=None, *, state=None):
    """Pass the common Git directory for managed checkouts, including missing ones."""
    state = state or WORKFLOW_STATE
    path = _lock_path(state, scope, "work")
    if common_dir is not None:
        path = scratch(state, managed_checkout_key(scope, common_dir)) / f".{path.name}"
    return _locked_work_holder(path)


def _contended_work_holder(path, fd, state, handoff_scope):
    if handoff_scope is not None:
        # A scoped worker holds the primary inode shared and records its note beside the second inode.
        try:
            fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
        except BlockingIOError:
            pass
        else:
            workspace = scratch(state, repository_key(handoff_scope))
            return _locked_work_holder(workspace / f".{path.name}")
    return _read_work_note(path)


def _pid_namespace():
    # A box and the host share workflow state but not process IDs.
    try:
        return os.readlink("/proc/self/ns/pid")
    except OSError:
        return None


def _work_contention_hint(note):
    worker_hint = ("A managed Codex worker normally exits within seconds after its launcher dies. "
                   "A worker may leave uncommitted edits. ")
    if not isinstance(note, dict):
        return (f". {worker_hint}Wait for the original execution if available. Once the lock is free, "
                "inspect the checkout and reconcile any changes before delegating again.")
    task, operation = note.get("task"), note["operation"]
    activity = f"task {task} running {operation}" if isinstance(task, str) else f"operation {operation}"
    child = note.get("child_pid")
    pids = f"launcher PID {note['pid']}"
    namespace = note.get("pid_namespace")
    foreign = isinstance(namespace, str) and namespace != _pid_namespace()
    if foreign:
        pids += " in another PID namespace, such as a workspace box"
    if isinstance(child, int) and child > 0:
        pids += f", child PID {child}"
        where = " from the session that launched it" if foreign else ""
        recovery = f"If the launcher has exited and child PID {child} is still running, wait for it or stop it{where}. "
    else:
        recovery = ""
    return (f". The lock is held by {activity} ({pids}). "
            f"Wait for its command or managed worker to finish. "
            f"{worker_hint if operation == 'delegate worker' else ''}{recovery}"
            "Once the lock is free, inspect the checkout and reconcile any changes before retrying.")


@contextmanager
def lock(scope, purpose, *, blocking=False, state=None, handoff=False, managed_key=None, task=None,
         operation=None, work_task=None):
    """Yield all locked descriptors so a child can retain the same reservation.

    A None scope shares one lock across different host and box mount paths.
    """
    state = state or WORKFLOW_STATE
    if task is not None or purpose == "review-result":
        path = _family_lock_path(scope, purpose, task or "", state)
    else:
        path = _lock_path(state, scope, purpose)
        if (managed_key is None and scope is not None
                and (purpose == "work" or purpose.startswith("scout-"))):
            managed_key = managed_storage_key(Path(scope))
        if managed_key:
            path = scratch(state, managed_key) / f".{path.name}"
    key = checkout_key() if handoff and not managed_key else ""
    wait = 0 if blocking else fcntl.LOCK_NB
    with ExitStack() as notes, ExitStack() as locks:
        fd = locks.enter_context(_open_lock(path, read_only=bool(key)))
        descriptors = [fd]
        try:
            if key:
                # Earlier runtimes and protected actions take this inode exclusively. A shared
                # lock fences them on NFS too. Scoped peers serialize on their own writable inode.
                fcntl.flock(fd, fcntl.LOCK_SH | wait)
                directory = scratch(state, key if scope == "/" else repository_key(scope))
                path = directory / f".{path.name}"
                fd = locks.enter_context(_open_lock(path))
                descriptors.append(fd)
            fcntl.flock(fd, fcntl.LOCK_EX | wait)
        except BlockingIOError:
            holder = f"task {task}" if task is not None else scope
            reason = f"Another local {purpose} operation owns {holder}"
            if purpose == "work":
                note = None
                with suppress(AgentBoxError, OSError, RuntimeError):
                    handoff_scope = scope if not key and not managed_key else None
                    note = _contended_work_holder(path, fd, state, handoff_scope)
                reason += _work_contention_hint(note)
            raise BusyWorkflowLock(reason) from None
        if purpose == "work":
            note = {"pid": os.getpid(), "operation": operation or purpose,
                    "started": datetime.now(timezone.utc).isoformat(timespec="seconds")}
            if work_task is not None:
                note["task"] = str(work_task)
            if namespace := _pid_namespace():
                note["pid_namespace"] = namespace
            _write_work_note(path, note)
            notes.callback(_clear_work_note, path)
            locks.callback(_WORK_LOCK_NOTE.reset, _WORK_LOCK_NOTE.set((path, note)))
        yield tuple(descriptors)


def _family_lock_path(root, resource, key, state, *, create=True):
    state = (state or WORKFLOW_STATE).resolve()
    family = state / family_directory(root)
    for directory in (state, family.parent, family):
        # A scoped session may create children only inside the prepared family grant.
        with owned_storage_directory(directory, state, None, create=create and not directory.exists()):
            pass
    return _family_lock_file(family, resource, family_lock_key(key))


def family_lock_key(key):
    return hashlib.sha256(key.encode("utf-8", "surrogateescape")).hexdigest()[:24]


def _family_lock_file(family, resource, key):
    return family / f"{resource}-{key}.lock"


def review_lock_held(family, task_key):
    """Probe the existing execution lock without waiting or creating an inode."""
    try:
        with _open_lock(_family_lock_file(family, "review", task_key), create=False) as fd:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except FileNotFoundError:
        return False
    except (OSError, AgentBoxError):
        return True
    return False


def _holder(fd):
    try:
        note = json.loads(os.pread(fd, 4096, 0))
        if isinstance(note["task"], str) and isinstance(note["operation"], str):
            return f"task {note['task']} ({note['operation']})"
    except (OSError, ValueError, KeyError, TypeError):
        pass
    return "another workflow operation"


@contextmanager
def _family_lock(root, resource, key, task, operation, *, blocking=False, state=None):
    label = f"target refs/heads/{key}" if resource == "target" else f"task {key}"
    read_only = False
    with ExitStack() as locks:
        try:
            fd = locks.enter_context(_open_lock(_family_lock_path(root, resource, key, state)))
        except OSError as exc:
            denied = isinstance(exc, PermissionError) or exc.errno in (errno.EROFS, errno.EACCES)
            if resource != "description" or not denied:
                raise
            read_only = True
            try:
                path = _family_lock_path(root, resource, key, state, create=False)
                fd = locks.enter_context(_open_lock(path, read_only=True, create=False))
            except OSError:
                # If the sandbox denies the workflow store, tracker revision checks still apply.
                yield ()
                return
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | (0 if blocking else fcntl.LOCK_NB))
        except BlockingIOError:
            raise AgentBoxError(
                f"Workflow {label} is held by {_holder(fd)}. Wait for the original execution, "
                "including any managed child still running after its launcher exited. "
                "Once free, inspect Git and the tracker before retrying."
            ) from None
        except OSError:
            if not read_only:
                raise
            # NFS refuses an exclusive lock on a read-only descriptor; revision checks still apply.
            yield ()
            return
        if not read_only:
            # Keep the note on the inherited inode so it survives launcher loss. Only flock owns exclusion.
            note = json.dumps({"task": task, "operation": operation}).encode()
            os.pwrite(fd, note, 0)
            os.ftruncate(fd, len(note))
        yield (fd,)


def task_lock(root, task, operation, *, holder_task=None, state=None):
    """Reserve a task across worktrees and yield descriptors for managed handoff."""
    return _family_lock(root, "task", task, holder_task or task, operation, state=state)


def target_lock(root, target, task, operation, *, state=None):
    """Reserve the shared destination after taking the task and checkout locks and reading the task."""
    return _family_lock(root, "target", target, task, operation, state=state)


def sync_record_lock(root, task, *, state=None):
    """Serialize short receipt updates independently of a managed sync's lifetime."""
    return _family_lock(root, "sync-record", task, task, "plan sync record", blocking=True, state=state)


def ensure_description_lock(root, task, *, state=None):
    """Prepare the inode a native sync agent can lock with read-only store access."""
    with _open_lock(_family_lock_path(root, "description", task, state)):
        pass


def description_update_lock(root, task, *, state=None):
    """Keep the revision check and replacement together for a shared tracker task."""
    return _family_lock(root, "description", task, task, "tracker description update", blocking=True, state=state)


@contextmanager
def scout_slot(scope, limit):
    """Independent read-only scouting can overlap without sharing a worker slot."""
    with ExitStack() as slot:
        for index in range(limit):
            try:
                descriptors = slot.enter_context(lock(scope, f"scout-{index}", handoff=True))
            except AgentBoxError:
                continue
            yield descriptors
            return
    raise AgentBoxError(f"All {limit} local scout slots are busy")
