"""A usage command can exit while a daemon thread is waiting for a child."""
import atexit
import os
import signal
import subprocess
from contextlib import contextmanager, suppress
from threading import Lock


_launch_lock = Lock()
_children = {}


def _stop(process, group, interrupt):
    if process.returncode is not None:
        return
    if interrupt:
        # The isolated Python reader can hold Claude's locks or be waiting for
        # a native renewal. Let it unwind and reap its own child first.
        process.send_signal(signal.SIGINT)
        try:
            process.wait(timeout=1)
            return
        except subprocess.TimeoutExpired:
            pass
    if group:
        with suppress(ProcessLookupError):
            os.killpg(process.pid, signal.SIGKILL)
    else:
        process.kill()
    process.wait()


@atexit.register
def _shutdown():
    global _children
    # A daemon can be inside Popen, or about to start another probe.
    with _launch_lock:
        children, _children = _children, None
    for process, (group, interrupt) in children.items():
        with suppress(OSError):
            _stop(process, group, interrupt)


@contextmanager
def child(command, *, start_new_session=False, interrupt=False, **kwargs):
    """Keep the child registered until its reader has reaped it, even on timeout."""
    with _launch_lock:
        if _children is None:
            raise InterruptedError("Usage command is exiting")
        process = subprocess.Popen(command, start_new_session=start_new_session, **kwargs)
        _children[process] = start_new_session, interrupt
    with process:
        try:
            yield process
        finally:
            _stop(process, start_new_session, interrupt)
            with _launch_lock:
                if _children is not None:
                    del _children[process]


def run(command, *, timeout, input=None, capture_output=False, **kwargs):
    if input is not None:
        kwargs["stdin"] = subprocess.PIPE
    if capture_output:
        kwargs["stdout"] = kwargs["stderr"] = subprocess.PIPE
    with child(command, **kwargs) as process:
        stdout, stderr = process.communicate(input, timeout=timeout)
        return subprocess.CompletedProcess(command, process.returncode, stdout, stderr)
