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
print(child.pid, flush=True)
signal.pause()
"""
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
                smoke.coordinator_process([sys.executable, "-c", wrapper], input="", env={},
                                          cwd=directory, label="fixture", timeout=0.01)
            self.assertTrue((Path(directory) / "scope-cleaned").is_file())
            self.assertIsNotNone(lifetime)
            self.assertTrue(select.select([lifetime], [], [], 3)[0],
                            "a fixture process kept stderr open after timeout cleanup")
            self.assertEqual(os.read(lifetime, 1), b"")
