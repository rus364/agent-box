"""Linux process handles shared by session observers and process owners."""
import errno
import os
import signal
from pathlib import Path


def _libc(name, *args):
    # Some standalone Python builds omit the wrappers on capable Linux hosts.
    import ctypes
    function = getattr(ctypes.CDLL(None, use_errno=True), name, None)
    if function is None:
        raise OSError(errno.ENOSYS, f"{name} is unavailable in both Python and libc")
    result = function(*args)
    if result < 0:
        error = ctypes.get_errno()
        raise OSError(error, os.strerror(error))
    return result


def open_process(pid):
    if hasattr(os, "pidfd_open"):
        return os.pidfd_open(pid)
    return _libc("pidfd_open", pid, 0)


def send_signal(fd, sig, *, flags=0):
    if hasattr(signal, "pidfd_send_signal"):
        signal.pidfd_send_signal(fd, sig, None, flags)
    else:
        _libc("pidfd_send_signal", fd, sig, None, flags)


def boot_id() -> str:
    """Identify this boot before trusting a persisted PID."""
    try:
        return Path("/proc/sys/kernel/random/boot_id").read_text().strip()
    except OSError:
        return ""


def process_start_ticks(pid: int) -> str:
    """Pair a PID with field 22 of proc stat to detect PID reuse."""
    try:
        fields = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()
        return fields[19]
    except (OSError, IndexError):
        return ""
