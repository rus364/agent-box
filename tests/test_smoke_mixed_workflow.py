"""Exercise smoke cancellation and timeout with synthetic processes only."""
from contextlib import ExitStack, suppress
import os
from pathlib import Path
import select
import signal
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

import smoke_mixed_workflow as smoke


LEAF = """
import signal
signal.alarm(10)
signal.signal(signal.SIGTERM, signal.SIG_IGN)
print('ready', flush=True)
signal.pause()
"""
WRAPPER = f"""
from pathlib import Path
import os, signal, subprocess, sys
signal.alarm(10)
if public := len(sys.argv) > 1:
    with open(os.open(sys.argv[1], os.O_WRONLY | os.O_NONBLOCK), 'w') as events:
        os.dup2(events.fileno(), sys.stderr.fileno())
def start(separate):
    return subprocess.Popen([sys.executable, '-c', {LEAF!r}], stdout=subprocess.PIPE,
                            start_new_session=separate)
child, role = start(False), start(True)
def stop(signum, frame):
    role.kill()
    role.wait()
    Path('scope-cleaned').touch()
    if public:
        print('cleaned', file=sys.stderr, flush=True)
    raise SystemExit(0)
signal.signal(signal.SIGTERM, stop)
assert child.stdout.readline() == role.stdout.readline() == b'ready\\n'
if public:
    print(os.getppid(), os.getpid(), role.pid, Path.cwd(), file=sys.stderr, flush=True)
else:
    print(child.pid, flush=True)
signal.pause()
"""


class CoordinatorProcessTests(unittest.TestCase):
    def test_timeout_terminates_the_group_after_allowing_role_cleanup(self):
        """A timed-out wrapper must leave neither its hung child nor its scoped role running."""
        communicate = subprocess.Popen.communicate
        with tempfile.TemporaryDirectory() as directory, ExitStack() as handles:
            lifetime = None

            def expire_after_start(child, *args, **kwargs):
                nonlocal lifetime
                self.assertTrue(select.select([child.stdout], [], [], 3)[0])
                descendant = int(child.stdout.readline())
                self.assertNotEqual(os.getpgrp(), os.getpgid(descendant))
                self.assertEqual(os.getpgid(descendant), child.pid)
                # Both descendants inherit stderr. Keep its read end after Popen closes it.
                lifetime = os.dup(child.stderr.fileno())
                handles.callback(os.close, lifetime)
                return communicate(child, *args, **kwargs)

            with patch.object(subprocess.Popen, "communicate", expire_after_start), \
                    patch.object(smoke, "COORDINATOR_STOP_GRACE", 0.5), \
                    self.assertRaisesRegex(smoke.SmokeError, "fixture timed out"):
                smoke.coordinator_process([sys.executable, "-c", WRAPPER], input="", env={},
                                          cwd=directory, label="fixture", timeout=0.01)
            self.assertTrue((Path(directory) / "scope-cleaned").is_file())
            self.assertIsNotNone(lifetime)
            self.assertTrue(select.select([lifetime], [], [], 3)[0],
                            "a fixture process kept stderr open after timeout cleanup")
            self.assertEqual(os.read(lifetime, 1), b"")

    def test_public_run_waits_for_cleanup_after_cancellation(self):
        """Terminal and directed signals must leave the fixture intact until its groups stop."""
        source, guard, entry = smoke.SCRIPT.read_text().rpartition('\nif __name__ == "__main__":')
        self.assertTrue(guard)
        for send, signum in ((os.killpg, signal.SIGINT), (os.kill, signal.SIGINT),
                             (os.kill, signal.SIGTERM), (os.kill, signal.SIGHUP)):
            with self.subTest(send=send.__name__, signal=signum.name), \
                    tempfile.TemporaryDirectory() as directory, ExitStack() as handles:
                scratch = Path(directory)
                fifo = scratch / "lifetime"
                os.mkfifo(fifo)
                lifetime = os.open(fifo, os.O_RDONLY | os.O_NONBLOCK)
                handles.callback(os.close, lifetime)
                # Keep the pipe open until the fixture announces that both children started.
                writer = handles.enter_context(open(os.open(fifo, os.O_WRONLY | os.O_NONBLOCK), "wb"))
                script = scratch / smoke.SCRIPT.name
                script.write_text(source + f"""
def run_fixture(home):
    global COORDINATOR_STOP_GRACE
    COORDINATOR_STOP_GRACE = 0.5
    coordinator_process([sys.executable, "-c", {WRAPPER!r}, {str(fifo)!r}],
                        input="", env={{}}, cwd=home, label="synthetic fixture")
""" + guard + entry)
                box = Path("/run/.containerenv").is_file()
                argv = ["--run", "--mode", "box" if box else "host", "--coordinator", "claude",
                        "--landing", "local"]
                if box:
                    work_store = scratch / "store"
                    work_store.mkdir(mode=0o700)
                    argv.extend(("--work-store", str(work_store)))
                with subprocess.Popen([sys.executable, "-I", "-B", "-S", str(script), *argv],
                                      start_new_session=True) as outer:
                    groups = []
                    finished = False
                    try:
                        self.assertTrue(select.select([lifetime], [], [], 3)[0], "fixture did not start")
                        *group_ids, home = os.read(lifetime, 4096).decode().strip().split()
                        groups = [int(pid) for pid in group_ids]
                        writer.close()
                        send(outer.pid, signum)
                        self.assertTrue(select.select([lifetime], [], [], 3)[0], "role cleanup did not run")
                        self.assertEqual(os.read(lifetime, 4096), b"cleaned\n")
                        with suppress(ProcessLookupError):
                            send(outer.pid, signum)
                        self.assertEqual(outer.wait(timeout=3), 128 + signum)
                        self.assertFalse(Path(home).exists())
                        self.assertTrue(select.select([lifetime], [], [], 1)[0], "fixture descendants survived")
                        self.assertEqual(os.read(lifetime, 1), b"")
                        finished = True
                    finally:
                        if not finished:
                            for group in groups:
                                with suppress(ProcessLookupError):
                                    os.killpg(group, signal.SIGKILL)
                            if outer.poll() is None:
                                outer.terminate()
                                try:
                                    outer.wait(timeout=3)
                                except subprocess.TimeoutExpired:
                                    outer.kill()
