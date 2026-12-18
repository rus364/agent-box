"""Advance the widget's custom segment independently of quota freshness."""
import fcntl
import hashlib
import os
import stat

from . import paths, usage, usage_display


def render():
    diagnostics = []
    builtins, custom, key = usage.collect_usage_blocks(report=diagnostics.append)
    if custom:
        chosen = custom[0]
        if chosen.label:
            try:
                chosen = _next_segment(custom, key)
            except OSError:
                diagnostics.append("Cannot save panel rotation. Check permissions on the login runtime directory.")
        builtins.append(chosen)
    return usage.join_segments(*(usage_display.render_segment(s, panel=True) for s in builtins)), diagnostics


def _next_segment(segments, command_key):
    # One locked record is enough for the session. Hash identifiers so the
    # state never needs to store user text or the command itself.
    keys = [hashlib.sha256(f"{command_key}:{s.label}".encode()).digest() for s in segments]
    path = paths.usage_panel_state()
    directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        info = os.fstat(directory)
        if info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise OSError("Login runtime directory is not private")
        fd = os.open(path.name, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK,
                     0o600, dir_fd=directory)
    finally:
        os.close(directory)
    try:
        info = os.fstat(fd)
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
                or info.st_mode & 0o077 or info.st_nlink != 1):
            raise OSError("Panel state is not a private regular file")
        fcntl.flock(fd, fcntl.LOCK_EX)
        previous = os.pread(fd, 33, 0)
        index = (keys.index(previous) + 1) % len(keys) if previous in keys else 0
        if os.pwrite(fd, keys[index], 0) != len(keys[index]):
            raise OSError("Incomplete panel state write")
        os.ftruncate(fd, len(keys[index]))
        return segments[index]
    finally:
        os.close(fd)
