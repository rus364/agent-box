"""MiniMax launches must preserve the selected account and the CLI's stream contract."""
import os
from pathlib import Path
from unittest import mock

from agent_box import mcode, runtime
from agent_box.config import Config
from agent_box.errors import AgentBoxError
from agent_box.workspace import Workspace
from test_runtime import IsolatedRuntimeTest


class MiniMaxLaunchTests(IsolatedRuntimeTest):
    def setUp(self):
        super().setUp()
        self.workspace = Workspace(Path.cwd(), Path.cwd())
        self.config = Config.from_dict({"agents": {"default": "mcode"}})
        self.assertEqual(self.config.agents.default, "mcode")
        for name, value in (("resolve_workspace", self.workspace), ("launch_config", self.config),
                            ("ensure_workspace_image", "sha256:test-image")):
            self.enterContext(mock.patch.object(runtime, name, return_value=value))
        self.enterContext(mock.patch.object(runtime.host_podman, "require"))
        self.launch = self.enterContext(mock.patch.object(runtime, "launch_in_workspace_container", return_value=3))

    def test_box_batch_keeps_argv_status_and_private_profile(self):
        """A TTY must not redirect a machine-readable result through tmux or use ambient host data."""
        args = ["--profile", "work", "exec", "--output-format", "json", "--", "--profile=prompt"]
        self.config.box.env.forward = ["MCODE_PROVIDER_API_KEY"]
        with (mock.patch.dict(os.environ, MINIMAX_DATA_DIR="/private", MCODE_PROVIDER_API_KEY="private-key"),
              mock.patch("sys.stdin.isatty", return_value=True), mock.patch("sys.stdout.isatty", return_value=True),
              self.assertRaises(SystemExit) as status):
            runtime.runtime_main(args, runtime.PACKAGE_ROOT)
        self.assertEqual(status.exception.code, 3)
        _, _, command, flags, env = self.launch.call_args.args
        self.assertEqual(command, [mcode.BINARY, *args])
        self.assertIn("MCODE_PROVIDER_API_KEY", flags)
        self.assertNotIn("private-key", str(flags))
        root = runtime.workspace_runtime_state(self.workspace).root
        self.assertEqual(env["MINIMAX_DATA_DIR"], str(root / "mcode/work"))

    def test_interactive_credentials_belong_to_one_pane(self):
        """A later client must not inherit the first MiniMax account from the shared tmux server."""
        self.config.agents.default = "codex"
        self.config.box.env.set = {"MCODE_PROVIDER_API_KEY": "secret-value", "MINIMAX_DATA_DIR": "/chosen"}
        with (mock.patch("sys.stdin.isatty", return_value=True), mock.patch("sys.stdout.isatty", return_value=True),
              mock.patch.object(runtime, "announce_existing_sessions"),
              mock.patch.object(runtime.TmuxSession, "finish", return_value=0), self.assertRaises(SystemExit)):
            runtime.runtime_main(["mcode", "--model", "exec", "--profile=dev"], runtime.PACKAGE_ROOT)
        _, _, command, flags, _ = self.launch.call_args.args
        self.assertNotIn("secret-value", str((command, flags)))
        self.assertNotIn("MCODE_PROVIDER_API_KEY", flags)
        _, session, values = self.launch.call_args.kwargs["pane_env"]
        self.assertTrue(session.name.startswith("mcode-"))
        self.assertEqual(values["MINIMAX_DATA_DIR"], "/chosen")
        self.assertEqual(values["MCODE_PROVIDER_API_KEY"], "secret-value")

    def test_profile_cannot_escape_the_workspace(self):
        """Profile names become state directories before the CLI validates them."""
        for name in ("../outside", "/etc", "x/y", ".", "foo..bar", "CON", "a" * 65):
            with self.subTest(name=name), self.assertRaises(AgentBoxError):
                mcode.workspace_data(Path("/state"), ["--profile=" + name], {})
        self.assertEqual(mcode.workspace_data(Path("/state"), [], {"MINIMAX_PROFILE": "dev"}), "/state/dev")
        self.assertEqual(mcode.workspace_data(Path("/state"), [], {"MAVIS_DATA_DIR": "/custom"}), "/custom")

    def test_management_and_protocol_commands_are_direct(self):
        """Protocol stdout and login prompts must reach the original terminal."""
        for args in (["--version"], ["--profile", "dev", "acp"], ["provider", "list"],
                     ["exec", "review"], ["login", "--no-browser"], ["app-server"], ["--help"]):
            with self.subTest(args=args):
                self.assertFalse(runtime.host_interactive_invocation("mcode", args))
        for args in (["--session", "exec"], ["--", "login"], ["--model=exec"], ["--continue"]):
            with self.subTest(args=args):
                self.assertTrue(runtime.host_interactive_invocation("mcode", args))

    def test_host_uses_native_home_and_preserves_exit_status(self):
        """Host account selection belongs to the installed CLI even with a workspace default."""
        with (mock.patch.object(runtime, "inside_box", return_value=False),
              mock.patch.object(runtime.shutil, "which", return_value="/bin/mcode"),
              mock.patch.dict(os.environ, MINIMAX_DATA_DIR="/native"),
              mock.patch.object(runtime.subprocess, "call", return_value=7) as call):
            self.assertEqual(runtime.host_main(None, ["provider", "list"]), 7)
        self.assertEqual(call.call_args.args[0], ["/bin/mcode", "provider", "list"])
        self.assertEqual(call.call_args.kwargs["env"][mcode.DATA_ENV], "/native")

    def test_box_shell_host_launch_reuses_profile_and_rejects_self_update(self):
        """An in-box --host launch must find the same persistent account after a restart."""
        with (mock.patch.object(runtime, "inside_box", return_value=True),
              mock.patch.object(runtime.shutil, "which", side_effect=lambda name: name),
              mock.patch.dict(os.environ, {mcode.WORKSPACE_ENV: "/profiles"}, clear=True),
              mock.patch.object(runtime.subprocess, "call", return_value=0) as call):
            runtime.host_main("mcode", ["--profile", "demo", "provider", "list"])
            self.assertEqual(call.call_args.args[0][0], mcode.BINARY)
            self.assertEqual(call.call_args.kwargs["env"][mcode.DATA_ENV], "/profiles/demo")
            with self.assertRaisesRegex(AgentBoxError, "agent-box build"):
                runtime.host_main("mcode", ["update"])
            call.assert_called_once()
