"""Small atomic file I/O helpers shared across the package."""
from __future__ import annotations

import contextlib
import errno
import fcntl
import json
import os
import re
import secrets
import signal
import stat
import tempfile
import time
from collections.abc import Callable, Iterable
from pathlib import Path
from typing import Any, BinaryIO

from .errors import AgentBoxError, SharedFileConflict


def read_json(path: Path) -> Any:
    with path.open(encoding="utf-8") as f:
        return json.load(f)


def read_owned_file(directory, name):
    # Bind to the admitted directory and refuse links and special files even
    # when another process replaces an entry during this read.
    try:
        fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
    except FileNotFoundError:
        return None
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(stream.fileno())
        limit = 1024 * 1024
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_nlink != 1:
            raise ValueError
        data = stream.read(limit + 1)
        if len(data) > limit or os.fstat(stream.fileno()).st_ctime_ns != info.st_ctime_ns:
            raise ValueError
        return data


def read_owned_path(path):
    """A box can replace its own state files. A link or a FIFO must not hold up the host."""
    directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
    try:
        data = read_owned_file(directory, path.name)
    except ValueError:
        raise ValueError(f"unsafe or changing file {path}") from None
    finally:
        os.close(directory)
    if data is None:
        raise FileNotFoundError(path)
    return data


def write_owned_file(dir_fd, name, data, mode=0o600):
    """Atomically write a file strictly inside an already-opened directory fd."""
    tmp_name = f".agent-box.tmp.{secrets.token_hex(8)}"
    fd = os.open(tmp_name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, mode, dir_fd=dir_fd)
    try:
        with os.fdopen(fd, "wb") as stream:
            os.fchmod(stream.fileno(), mode)
            stream.write(data)
            stream.flush()
        os.replace(tmp_name, name, src_dir_fd=dir_fd, dst_dir_fd=dir_fd)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp_name, dir_fd=dir_fd)
        raise


def read_shared_file(path, *, allow_link=False, preserve_special=False):
    """Read a pinned regular settings file and distinguish conflict from initial absence."""
    try:
        before = path.lstat()
    except FileNotFoundError:
        return None, None
    linked = allow_link and stat.S_ISLNK(before.st_mode)
    if not linked and not stat.S_ISREG(before.st_mode):
        if preserve_special:
            return None, before
        raise ValueError(f"non-regular settings file {path}")
    conflict = f"{path} changed during apply; retry"
    try:
        fd = os.open(path, os.O_PATH if linked else os.O_PATH | os.O_NOFOLLOW)
        try:
            opened = os.fstat(fd)
            if not linked and not os.path.samestat(before, opened):
                raise SharedFileConflict(conflict)
            if not stat.S_ISREG(opened.st_mode):
                raise ValueError(f"non-regular settings file {path}")
            content = Path(f"/proc/self/fd/{fd}").read_bytes()
            current = path.lstat()
            if (not os.path.samestat(before, current) or current.st_mode != before.st_mode
                    or current.st_ctime_ns != before.st_ctime_ns):
                raise SharedFileConflict(conflict)
            return content, before
        finally:
            os.close(fd)
    except FileNotFoundError as exc:
        if linked and path.is_symlink():
            raise ValueError(f"cannot read linked settings file {path}: {exc.strerror}") from exc
        raise SharedFileConflict(conflict) from None
    except OSError as exc:
        if linked:
            raise ValueError(f"cannot read linked settings file {path}: {exc.strerror}") from exc
        raise OSError(exc.errno, exc.strerror, str(path)) from exc


def retire_temporary_writes(directory: Path, *, min_age: int = 86400) -> bool:
    """A killed writer leaves a file; its kernel lock distinguishes it from a slow live writer."""
    removed = False
    cutoff = time.time() - min_age
    for path in directory.glob(".agent-box.tmp.*"):
        if not re.fullmatch(r"\.agent-box\.tmp\.[a-z0-9_]{8}", path.name):
            continue
        fd = None
        try:
            before = path.lstat()
            if not stat.S_ISREG(before.st_mode) or (min_age and before.st_mtime >= cutoff):
                continue
            fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            current = path.lstat()
            if (current.st_dev, current.st_ino) == (os.fstat(fd).st_dev, os.fstat(fd).st_ino):
                path.unlink()
                removed = True
        except OSError:
            # Cleanup is best-effort; a locked or concurrently replaced file belongs to its writer.
            pass
        finally:
            if fd is not None:
                os.close(fd)
    return removed


def atomic_write_bytes(path: Path, data: bytes, mode: int | None = None) -> None:
    atomic_write_chunks(path, (data,), mode)


def atomic_write_chunks(path: Path, chunks: Iterable[bytes], mode: int | None = None) -> None:
    def write(stream):
        for chunk in chunks:
            stream.write(chunk)

    atomic_write_file(path, write, mode)


def atomic_write_file(path: Path, write: Callable[[BinaryIO], None], mode: int | None = None,
                      *, before_replace: Callable[[], None] | None = None, exclusive=False) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
    try:
        # Close the creation-to-lock gap without adding a persistent lock file per target.
        fcntl.flock(directory, fcntl.LOCK_EX)
        retire_temporary_writes(path.parent)
        fd, name = tempfile.mkstemp(prefix=".agent-box.tmp.", dir=path.parent)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
        except BaseException:
            os.close(fd)
            os.unlink(name)
            raise
    finally:
        os.close(directory)
    tmp = Path(name)
    try:
        with os.fdopen(fd, "wb") as f:
            write(f)
            f.flush()
            os.fsync(f.fileno())
            if mode is not None:
                os.fchmod(f.fileno(), mode)
            if before_replace is not None:
                before_replace()
            if exclusive:
                _rename_shared_file(tmp, path, exchange=False)
            else:
                os.replace(tmp, path)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise


def atomic_write_text(path: Path, text: str, mode: int | None = None) -> None:
    atomic_write_bytes(path, text.encode("utf-8"), mode)


def json_bytes(value: Any, *, compact=False) -> bytes:
    data = json.dumps(value, ensure_ascii=False, sort_keys=True, indent=None if compact else 2,
                      separators=(",", ":") if compact else None) + "\n"
    # Escape filesystem surrogates inside JSON strings while keeping ordinary Unicode readable.
    return data.encode("utf-8", "backslashreplace")


def atomic_write_json(path: Path, value: Any, mode: int | None = None,
                      *, before_replace: Callable[[], None] | None = None, exclusive=False) -> None:
    data = json_bytes(value)

    def write(stream):
        stream.write(data)

    atomic_write_file(path, write, mode, before_replace=before_replace, exclusive=exclusive)


def _invalid_json_constant(value):
    raise ValueError(f"invalid JSON constant {value}")


def _registry_float(raw):
    from decimal import Decimal, InvalidOperation
    number = float(raw)
    try:
        if Decimal.from_float(number).is_finite() and Decimal(str(number)) == Decimal(raw):
            return number
    except InvalidOperation:
        pass
    raise ValueError("numeric value cannot be rewritten losslessly")


def _unique(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate JSON key")
        result[key] = value
    return result


def _check_shared_json_depth(value, remaining=128):
    # CPython can decode far deeper trees than an indented rewrite can safely fit in memory.
    if isinstance(value, (dict, list)):
        if not remaining:
            raise ValueError("JSON nesting is too deep to rewrite safely")
        for child in value.values() if isinstance(value, dict) else value:
            _check_shared_json_depth(child, remaining - 1)


def parse_shared_json(original):
    try:
        value = json.loads(original, object_pairs_hook=_unique, parse_constant=_invalid_json_constant, parse_float=_registry_float)
        _check_shared_json_depth(value)
    except RecursionError:
        raise ValueError("JSON nesting is too deep to rewrite safely") from None
    return value


def _rename_shared_file(source, path, *, exchange):
    import ctypes
    libc = ctypes.CDLL(None, use_errno=True)
    a, b = os.fsencode(source), os.fsencode(path)
    if hasattr(libc, "renameat2"):
        flags = 2 if exchange else 1  # RENAME_EXCHANGE or RENAME_NOREPLACE
        result = libc.renameat2(-100, a, -100, b, flags)  # AT_FDCWD
    elif hasattr(libc, "renamex_np"):
        flags = 2 if exchange else 4  # Darwin RENAME_SWAP or RENAME_EXCL
        result = libc.renamex_np(a, b, flags)
    else:
        raise AgentBoxError("Cannot safely update a shared file: atomic file exchange is unavailable")
    if result:
        err = ctypes.get_errno()
        raise OSError(err, os.strerror(err), str(path))


def retire_shared_symlink(path, owned):
    """Pin the inspected link. A concurrent save belongs back at its original name."""
    try:
        fd = os.open(path, os.O_PATH | os.O_NOFOLLOW)
    except FileNotFoundError:
        return
    try:
        original = os.fstat(fd)
        if not stat.S_ISLNK(original.st_mode) or not owned(os.readlink("", dir_fd=fd)):
            return
        _retire_shared_entry(path, lambda claimed: os.path.samestat(original, claimed.lstat()))
    finally:
        os.close(fd)


def _report_retained_profile(path, messages):
    messages.append(f"File leases unavailable. Check for late editor writes before deleting {path}")


def _restore_claim(claimed, path):
    if stat.S_ISREG(claimed.lstat().st_mode):
        _publish_new_file(claimed, path)
        claimed.unlink(missing_ok=True)
    else:
        _rename_shared_file(claimed, path, exchange=False)


def _retire_shared_entry(path, matches, *, retain=None, replacement=None, profile=False):
    """Only unlink the verified entry in a private directory. Never overwrite a later save."""
    directory = Path(tempfile.mkdtemp(prefix=".agent-box-retire-", dir=path.parent))
    claimed = directory / (path.name if retain is None else path.name + ".saved")
    try:
        if profile:
            _require_exclusive_creation(directory, path)
        try:
            os.rename(path, claimed)
        except FileNotFoundError:
            return False
        try:
            if matches(claimed):
                if replacement is not None:
                    # Without exchange the public name is briefly vacant.
                    # A racing editor keeps it, even on publication failure.
                    try:
                        _publish_new_file(replacement, path)
                    except (OSError, AgentBoxError):
                        _restore_claim(claimed, path)
                        return False
                if retain is None:
                    claimed.unlink()
                else:
                    _report_retained_profile(claimed, retain)
                return True
            _restore_claim(claimed, path)
            return False
        except (OSError, AgentBoxError) as exc:
            raise SharedFileConflict(f"Check {path} and recover the entry at {claimed}: {exc}") from None
    finally:
        if not os.path.lexists(claimed):
            directory.rmdir()


def profile_leases_supported(parent):
    """Probe a private inode on this mount so an actual editor cannot affect the result."""
    with tempfile.TemporaryDirectory(dir=parent) as root:
        probe = Path(root) / "probe"
        probe.touch(mode=0o600)
        return _can_discard_profile(probe, probe.stat(), b"", _shared_attributes(probe))


def retire_shared_file(path, original, original_stat, *, recoveries=None):
    conflict = f"{path} changed or could still be open for writing; close editors and retry removal"
    attributes = _snapshot_attributes(path, original_stat, conflict)
    retain = recoveries if recoveries is not None and not profile_leases_supported(path.parent) else None
    matches = _can_discard_profile if retain is None else _matches_exchanged_file
    if not _retire_shared_entry(path, lambda claimed: matches(
            claimed, original_stat, original, attributes), retain=retain, profile=True):
        raise SharedFileConflict(conflict)


def _exchange_files(staged, path):
    """Exchange both names atomically so an editor's last-second save stays recoverable."""
    _rename_shared_file(staged, path, exchange=True)


def _publish_new_file(staged, path):
    try:
        os.link(staged, path)
    except FileExistsError:
        raise
    except OSError:
        # Some mounts deny hard links but still support exclusive rename.
        _rename_shared_file(staged, path, exchange=False)


def _require_exclusive_creation(directory, path):
    # Losing exchange may also mean losing exclusive rename. Prove the
    # replacement can take a vacant name before moving the current profile.
    with tempfile.TemporaryDirectory(dir=path.parent) as root:
        source = Path(root) / "probe"
        source.touch(mode=0o600)
        target = directory / "probe"
        try:
            _publish_new_file(source, target)
        except (OSError, AgentBoxError) as exc:
            raise SharedFileConflict(f"Cannot safely replace {path}. Exclusive creation failed: {exc}") from None
        target.unlink()


def _shared_attributes(path):
    options = {} if isinstance(path, int) else {"follow_symlinks": False}
    return {name: os.getxattr(path, name, **options)
            for name in os.listxattr(path, **options)}


def _access_identity(info):
    return info.st_uid, info.st_gid, info.st_mode


def preserve_access(fd, original, attributes):
    """Apply access controls to the open staged file before publication."""
    current = os.fstat(fd)
    if (current.st_uid, current.st_gid) != (original.st_uid, original.st_gid):
        os.fchown(fd, original.st_uid, original.st_gid)
    # A mode with an ACL carries its mask, which would grant the owning
    # group those bits if published before installing the ACL.
    inherited = _shared_attributes(fd)
    for name in inherited.keys() - attributes.keys():
        os.removexattr(fd, name)
    for name, value in attributes.items():
        if inherited.get(name) != value:
            os.setxattr(fd, name, value)
    os.fchmod(fd, stat.S_IMODE(original.st_mode))
    if _access_identity(os.fstat(fd)) != _access_identity(original) or _shared_attributes(fd) != attributes:
        raise PermissionError("cannot preserve file permissions or extended attributes")


def _matches_exchanged_file(path, expected, contents, attributes):
    current = path.lstat()
    # Rename updates ctime. Device and inode identify an atomic save even
    # when the editor retained the file's contents, mode and mtime.
    if (not os.path.samestat(current, expected) or _access_identity(current) != _access_identity(expected)
            or current.st_mtime_ns != expected.st_mtime_ns or path.read_bytes() != contents
            or _shared_attributes(path) != attributes):
        return False
    after = path.lstat()
    return os.path.samestat(current, after) and current.st_ctime_ns == after.st_ctime_ns


def _can_discard_profile(path, expected, contents, attributes):
    # Only probe a private name, after removing the public one. An editor
    # holding the old inode for a later flush prevents a Linux read lease.
    if not stat.S_ISREG(path.lstat().st_mode):
        return False
    try:
        with open(path, "rb", opener=lambda name, flags: os.open(name, flags | os.O_NOFOLLOW | os.O_NONBLOCK)) as held:
            # A lease break via another hard link must not terminate this process with SIGIO.
            fcntl.fcntl(held, fcntl.F_SETSIG, signal.SIGURG)
            fcntl.fcntl(held, fcntl.F_SETLEASE, fcntl.F_RDLCK)
            return os.path.samestat(os.fstat(held.fileno()), expected) and _matches_exchanged_file(
                path, expected, contents, attributes)
    except (AttributeError, OSError):
        return False


def _restore_displaced_file(staged, path, candidate, contents, attributes, can_discard):
    # The editor may save between the destination check and the rollback.
    # Claim the exact file then restore it or the previous edit into a vacant
    # name. Any new save made after the claim keeps the live name.
    claimed = staged.with_name(staged.name + ".rollback")
    os.rename(path, claimed)
    ours = can_discard(claimed, candidate, contents, attributes)
    try:
        _rename_shared_file(staged if ours else claimed, path, exchange=False)
    except FileExistsError:
        if ours:
            claimed.unlink()
        return False
    if ours:
        claimed.unlink()
    return ours


class UnpublishedChange(SharedFileConflict):
    """The proposed edit was never installed or its exchange was successfully undone."""


def _require_shared_snapshot(path, original_stat, conflict):
    try:
        current = path.lstat()
    except FileNotFoundError:
        raise UnpublishedChange(conflict) from None
    if not os.path.samestat(current, original_stat) or current.st_ctime_ns != original_stat.st_ctime_ns:
        raise UnpublishedChange(conflict)


def _snapshot_attributes(path, original_stat, conflict):
    # Either the file or a listed attribute can disappear during an editor save.
    try:
        attributes = _shared_attributes(path)
    except OSError as exc:
        if isinstance(exc, FileNotFoundError) or exc.errno == errno.ENODATA:
            raise UnpublishedChange(conflict) from None
        raise
    _require_shared_snapshot(path, original_stat, conflict)
    return attributes


def write_shared_json(path, data, original, original_stat, *, compact=False):
    def stage(staged):
        try:
            if compact:
                atomic_write_bytes(staged, json_bytes(data, compact=True), 0o600)
            else:
                atomic_write_json(staged, data, 0o600)
        except RecursionError:
            raise AgentBoxError(f"cannot update {path}: JSON nesting is too deep to rewrite safely") from None
    _write_shared_file(path, original, original_stat, stage)


def write_shared_text(path, text, original, original_stat, mode=0o600, *, temporary=False, recoveries=None):
    if original == text.encode():
        _require_shared_snapshot(path, original_stat, f"{path} changed during apply; retry")
        return
    # Exclusive creation displaces nothing. Temporary profiles must also
    # support unattended retirement when the last observer exits.
    _write_shared_file(path, original, original_stat, lambda staged: atomic_write_text(staged, text, mode),
                       protect_writers=temporary or original_stat is not None, recoveries=recoveries)


def _write_shared_file(path, original, original_stat, stage, *, protect_writers=False, recoveries=None):
    path.parent.mkdir(parents=True, exist_ok=True)
    directory = Path(tempfile.mkdtemp(prefix=".agent-box-edit-", dir=path.parent))
    staged = directory / (path.name if recoveries is None else path.name + ".saved")
    disposable = True
    conflict = f"{path} changed during apply; retry"
    can_discard = _can_discard_profile if protect_writers else _matches_exchanged_file
    if protect_writers:
        conflict = f"{path} changed or could still be open for writing; close editors and retry"
    try:
        attributes = {}
        if original_stat is not None:
            attributes = _snapshot_attributes(path, original_stat, conflict)
        stage(staged)
        if original_stat is not None:
            with staged.open("rb") as stream:
                preserve_access(stream.fileno(), original_stat, attributes)
                os.fsync(stream.fileno())
        candidate = staged.stat()
        candidate_attributes = _shared_attributes(staged)
        proposed = staged.read_bytes()
        retain = protect_writers and not can_discard(staged, candidate, proposed, candidate_attributes)
        if retain and recoveries is None:
            raise SharedFileConflict(f"Cannot check for open writers on {path}; preserved the original")
        if original_stat is not None:
            _require_shared_snapshot(path, original_stat, conflict)
        # An interrupt after publication must leave displaced files available.
        # On a rejected operation, repeated launches need not keep unused copies.
        exchanged = original is not None
        disposable = False
        try:
            if original is None:
                _publish_new_file(staged, path)
            else:
                _exchange_files(staged, path)
        except (OSError, AgentBoxError) as exc:
            disposable = _matches_exchanged_file(staged, candidate, proposed, candidate_attributes)
            if original is None and isinstance(exc, FileExistsError):
                raise UnpublishedChange(conflict) from None
            if not (disposable and exchanged and protect_writers):
                raise
            # Only native role files tolerate a temporary absence. A missing
            # role falls back to managed execution. Settings must stay atomic.
            _require_exclusive_creation(directory, path)
            _require_shared_snapshot(path, original_stat, conflict)
            matches = _matches_exchanged_file if retain else can_discard
            if not _retire_shared_entry(path, lambda claimed: matches(
                    claimed, original_stat, original, attributes),
                    retain=recoveries if retain else None, replacement=staged):
                raise UnpublishedChange(conflict) from None
            exchanged = False
        if not exchanged:
            disposable = not os.path.lexists(staged)
            if not _matches_exchanged_file(path, candidate, proposed, candidate_attributes):
                saved = "" if disposable else f"; concurrent file preserved at {staged}"
                raise SharedFileConflict(conflict + saved)
            disposable = True
            return
        # Inspect exactly the file displaced by the exchange, even if the
        # editor saved after our staging write had already been flushed.
        if _matches_exchanged_file(staged, original_stat, original, attributes):
            installed = _matches_exchanged_file(path, candidate, proposed, candidate_attributes)
            if retain:
                _report_retained_profile(staged, recoveries)
                if not installed:
                    raise SharedFileConflict(conflict)
                return
            if can_discard(staged, original_stat, original, attributes):
                disposable = True
                if not installed:
                    raise SharedFileConflict(conflict)
                return
        if _matches_exchanged_file(path, candidate, proposed, candidate_attributes):
            disposable = _restore_displaced_file(staged, path, candidate, proposed, candidate_attributes, can_discard)
        if disposable:
            raise UnpublishedChange(conflict)
        raise SharedFileConflict(f"{conflict}; concurrent files preserved in {directory}")
    except OSError as exc:
        saved = "" if disposable else f"; displaced files preserved in {directory}"
        if not disposable and isinstance(exc, FileNotFoundError):
            raise SharedFileConflict(conflict + saved) from exc
        raise AgentBoxError(f"cannot update {path}: {exc}{saved}") from exc
    finally:
        if disposable:
            staged.unlink(missing_ok=True)
            directory.rmdir()
