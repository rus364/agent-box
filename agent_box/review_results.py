"""Bounded private receipts; applicability lives in the existing review budget."""
import hashlib
import json
import os
import re
import stat
import tempfile
import time
from pathlib import Path

from .atomicio import atomic_write_text
from . import migrations
from .errors import AgentBoxError
from .workflow_state import family_directory, family_lock_key, lock, review_lock_held

MAX_FILES = 20
RETENTION_DAYS = 7
MAX_AGE = RETENTION_DAYS * 24 * 3600
MAX_BYTES = 8 * 1024 * 1024
MAX_TOTAL_BYTES = 32 * 1024 * 1024
OWNER = "agent-box-review-result"


class InvalidReceipt(AgentBoxError):
    """A missing or damaged receipt cannot be reconciled even after access returns."""


class ExpiredReceipt(InvalidReceipt):
    """An intact receipt past its retention."""


def directory(state, root, *, create=True):
    family = state / family_directory(root)
    target = family / "review-results"
    for path in (state, family.parent, family, target):
        if path.is_symlink():
            raise AgentBoxError("Review result directory is a symlink; leaving it untouched")
        try:
            info = path.lstat()
        except FileNotFoundError:
            if not create:
                return None
            path.mkdir(mode=0o700, parents=True, exist_ok=True)
            info = path.lstat()
        restricted = 0o077 if path == target else 0o022
        if path == state:
            restricted = 0
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & restricted:
            raise AgentBoxError("Review result directory must be private and owned by the current user")
    return target


def read_file(path):
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, "rb") as stream:
            info = os.fstat(stream.fileno())
            if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
                    or stat.S_IMODE(info.st_mode) != 0o400 or info.st_nlink != 1):
                raise ValueError("not an owned read-only regular file")
            raw = stream.read(MAX_BYTES + 1)
        if len(raw) > MAX_BYTES:
            raise ValueError("size limit exceeded")
        value = migrations.REVIEW_RECEIPT.prepare(json.loads(raw))
        if value.get("owner") != OWNER or value.get("id") != path.stem:
            raise ValueError("ownership marker differs")
        seal = {"sha256": hashlib.sha256(raw).hexdigest(), "inode": info.st_ino,
                "device": info.st_dev, "ctime_ns": info.st_ctime_ns}
        return value, seal
    except FileNotFoundError as exc:
        raise InvalidReceipt("Review result is missing") from exc
    except (ValueError, AttributeError) as exc:
        raise InvalidReceipt("Review result is invalid") from exc
    except OSError as exc:
        raise AgentBoxError("Cannot read review result. Restore access before reconciliation") from exc


def result_id(binding, task, round_id):
    return hashlib.sha256(json.dumps([binding, task, round_id]).encode()).hexdigest()


def whole_round(record):
    focused = record.get("focused")
    if isinstance(focused, dict) and isinstance(anchor := focused.get("whole_round"), str):
        return anchor


def seal_file(path, seal):
    """Retain response identity across index failure; the descriptor binds only input bytes.

    This detects single-file replacement, not an owner rewriting the whole state.
    """
    target = path.with_suffix(".seal")
    value = {"format_version": migrations.REVIEW_RECEIPT.version,
             "owner": OWNER, "id": path.stem, "receipt": {"id": path.stem, **seal}}
    if target.exists() or target.is_symlink():
        previous, _ = read_file(target)
        if previous != value:
            raise AgentBoxError("Review result recovery seal differs; leaving it untouched")
    else:
        atomic_write_text(target, json.dumps(value, sort_keys=True) + "\n", 0o400)


def receipt_directory(state, root):
    target = directory(state, root)
    if target.resolve().is_relative_to(Path(root).resolve()):
        raise AgentBoxError("Review results must be outside the repository")
    return target


def require_writable_receipts(state, root):
    """Protect a paid round from a known storage refusal before retiring prior acceptance."""
    with tempfile.NamedTemporaryFile(dir=receipt_directory(state, root)):
        pass


def save(state, root, value):
    """Persist before reconciliation; only verified owned receipts are pruned."""
    target = receipt_directory(state, root)
    ident = result_id(value["descriptor"]["binding"], value["descriptor"]["task"], value["descriptor"]["delegation"])
    path = target / (ident + ".json")
    now = time.time()
    if path.exists() or path.is_symlink():
        previous, seal = read_file(path)
        if any(previous.get(key) != item for key, item in value.items()):
            raise AgentBoxError("This round already has a different saved result")
    else:
        raw = json.dumps(migrations.REVIEW_RECEIPT.prepare(
            {"format_version": migrations.REVIEW_RECEIPT.version,
             **value, "owner": OWNER, "id": ident, "created_at": now}),
                         ensure_ascii=False, sort_keys=True) + "\n"
        if len(raw.encode()) > MAX_BYTES:
            raise AgentBoxError("Review result exceeds the private 8 MiB limit; input retained")
        atomic_write_text(path, raw, 0o400)
        _, seal = read_file(path)
    seal_file(path, seal)
    prune_receipts(target, now)
    return {"id": ident, **seal}


def prune_receipts(target, now):
    """Keep focused reuse possible within the same count and family byte limits."""
    owned = {}
    for candidate in target.glob("*.json"):
        if len(candidate.stem) != 64:
            continue
        try:
            record, candidate_seal = read_file(candidate)
            created = float(record["created_at"])
            descriptor = record["descriptor"]
            binding, task, round_id = (descriptor[key] for key in ("binding", "task", "delegation"))
            if candidate.stem != result_id(binding, task, round_id):
                continue
            companion = candidate.with_suffix(".seal")
            extra = 0
            if companion.exists() or companion.is_symlink():
                sealed, _ = read_file(companion)
                if sealed.get("receipt") != {"id": candidate.stem, **candidate_seal}:
                    continue
                extra = companion.stat().st_size
            owned[candidate] = (created, candidate.stat().st_size + extra, descriptor)
        except (AgentBoxError, KeyError, TypeError, ValueError):
            continue

    tasks, protected, discarded = {}, set(), set()
    for candidate in sorted(owned, key=lambda path: (owned[path][0], path), reverse=True):
        created, _, descriptor = owned[candidate]
        if now - created > MAX_AGE:
            discarded.add(candidate)
            continue
        binding, task = descriptor["binding"], descriptor["task"]
        rounds = tasks.setdefault(json.dumps([binding, task]), [])
        if not rounds:
            protected.add(candidate)
            if anchor := whole_round(descriptor):
                protected.add(target / (result_id(binding, task, anchor) + ".json"))
        rounds.append(candidate)

    # With count pruning settled first, rounds put under pressure by their own
    # task do not also cause a byte eviction in another task.
    for rounds in tasks.values():
        discarded.update(sorted(rounds, key=lambda path: path in protected, reverse=True)[MAX_FILES:])
    eviction_order = sorted(owned, key=lambda path: (path in protected, owned[path][0], path))
    total = sum(owned[path][1] for path in owned.keys() - discarded)
    for candidate in eviction_order:
        if total <= MAX_TOTAL_BYTES:
            break
        if candidate not in discarded:
            discarded.add(candidate)
            total -= owned[candidate][1]
    for candidate in eviction_order:
        if candidate in discarded:
            candidate.unlink()
            candidate.with_suffix(".seal").unlink(missing_ok=True)


def find(state, root, binding, task, round_id=None):
    """Recover a receipt whose first index write failed; never guess a budget or route."""
    target = directory(state, root, create=False)
    if target is None:
        return None
    paths = ([target / (result_id(binding, task, round_id) + ".json")] if round_id else
             sorted(target.glob("*.json"), key=lambda path: path.lstat().st_mtime, reverse=True))
    for path in paths:
        try:
            path.lstat()
        except FileNotFoundError:
            continue
        try:
            sealed, _ = read_file(path.with_suffix(".seal"))
            receipt = sealed["receipt"]
            value, actual_path = read(state, root, receipt)
            descriptor = value["descriptor"]
            if (actual_path != path or descriptor["repository"] != target.parent.name
                    or descriptor["binding"] != binding or descriptor["task"] != task
                    or (round_id is not None and descriptor["delegation"] != round_id)):
                continue
            return receipt, value, path
        except ExpiredReceipt:
            # Permanent, unlike a storage failure: the caller may start over.
            if round_id:
                raise
        except (AgentBoxError, KeyError, TypeError):
            if round_id:
                raise AgentBoxError("Saved review result or recovery seal is missing or changed") from None
    return None


def read(state, root, receipt):
    ident = receipt.get("id", "")
    if len(ident) != 64 or any(c not in "0123456789abcdef" for c in ident):
        raise AgentBoxError("Invalid review result reference")
    target = directory(state, root, create=False)
    if target is None:
        raise InvalidReceipt("Review result is missing")
    path = target / (ident + ".json")
    record, seal = read_file(path)
    if any(receipt.get(key) != value for key, value in seal.items()):
        raise InvalidReceipt("Review result was replaced or modified")
    if time.time() - record["created_at"] > MAX_AGE:
        raise ExpiredReceipt(f"Review result expired after {RETENTION_DAYS} days")
    return record, path


def streams_root(state, root, task_id):
    """The task's stream directory; ``directory`` already refuses linked parents up to the workflow state root."""
    streams = directory(state, root) / "streams"
    if streams.is_symlink():
        raise AgentBoxError("Review stream directory is a symlink; leaving it untouched")
    return streams / family_lock_key(task_id)


def stream_path(state, root, task_id, round_id):
    return streams_root(state, root, task_id) / hashlib.sha256(round_id.encode()).hexdigest()[:24]


def remove_tree(path):
    """Delete a stream tree without following links out of it."""
    for candidate in sorted(path.rglob("*"), key=lambda item: len(item.parts), reverse=True):
        if candidate.is_dir() and not candidate.is_symlink():
            candidate.rmdir()
        else:
            candidate.unlink()
    path.rmdir()


def _pending_round_keys(budgets):
    """Round IDs are randomly assigned across the family, including across bindings."""
    if budgets.is_symlink():
        raise AgentBoxError("Review budget directory is a symlink")
    pending = set()
    for path in budgets.glob("*.json"):
        if not re.fullmatch(r"[0-9a-f]{24}\.json", path.name):
            continue
        if path.is_symlink() or not path.is_file():
            raise AgentBoxError("Review budget is not a regular file")
        round_id = migrations.read(path, migrations.REVIEW_BUDGET).get("pending")
        if round_id is not None:
            if not isinstance(round_id, str) or not round_id:
                raise ValueError("Invalid pending review round")
            pending.add(hashlib.sha256(round_id.encode()).hexdigest()[:24])
    return pending


def _completed_runs(target):
    streams = target.parent.parent
    family = streams.parent.parent
    try:
        pending = _pending_round_keys(family / "review-budgets")
    except (AgentBoxError, OSError, ValueError):
        return  # Unreadable state cannot establish that a round is complete.
    for task in streams.iterdir():
        if task.is_symlink() or not task.is_dir():
            continue
        # The caller allocates its own attempts serially under its execution lock.
        # In other tasks the same lock protects captures even after a launcher dies.
        if task != target.parent and review_lock_held(family, task.name):
            continue
        for round_dir in task.iterdir():
            if round_dir.name in pending or round_dir.is_symlink() or not round_dir.is_dir():
                continue
            yield from (run for run in round_dir.iterdir() if run.is_dir() and not run.is_symlink())


def stream_run(state, root, task_id, round_id):
    """Open an empty private directory for one launched reviewer's raw streams.

    The caller holds the task's execution lock. Each candidate gets a numbered
    run. Family retention limits completed captures, and reaching Done removes the
    task's captures. Linked directories are refused to keep writes and pruning
    inside workflow state.
    """
    with lock(root, "review-result", blocking=True, state=state):
        target = stream_path(state, root, task_id, round_id)
        for path in (target.parent.parent, target.parent, target):
            if path.is_symlink():
                raise AgentBoxError("Review stream directory is a symlink; leaving it untouched")
            path.mkdir(mode=0o700, exist_ok=True)
        runs = sorted(_completed_runs(target), key=lambda path: path.lstat().st_mtime, reverse=True)
        now, total, kept = time.time(), 0, 0
        for run in runs:
            size = sum(path.lstat().st_size for path in run.iterdir())
            if kept >= MAX_FILES - 1 or total + size > MAX_TOTAL_BYTES or now - run.lstat().st_mtime > MAX_AGE:
                remove_tree(run)
            else:
                kept += 1
                total += size
        number = 1 + max((int(path.name) for path in target.iterdir() if path.name.isdigit()), default=0)
        run = target / str(number)
        run.mkdir(mode=0o700)
        return run


def discard_streams(state, root, task_id):
    with lock(root, "review-result", state=state):
        path = streams_root(state, root, task_id)
        if path.is_dir() and not path.is_symlink():
            remove_tree(path)
