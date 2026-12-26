"""Keep one managed reviewer and its receipt writer alive across caller loss."""
import contextlib
import fcntl
import json
import os
import signal
import subprocess
import tempfile
import threading

from .errors import AgentBoxError


_waiter = None


def waiter_gone():
    """A detached supervisor may finish the current request, never start another."""
    return _waiter is not None and os.getppid() != _waiter


def _private_fd(fd):
    # A closed standard stream can give its slot to a lock or the diagnostics file.
    return fcntl.fcntl(fd, fcntl.F_DUPFD_CLOEXEC, 3) if fd < 3 else fd


def _detach(keep):
    os.setsid()
    # The sweep below also closes null unless it occupies a standard slot.
    null = os.open(os.devnull, os.O_RDWR)
    for fd in range(3):
        os.dup2(null, fd)
    # In particular, an agent's extra output pipe can keep its shell waiting
    # even after stdin, stdout and stderr have all been replaced.
    for fd in map(int, os.listdir("/proc/self/fd")):
        if fd > 2 and fd not in keep:
            os.closerange(fd, fd + 1)


def _supervise(action, cleanup, locks, errors, mask):
    from .workflow import ProviderFailures
    code = 1
    try:
        with cleanup:
            locks = tuple(map(_private_fd, locks))
            if errors.fileno() < 3:
                errors = os.fdopen(_private_fd(errors.fileno()), "w", encoding="utf-8")
            _detach((*locks, errors.fileno()))
            signal.pthread_sigmask(signal.SIG_SETMASK, mask)
            if not waiter_gone():
                action(locks)
        code = 0
    except KeyboardInterrupt:
        code = 130
    except (AgentBoxError, OSError, ValueError, subprocess.TimeoutExpired) as exc:
        if isinstance(exc, ProviderFailures):
            detail = dict(message=exc.message, failures=exc.failures, details=exc.details)
        else:
            detail = dict(message="\n".join([str(exc), *getattr(exc, "__notes__", ())]))
        json.dump(detail, errors)
        errors.flush()
        code = 2
    finally:
        # The foreground command alone reconciles and prints. Never unwind
        # its callers or run inherited interpreter shutdown hooks here.
        os._exit(code)


def run(action, cleanup, locks, recovery):
    """Fork after routing, keeping the exact reservation and config in memory.

    Only diagnostics cross the anonymous file. Success still requires the
    ordinary sealed receipt for this round, including in the foreground.
    """
    from .provider_runner import CANCEL_SIGNALS
    from .workflow import ProviderFailures
    global _waiter
    if threading.active_count() != 1 or threading.current_thread() is not threading.main_thread():
        raise AgentBoxError("--keep-running requires a single-threaded workflow command")

    with tempfile.TemporaryFile(mode="w+", encoding="utf-8") as errors:
        waiter = os.getpid()
        handlers = {}
        mask = signal.pthread_sigmask(signal.SIG_BLOCK, CANCEL_SIGNALS)
        try:
            child = os.fork()
            if not child:
                _waiter = waiter
                _supervise(action, cleanup, locks, errors, mask)
            # Only the supervisor may retire the canonical input now.
            cleanup.pop_all()

            def cancel(signum, frame):
                with contextlib.suppress(ProcessLookupError):
                    os.kill(child, signum)

            for number in CANCEL_SIGNALS:
                handler = cancel if number in (signal.SIGINT, signal.SIGTSTP) else signal.SIG_DFL
                handlers[number] = signal.signal(number, handler)
            signal.pthread_sigmask(signal.SIG_SETMASK, mask)
            # Keep the PID reserved until signal forwarding has stopped.
            os.waitid(os.P_PID, child, os.WEXITED | os.WNOWAIT)
        finally:
            for number, previous in handlers.items():
                signal.signal(number, previous)
            signal.pthread_sigmask(signal.SIG_SETMASK, mask)
        code = os.waitstatus_to_exitcode(os.waitpid(child, 0)[1])
        if code == 130:
            raise KeyboardInterrupt
        if code == 2:
            errors.seek(0)
            detail = json.load(errors)
            if "failures" in detail:
                raise ProviderFailures(**detail)
            raise AgentBoxError(detail["message"])
        if code:
            raise AgentBoxError(f"Managed review supervisor exited with status {code}. Check {recovery}")
