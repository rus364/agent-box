"""Local execution locks and launch allocation, never authoritative task state."""
import errno
import fcntl
import hashlib
import json
import os
import re
import stat
from contextlib import ExitStack, contextmanager, suppress
from functools import lru_cache
from pathlib import Path

from .atomicio import atomic_write_json, read_json
from .config import ScoutConfig
from .errors import AgentBoxError
from .migrations import Schema
from .paths import STATE_ROOT, WORKFLOW_STATE


BALANCE_FORMAT = Schema("workflow balance counters")


HANDOFF_DIR_ENV = "AGENT_BOX_HANDOFF_DIR"


def repository_key(root):
    return hashlib.sha256(str(Path(root).resolve()).encode("utf-8", "surrogateescape")).hexdigest()[:24]


def repository_family_key(root, *, common_dir=None, environ=None):
    from .repo_binding import git_dir

    return repository_key(common_dir if common_dir is not None else git_dir(root, common=True, environ=environ))


def family_directory(root, *, common_dir=None, environ=None):
    return Path("families") / repository_family_key(root, common_dir=common_dir, environ=environ)


@lru_cache(maxsize=8)
def _cwd_key(cwd):
    from .repo_binding import repository_root
    return repository_key(repository_root(cwd, fallback=True, require_inside=True))


def checkout_key():
    # A coordinator may cd into another checkout. Its data must stay with that checkout.
    return _cwd_key(Path.cwd()) if os.environ.get(HANDOFF_DIR_ENV) else ""


def scratch(state, key=None):
    key = checkout_key() if key is None else key
    if not key:
        return state
    path = state / "workspaces" / key
    if path.resolve() != state.resolve() / "workspaces" / key:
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


def storage_directories(root):
    """Anchor host maintenance to the opened global store and each real checkout directory."""
    yield root
    with suppress(OSError), open_directory("workspaces", root) as workspaces:
        for name in os.listdir(workspaces):
            if re.fullmatch(r"[0-9a-f]{24}", name):
                with suppress(OSError), open_directory(name, workspaces) as checkout:
                    yield checkout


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
    return [Path("workspaces") / repository_key(root),
            family_directory(root, common_dir=common_dir, environ=environ)]


def checkout_locks(state, root):
    locks = [(root, "work")]
    # A project may raise its scout limit while the session can only read these locks.
    locks.extend((root, f"scout-{index}") for index in range(ScoutConfig.MAX_LIMIT))
    locks.append(("/", "texts"))
    return [_lock_path(state, scope, purpose) for scope, purpose in locks]


def prepare_checkout(state, root, *, default_state=None, common_dir=None, environ=None):
    """Share transfer files for this checkout. Locks keep their existing inodes across runtimes."""
    roots = checkout_directories(root, common_dir=common_dir, environ=environ)
    for relative in [Path("."), Path("locks"), *(path.parent for path in roots), *roots]:
        with owned_storage_directory(state / relative, state, default_state, create=True):
            pass
    for path in checkout_locks(state, root):
        with _open_lock(path, read_only=True):
            pass
    return roots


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


@contextmanager
def lock(scope, purpose, *, blocking=False, state=None, handoff=False):
    """Yield all locked descriptors so a child can retain the same reservation.

    A None scope shares one lock across different host and box mount paths.
    """
    state = state or WORKFLOW_STATE
    path = _lock_path(state, scope, purpose)
    key = checkout_key() if handoff else ""
    wait = 0 if blocking else fcntl.LOCK_NB
    with ExitStack() as locks:
        fd = locks.enter_context(_open_lock(path, read_only=bool(key)))
        descriptors = [fd]
        try:
            if key:
                # Earlier runtimes and protected actions take this inode exclusively. A shared
                # lock fences them on NFS too. Scoped peers serialize on their own writable inode.
                fcntl.flock(fd, fcntl.LOCK_SH | wait)
                directory = scratch(state, key if scope == "/" else repository_key(scope))
                fd = locks.enter_context(_open_lock(directory / f".{path.name}"))
                descriptors.append(fd)
            fcntl.flock(fd, fcntl.LOCK_EX | wait)
        except BlockingIOError:
            reason = f"Another local {purpose} operation owns {scope}"
            if purpose == "work":
                reason += (". A managed worker can still hold the lock after its launcher exits. "
                           "Wait for the original execution if available. Once the lock is free, inspect the checkout "
                           "and reconcile any changes before delegating again.")
            raise AgentBoxError(reason) from None
        yield tuple(descriptors)


def _family_lock_path(root, resource, key, state, *, create=True):
    state = (state or WORKFLOW_STATE).resolve()
    family = state / family_directory(root)
    for directory in (state, family.parent, family):
        # A scoped session may create children only inside the prepared family grant.
        with owned_storage_directory(directory, state, None, create=create and not directory.exists()):
            pass
    name = hashlib.sha256(key.encode("utf-8", "surrogateescape")).hexdigest()[:24]
    return family / f"{resource}-{name}.lock"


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
