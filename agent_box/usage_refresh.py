"""Detached refreshes for the native status-line callback."""
import fcntl
import json
import os
import signal
import stat
import subprocess
import sys
import tempfile
import threading
import time
from contextlib import ExitStack
from pathlib import Path

from . import paths, usage

_RETRY_SECONDS = 15
_AGY_RETRY_SECONDS = 60  # Every attempt starts the Antigravity CLI.


class RefreshTimeout(BaseException):
    pass


def _expire(signum, frame):
    raise RefreshTimeout


def start(source, cache, *, environment=None, payload=None):
    """Hand one nonblocking cache lease to a child with its own stdio."""
    try:
        cache = cache.absolute()
        lock = paths.usage_refresh_lock(cache, payload=source == "claude-payload")
        with ExitStack() as resources:
            lock.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            directory = os.open(lock.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
            resources.callback(os.close, directory)
            info = os.fstat(directory)
            if info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) != 0o700:
                return
            fd = os.open(lock.name, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK,
                         0o600, dir_fd=directory)
            # flock follows the open file description into the child.
            resources.callback(os.close, fd)
            info = os.fstat(fd)
            if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
                    or info.st_mode & 0o077 or info.st_nlink != 1):
                return
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            info = os.fstat(fd)
            retry = _AGY_RETRY_SECONDS if source == "agy" else _RETRY_SECONDS
            if info.st_size and time.time() - info.st_mtime < retry:
                return
            # A killed child still leaves a retry delay when startup or publication fails.
            os.pwrite(fd, b"1", 0)

            args = [sys.executable, "-B", "-I", "-S", str(paths.HOST_LAUNCHER),
                    "_usage_refresh", source, str(cache), str(fd)]
            pass_fds = (fd,)
            if payload is not None:
                data = json.dumps(payload).encode()
                if len(data) > 64 * 1024:
                    return
                # Use the verified directory even if its path is replaced.
                stream = resources.enter_context(tempfile.TemporaryFile(dir=f"/proc/self/fd/{directory}"))
                data_fd = stream.fileno()
                if os.write(data_fd, data) != len(data):
                    return
                os.lseek(data_fd, 0, os.SEEK_SET)
                args.append(str(data_fd))
                pass_fds += (data_fd,)
            child = subprocess.Popen(
                args, env=environment, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL, close_fds=True, pass_fds=pass_fds, start_new_session=True,
            )
            # render() also has in-process callers. Reap without joining on interpreter exit.
            threading.Thread(target=child.wait, daemon=True).start()
    except Exception:
        # A refresh failure must leave the redraw's current quota visible.
        pass


def _refresh(source, cache, payload_fd):
    layout = usage.configured_usage_layout()
    if source == "claude-payload":
        if layout.enabled("claude") and cache == usage.CLAUDE_USAGE_CACHE.absolute():
            with os.fdopen(payload_fd) as stream:
                payload = json.load(stream)
            return usage._write_background_usage_cache(cache, payload["data"], payload["observed_at"])
        return True
    if not layout.provider_enabled(source):
        return True
    if source in layout.commands:
        target, command, fingerprint, structured = usage._command_source(layout, source)
        if cache != target.absolute():
            return True
        usage._refresh_command_usage(cache, command, fingerprint, structured=structured)
        value, _ = usage._cached_command_usage(cache, fingerprint, structured=structured)
        return value is not usage._CUSTOM_CACHE_MISS
    if source in usage.PROVIDERS:
        snapshot = usage.usage_snapshot(source, allow_refresh=False, _cache_only=True)
        if snapshot.get("refresh_cache") != str(cache):
            return True
        usage.usage_snapshot(source, allow_refresh=False, _background=True)
        return usage.usage_snapshot(source, allow_refresh=False, _cache_only=True).get("fresh", False)
    return True


def main(source, cache, lease, payload_fd=None):
    cache, fd = Path(cache), int(lease)
    lock = paths.usage_refresh_lock(cache, payload=source == "claude-payload")
    lease_info = os.fstat(fd)
    if not os.path.samestat(os.stat(lock, follow_symlinks=False), lease_info):
        return
    os.set_inheritable(fd, False)
    if payload_fd is not None:
        payload_fd = int(payload_fd)
        os.set_inheritable(payload_fd, False)
    signal.signal(signal.SIGALRM, _expire)
    signal.alarm(30)
    done = False
    try:
        done = _refresh(source, cache, payload_fd)
    except (Exception, RefreshTimeout):
        pass
    finally:
        signal.alarm(0)
        if done:
            os.ftruncate(fd, 0)
        else:
            os.utime(fd, None)


def snapshot_command():
    request = json.load(sys.stdin)
    if request.get("_background"):
        # A trickling response can outlast urllib's per-operation timeout.
        signal.alarm(20)
    print(json.dumps(usage.usage_snapshot(**request)))
