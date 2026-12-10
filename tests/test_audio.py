"""Host audio in workspace boxes.

What these tests pin down:

* **Off is really off.** A default configuration must not hand a box the
  host's sound server, even when the socket is right there: it carries the
  microphone.
* **On means the socket directory and a client that finds it.** The directory,
  not the socket file, so a restarted sound server stays reachable from a
  running box.
* **A missing sound server degrades, it does not fail.** Audio is an extra
  capability; a headless host still gets a working box and is told why it has
  no sound.
"""
import socket
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from agent_box import runtime
from agent_box.config import BoxConfig, Config


def audio_config(enabled: bool = True) -> Config:
    return Config(box=BoxConfig(audio=enabled))


class AudioPassthroughTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.pulse = Path(self._tmp.name) / "pulse"
        self.pulse.mkdir()
        patch = mock.patch.object(runtime, "PULSE_DIR", self.pulse)
        patch.start()
        self.addCleanup(patch.stop)

    def _serve(self):
        server = socket.socket(socket.AF_UNIX)
        server.bind(str(self.pulse / "native"))
        self.addCleanup(server.close)

    def _argv(self, enabled=True):
        cwd = self.pulse.parent / "checkout"
        cfg = audio_config(enabled)
        workspace = runtime.Workspace(cwd, cwd)
        return runtime.container_lifetime_args(workspace, [], runtime.PACKAGE_ROOT, cfg, kvm=False)

    def test_disabled_exposes_nothing_even_with_a_sound_server(self):
        self._serve()
        self.assertFalse(any(str(self.pulse) in arg for arg in self._argv(False)))
        self.assertEqual(runtime.audio_warnings(audio_config(False)), [])

    def test_enabled_mounts_the_socket_directory_read_only_and_points_clients_at_it(self):
        """Read-only: the box connects to the host's socket but must not be
        able to unlink or replace it under the host's other clients."""
        self._serve()
        args = self._argv()
        self.assertIn(f"type=bind,src={self.pulse},dst={self.pulse},ro=true", args)
        self.assertIn(f"--env=PULSE_SERVER=unix:{self.pulse / 'native'}", args)
        self.assertEqual(runtime.audio_warnings(audio_config()), [])

    def test_enabled_without_a_sound_server_warns_and_mounts_nothing(self):
        self.assertFalse(any(str(self.pulse) in arg for arg in self._argv()))
        warnings = runtime.audio_warnings(audio_config())
        self.assertEqual(len(warnings), 1)
        self.assertIn(str(self.pulse / "native"), warnings[0])

    def test_a_regular_file_is_not_mistaken_for_the_socket(self):
        """Mounting a stale file would give the agent a box that silently
        records nothing, instead of the warning that explains it."""
        (self.pulse / "native").write_text("")
        self.assertFalse(any(str(self.pulse) in arg for arg in self._argv()))
        self.assertEqual(len(runtime.audio_warnings(audio_config())), 1)


class AudioLaunchWarningTests(unittest.TestCase):
    def test_a_launch_joining_a_running_box_still_warns_about_a_missing_socket(self):
        """With no socket the box identity is unchanged, so a launch that joins
        a running box never prepares a new one; the warning must not depend on
        that, or the switch reads as on while doing nothing."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "Containerfile").write_text("FROM scratch\n")
            with mock.patch.object(runtime.host_podman, "require"), \
                 mock.patch.object(runtime.shutil, "which", side_effect=lambda name: f"/usr/bin/{name}"), \
                 mock.patch.object(runtime, "PULSE_DIR", root / "pulse"), \
                 mock.patch.object(runtime, "resolve_workspace", return_value=runtime.Workspace(root, root)), \
                 mock.patch.object(runtime, "ensure_state_dirs"), \
                 mock.patch.object(runtime, "POLICY_RUNTIME_DIR", root / "runtime/policy"), \
                 mock.patch.object(runtime, "ensure_refresh_token"), \
                 mock.patch.object(runtime, "load_config", return_value=audio_config()), \
                 mock.patch.object(runtime, "ensure_workspace_image", return_value="sha256:test-image"), \
                 mock.patch.object(runtime, "image_tool_drift", return_value=([], [])), \
                 mock.patch.object(runtime, "claude_channel_args", return_value=([], [])), \
                 mock.patch.object(runtime, "existing_workspace_spec", return_value=None), \
                 mock.patch.object(runtime, "launch_in_workspace_container", return_value=0), \
                 mock.patch.object(runtime, "warn") as warn, \
                 self.assertRaises(SystemExit):
                runtime.runtime_main(["claude"], runtime.PACKAGE_ROOT)
        self.assertTrue(any("sound-server socket" in call.args[0] for call in warn.call_args_list))


if __name__ == "__main__":
    unittest.main()
