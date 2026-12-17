"""Exercise smoke timeout cleanup with synthetic processes only."""
from contextlib import ExitStack
import os
from pathlib import Path
import select
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from agent_box import pidfd
import smoke_mixed_workflow as smoke


class CoordinatorProcessTests(unittest.TestCase):
    def test_timeout_terminates_the_group_after_allowing_role_cleanup(self):
        """A timed-out wrapper must leave neither its hung child nor its scoped role running."""
        leaf = """
import signal
signal.alarm(10)
signal.signal(signal.SIGTERM, signal.SIG_IGN)
print('ready', flush=True)
signal.pause()
"""
        wrapper = f"""
from pathlib import Path
import signal, subprocess, sys
signal.alarm(10)
def start(separate):
    return subprocess.Popen([sys.executable, '-c', {leaf!r}], stdout=subprocess.PIPE,
                            start_new_session=separate)
child, role = start(False), start(True)
def stop(signum, frame):
    role.kill()
    role.wait()
    Path('scope-cleaned').touch()
    raise SystemExit(0)
signal.signal(signal.SIGTERM, stop)
assert child.stdout.readline() == role.stdout.readline() == b'ready\\n'
print(child.pid, role.pid, flush=True)
signal.pause()
"""
        communicate = subprocess.Popen.communicate
        with tempfile.TemporaryDirectory() as directory, ExitStack() as handles:
            fds = []

            def expire_after_start(child, *args, **kwargs):
                self.assertTrue(select.select([child.stdout], [], [], 3)[0])
                descendant, role = map(int, child.stdout.readline().split())
                self.assertNotEqual(os.getpgrp(), os.getpgid(descendant))
                self.assertEqual(os.getpgid(descendant), child.pid)
                for pid in (child.pid, descendant, role):
                    fd = pidfd.open_process(pid)
                    handles.callback(os.close, fd)
                    fds.append(fd)
                return communicate(child, *args, **kwargs)

            with patch.object(subprocess.Popen, "communicate", expire_after_start), \
                    patch.object(smoke, "COORDINATOR_STOP_GRACE", 0.5), \
                    self.assertRaisesRegex(smoke.SmokeError, "fixture timed out"):
                smoke.coordinator_process([sys.executable, "-c", wrapper], input="", env={},
                                          cwd=directory, label="fixture", timeout=0.01)
            self.assertTrue((Path(directory) / "scope-cleaned").is_file())
            for fd in fds:
                self.assertEqual(select.select([fd], [], [], 1)[0], [fd])
