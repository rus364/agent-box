"""Reap Freehand's detached Bash, MCP and tracker descendants before releasing the role."""
import ctypes
import os
from pathlib import Path
import signal
import subprocess
import sys


def _drain(children):
    # A subreaper adopts the next generation when each parent dies. Only
    # signal direct, unreaped children, whose PIDs cannot have been reused.
    while True:
        try:
            if os.waitpid(-1, os.WNOHANG)[0]:
                continue
        except ChildProcessError:
            return
        pending = children.read_text().split()
        if not pending:
            continue
        for pid in pending:
            try:
                os.kill(int(pid), signal.SIGKILL)
            except ProcessLookupError:
                pass
        os.waitpid(-1, 0)


def main(parent, command):
    cancelled = False

    def cancel(signum, frame):
        nonlocal cancelled
        cancelled = True

    signal.signal(signal.SIGTERM, cancel)
    prctl = ctypes.CDLL(None).prctl
    children = Path("/proc/thread-self/children")
    # PR_SET_CHILD_SUBREAPER and PR_SET_PDEATHSIG apply only to this
    # supervisor. The coordinator may own unrelated subprocesses.
    if prctl(36, 1, 0, 0, 0) or prctl(1, signal.SIGTERM, 0, 0, 0) or os.getppid() != parent:
        return 125
    children.read_text()
    try:
        child = subprocess.Popen(command)
        os.close(0)
        while not cancelled:
            try:
                status = child.wait(timeout=0.05)
                return status if status >= 0 else 128 - status
            except subprocess.TimeoutExpired:
                pass
        child.kill()
        child.wait()
        return 143
    finally:
        _drain(children)


if __name__ == "__main__":
    sys.exit(main(int(sys.argv[1]), sys.argv[2:]))
