"""A standalone Python build can lack either Linux process handle operation."""
import ctypes
import errno
import os
import select
import signal
import subprocess
import sys
import unittest
from unittest import mock

from agent_box import pidfd


class ProcessHandleTests(unittest.TestCase):
    def test_standalone_python_can_signal_and_observe_the_same_child(self):
        """Sending must use the pinned process and preserve exit observation without Python wrappers."""
        libc = ctypes.CDLL(None)
        if not all(hasattr(libc, name) for name in ("pidfd_open", "pidfd_send_signal")):
            self.skipTest("libc lacks pidfd support")
        with subprocess.Popen([sys.executable, "-c", "input()"], stdin=subprocess.PIPE) as child:
            try:
                with (mock.patch.object(pidfd, "os", spec=["strerror"]),
                      mock.patch.object(pidfd, "signal", spec=[])):
                    fd = pidfd.open_process(child.pid)
                    self.addCleanup(os.close, fd)
                    self.assertFalse(os.get_inheritable(fd))
                    self.assertFalse(select.select([fd], [], [], 0)[0])
                    pidfd.send_signal(fd, signal.SIGTERM)
                    self.assertEqual(child.wait(timeout=5), -signal.SIGTERM)
                    self.assertEqual(select.select([fd], [], [], 1)[0], [fd])
                    with self.assertRaises(ProcessLookupError):
                        pidfd.send_signal(fd, signal.SIGTERM)
            finally:
                if child.poll() is None:
                    child.kill()

    def test_missing_libc_signal_is_an_operating_system_error(self):
        """Owners and managed groups need distinct recovery if no pinned signal is available."""
        with (mock.patch.object(pidfd, "signal", spec=[]),
              mock.patch.object(ctypes, "CDLL", return_value=object()),
              self.assertRaises(OSError) as raised):
            pidfd.send_signal(-1, signal.SIGTERM)
        self.assertEqual(raised.exception.errno, errno.ENOSYS)
