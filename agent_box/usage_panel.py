"""Advance every visible rotation under one lock per display."""
import fcntl
import hashlib
import json
import os
import stat

from . import paths, usage, usage_display
from .usage_config import LABELS, MAX_COMMANDS

_STATE_LIMIT = 16 * 1024
_MAX_TURNS = max(usage.CUSTOM_MAX_SEGMENTS, len(LABELS) - 1 + MAX_COMMANDS)


def render(*, panel=True):
    diagnostics = []
    blocks = usage.collect_usage_blocks(report=diagnostics.append)
    if any(block.rotates and block.members for block in blocks):
        path = paths.usage_panel_state() if panel else paths.usage_terminal_state()
        try:
            segments = _advance(blocks, path)
        except OSError:
            diagnostics.append("Cannot save usage rotation. Check permissions on the login runtime directory.")
            segments = _first_values(blocks)
    else:
        segments = _first_values(blocks)
    return usage.join_segments(*(usage_display.render_segment(s, panel=panel) for s in segments)), diagnostics


def _first_values(blocks):
    return [next(iter(block.members.values())) for block in blocks if block.members]


def _digest(value):
    return hashlib.sha256(value.encode()).hexdigest()


def _read_cursor(fd):
    raw = os.pread(fd, _STATE_LIMIT + 1, 0)
    if len(raw) <= _STATE_LIMIT:
        try:
            state = json.loads(raw)
            if isinstance(state, dict):
                return state
        except (ValueError, RecursionError):
            pass
    return {}


def _take_turn(members, previous):
    available = {_digest(key): segment for key, segment in members.items()}
    known = [key for key in previous if isinstance(key, str)] if isinstance(previous, list) else []
    last = known[0] if known else None
    # Surviving waiting IDs keep their turns even if a command reorders its output.
    order = [key for key in dict.fromkeys([*known[1:], *available]) if key != last and key in available]
    if last in available:
        order.append(last)
    return available[order[0]], order


def _take_slot(block, last):
    # Keep disabled slots in the cycle so disabling the last member cannot move the cursor.
    slots = [(key, _digest(key)) for key in block.slots]
    start = next((index + 1 for index, (_, digest) in enumerate(slots) if digest == last), 0)
    return next((block.members[key], digest) for key, digest in slots[start:] + slots[:start]
                if key in block.members)


def _advance(blocks, path):
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    try:
        directory = os.open(path.parent, flags)
    except FileNotFoundError:
        # Non-PAM shells and boxes can share ephemeral state through their
        # shm namespace when no login runtime directory exists.
        fallback = paths.HOST_LOCK_ROOT
        fallback.mkdir(mode=0o700, exist_ok=True)
        directory = os.open(fallback, flags)
    try:
        info = os.fstat(directory)
        if info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise OSError("Usage runtime directory is not private")
        fd = os.open(path.name, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK,
                     0o600, dir_fd=directory)
    finally:
        os.close(directory)
    try:
        info = os.fstat(fd)
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
                or info.st_mode & 0o077 or info.st_nlink != 1):
            raise OSError("Usage state is not a private regular file")
        fcntl.flock(fd, fcntl.LOCK_EX)
        previous = _read_cursor(fd)
        state, segments = {}, []
        for block in blocks:
            key = _digest(block.key)
            waiting = previous.get(key)
            if block.slots:
                if block.members:
                    segment, state[key] = _take_slot(block, waiting)
                    segments.append(segment)
                elif isinstance(waiting, str) and len(waiting) == 64:
                    state[key] = waiting
            elif block.rotates and block.members:
                segment, state[key] = _take_turn(block.members, waiting)
                segments.append(segment)
            else:
                if block.key == "custom" and isinstance(waiting, list):
                    state[key] = [turn for turn in waiting[:_MAX_TURNS]
                                  if isinstance(turn, str) and len(turn) == 64]
                if block.members:
                    segments.append(next(iter(block.members.values())))
        record = json.dumps(state, separators=(",", ":")).encode()
        if len(record) > _STATE_LIMIT or os.pwrite(fd, record, 0) != len(record):
            raise OSError("Incomplete usage state write")
        os.ftruncate(fd, len(record))
        return segments
    finally:
        os.close(fd)
