"""Versioned JSON storage with reusable conversion and original-preservation machinery.

Package versions do not identify data formats. Experimental releases ship no
historical conversion steps; unsupported formats must never be overwritten.
"""
from __future__ import annotations

import copy
import errno
import fcntl
import hashlib
import json
import os
import stat
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

from .atomicio import atomic_write_bytes, atomic_write_json
from .errors import AgentBoxError
from .paths import MIGRATION_STATE


@dataclass(frozen=True)
class Schema:
    name: str
    version: int = 1
    steps: dict[int, Callable[[dict], dict]] = field(default_factory=dict)
    key: str = "format_version"

    def source_version(self, data):
        if not isinstance(data, dict):
            raise AgentBoxError(f"Invalid {self.name}: expected a JSON object")
        # An omitted envelope denotes schema 1, never an arbitrary current
        # format whose parser could silently discard older fields.
        version = data.get(self.key, 1)
        if type(version) is not int or version < 1:
            raise AgentBoxError(f"Invalid {self.name} schema version")
        if version > self.version:
            raise AgentBoxError(f"{self.name} uses a newer schema ({version}); "
                                "upgrade agent-box before reading or writing it")
        return version

    def prepare(self, data):
        version = self.source_version(data)
        result = copy.deepcopy(data)
        while version < self.version:
            step = self.steps.get(version)
            if step is None:
                raise AgentBoxError(f"Unsupported {self.name} schema {version}; expected {self.version}. "
                                    "No migration is available; nothing written")
            try:
                result = step(result)
                if not isinstance(result, dict):
                    raise ValueError()
                json.dumps(result, allow_nan=False)
            except AgentBoxError:
                raise
            except Exception:
                # A converter can handle credentials; its exception must not
                # quote their values to a terminal or an agent transcript.
                raise AgentBoxError(f"Cannot migrate {self.name} from schema {version}; "
                                    "nothing written; inspect the migration and retry") from None
            version += 1
            result[self.key] = version
        result[self.key] = self.version
        return result


GLOBAL_CONFIG = Schema("global configuration", 4, key="version")
PROJECT_CONFIG = Schema("project configuration", 2, key="version")
PERSONAL_CONFIG = Schema("personal project settings", key="version")
WORKFLOW_EVIDENCE = Schema("workflow evidence")
REVIEW_BUDGET = Schema("review budget")
PLAN_SYNC = Schema("plan sync record")
IMPORT_STATE = Schema("tracker import mapping")
MOVE_JOURNAL = Schema("tracker move journal")
ADOPTION_RECEIPT = Schema("tracker adoption receipt")
BOX_POLICY = Schema("workspace creation policy", 2)
SKILL_MARKER = Schema("managed skill marker")
REVIEW_RECEIPT = Schema("review receipt")
CONFIG_PROPOSAL = Schema("global configuration proposal", 2)
APPLIED_PACKAGE = Schema("applied package")


def _regular_bytes(path):
    # The checkout can replace a plan sync file between lookup and open.
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise AgentBoxError(f"Refusing nonregular migration target: {path}") from exc
        raise
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise AgentBoxError(f"Refusing nonregular migration target: {path}")
        with os.fdopen(fd, "rb", closefd=False) as stream:
            return stream.read()
    finally:
        os.close(fd)


def read(path, schema):
    """Read a current payload; the file envelope is not part of the consumer's API."""
    raw = _regular_bytes(path) if schema == PLAN_SYNC else Path(path).read_bytes()
    result = schema.prepare(json.loads(raw))
    result.pop(schema.key)
    return result


def _original(path):
    try:
        return _regular_bytes(path)
    except FileNotFoundError:
        return None


@contextmanager
def _lock(path, schema):
    directory = MIGRATION_STATE / hashlib.sha256(str(path.absolute()).encode()).hexdigest()
    lock_name = "write.lock"
    with ExitStack() as locks:
        if schema == PLAN_SYNC:
            # Active runtimes may hold the original format lock. All plan sync
            # writers also hold the checkout's work lock, including on first creation.
            try:
                existing = os.open(directory / "write.lock", os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
            except (FileNotFoundError, NotADirectoryError):
                pass
            else:
                locks.callback(os.close, existing)
                # Earlier writers take this inode exclusively. Current writers serialize below.
                fcntl.flock(existing, fcntl.LOCK_SH)
        if schema in (PLAN_SYNC, WORKFLOW_EVIDENCE, REVIEW_BUDGET):
            # Keep document writes within the writable workflow family grant.
            directory = path.parent
            lock_name = f".{path.name}.write.lock"
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        fd = os.open(directory / lock_name, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
        locks.callback(os.close, fd)
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield directory


def write(path, data, schema, *, validate=None, mode=0o600, expected=None):
    """A single-document commit; format conversions retain immutable private backups.

    Existing operation locks still guard read/modify/write of tracker journals.
    This lock additionally serializes format persistence and backup creation.
    """
    path = Path(path)
    # Callers write current payloads. Unlike a file read, an omitted envelope
    # here means the caller's current schema, never a second migration of data
    # that was already converted while loading.
    result = schema.prepare({schema.key: schema.version, **data})
    if validate:
        validate(result)
    with _lock(path, schema) as directory:
        original = _original(path)
        if expected is not None and original != expected:
            raise AgentBoxError(f"{path} changed during migration; nothing written; retry")
        if original is not None:
            try:
                previous = json.loads(original)
            except ValueError:
                raise AgentBoxError(f"Cannot read {path}; refusing to overwrite it") from None
            old_version = schema.source_version(previous)
            # Refuse a missing/broken path even when the caller supplies an
            # already parsed current-format object that would hide that loss.
            schema.prepare(previous)
            if old_version < schema.version:
                digest = hashlib.sha256(original).hexdigest()
                backup = directory / f"schema-{old_version}-{digest}.json"
                if backup.exists() or backup.is_symlink():
                    if backup.is_symlink() or backup.read_bytes() != original:
                        raise AgentBoxError(f"Migration backup differs: {backup}; nothing written")
                else:
                    atomic_write_bytes(backup, original, 0o600)
        # Detect an editor that does not participate in our advisory lock.
        if _original(path) != original:
            raise AgentBoxError(f"{path} changed during migration; nothing written; retry")
        atomic_write_json(path, result, mode)


def upgrade(path, schema, *, validate=None, mode=0o600):
    """Explicitly persist a converted document, leaving current files byte-for-byte alone."""
    path = Path(path)
    original = _original(path)
    if original is None:
        return False
    data = json.loads(original)
    if schema.source_version(data) == schema.version:
        return False
    data[schema.key] = schema.source_version(data)
    write(path, data, schema, validate=validate, mode=mode, expected=original)
    return True
