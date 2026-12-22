"""The opt-in container-native browser: Playwright MCP + headless Chromium.

Three things these tests exist to pin down, in order of how much they would
hurt to get wrong:

* **Off is really off.** A default install must add no MCP server, no argv and
  no state directory for either agent.
* **Enabled is invocation-scoped.** Neither the user's ``~/.codex/config.toml``
  nor their Claude configuration may be rewritten to carry a browser server,
  and the box's structural identity must not change -- flipping the switch
  cannot be allowed to destroy an otherwise compatible running container.
* **Sessions do not share writable browser state.** Two concurrent
  Claude/Codex launches in one workspace get separate profiles and separate
  output directories, and neither writes into the mounted project.
"""
import contextlib
import io
import json
import os
import subprocess
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from agent_box import cli as cli_module
from agent_box import runtime, browser
from agent_box.config import Config, HostConfig, NotificationsConfig
from agent_box.workspace import Workspace

from test_runtime import IsolatedRuntimeTest


def browser_config(enabled: bool = True) -> Config:
    """A configuration with the browser tool group on or off."""
    config = Config()
    config.box.browser.enabled = enabled
    return config


class BrowserSessionStateTests(IsolatedRuntimeTest):
    def setUp(self):
        super().setUp()
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name) / "project"
        self.root.mkdir()
        self.workspace = Workspace(self.root, self.root)
        self.runtime_state = runtime.workspace_runtime_state(self.workspace)

    def _session(self, config: Config, agent: str = "claude", container=None):
        with mock.patch.object(runtime, "inspect_workspace_container", return_value=container):
            return runtime.browser_session(config, self.workspace, self.runtime_state, agent)

    def test_host_browser_runner_keeps_the_shared_runtime_free_of_bytecode(self):
        """Browser startup must not write cache files into the box's immutable runtime."""
        with (mock.patch.object(browser, "STATE_ROOT", self.root / "state"),
              mock.patch.object(browser, "ensure_image")):
            command = browser.prepare(self.root / "browser", self.root, self.root)
        runner = Path(command[command.index("_browser") - 1])
        subprocess.run([*command[:command.index("_browser") + 1], "--help"], check=True, timeout=10,
                       capture_output=True)
        self.assertFalse(list(runner.parent.rglob("*.pyc")))

    def test_disabled_creates_no_state_at_all(self):
        self.assertIsNone(self._session(browser_config(False)))
        self.assertFalse(runtime.browser_session_root(self.runtime_state).exists())

    def test_no_browser_session_option_creates_no_state(self):
        """``--no-browser`` keeps the MCP server out although the image has Chromium."""
        config = browser_config()
        config.box.browser.off = True
        self.assertIsNone(self._session(config))
        self.assertFalse(runtime.browser_session_root(self.runtime_state).exists())

    def test_enabled_creates_a_session_private_output_directory(self):
        session_dir = self._session(browser_config())
        self.assertIsNotNone(session_dir)
        self.assertTrue((session_dir / "output").is_dir())
        # Under the workspace's own runtime state, never in the project.
        self.assertTrue(session_dir.is_relative_to(self.runtime_state.root))
        self.assertFalse(session_dir.is_relative_to(self.root))

    def test_shell_and_doctor_get_no_browser_session(self):
        for agent in ("shell", "doctor"):
            with self.subTest(agent=agent):
                self.assertIsNone(self._session(browser_config(), agent))

    def test_concurrent_sessions_get_independent_directories(self):
        """Two launches in one workspace must not share a writable profile."""
        with mock.patch.object(runtime.os, "getpid", return_value=101):
            first = self._session(browser_config(), "claude")
        # The second launch finds the box the first one brought up.
        running = {"State": {"Status": "running"}}
        with mock.patch.object(runtime.os, "getpid", return_value=202):
            second = self._session(browser_config(), "agy", container=running)
        self.assertNotEqual(first, second)
        self.assertTrue((first / "output").is_dir())
        self.assertTrue((second / "output").is_dir())

    def test_a_launch_racing_another_startup_keeps_its_own_directory(self):
        """Both launches can legitimately see "no box running" while the first
        is still starting up; neither may delete the other's fresh state."""
        with mock.patch.object(runtime.os, "getpid", return_value=101):
            first = self._session(browser_config(), "claude", container=None)
        with mock.patch.object(runtime.os, "getpid", return_value=202):
            second = self._session(browser_config(), "codex", container=None)
        self.assertTrue((first / "output").is_dir())
        self.assertTrue((second / "output").is_dir())

    def test_state_is_pruned_only_when_no_box_is_running(self):
        stale = runtime.browser_session_root(self.runtime_state) / "claude-1"
        (stale / "output").mkdir(parents=True)
        aged = time.time() - runtime.BROWSER_SESSION_GRACE_SECONDS - 60
        os.utime(stale, (aged, aged))

        # A running box may hold a detached session using that state.
        self._session(browser_config(), container={"State": {"Status": "running"}})
        self.assertTrue(stale.is_dir())

        # No box means no session of this workspace can still be alive.
        self._session(browser_config(), container=None)
        self.assertFalse(stale.exists())

    def test_stop_removes_every_browser_session(self):
        for name in ("claude-1", "codex-2"):
            (runtime.browser_session_root(self.runtime_state) / name / "output").mkdir(parents=True)
        with mock.patch.object(browser, "stop") as stop:
            runtime.remove_browser_sessions(self.runtime_state)
        stop.assert_called_once_with(self.runtime_state.root.name, "workspace")
        self.assertFalse(runtime.browser_session_root(self.runtime_state).exists())

    def test_unusable_state_warns_and_degrades_to_no_browser(self):
        with mock.patch.object(runtime, "inspect_workspace_container", return_value=None), \
             mock.patch.object(Path, "mkdir", side_effect=OSError("read-only")), \
             mock.patch.object(runtime, "warn") as warn:
            session_dir = runtime.browser_session(
                browser_config(), self.workspace, self.runtime_state, "claude")
        self.assertIsNone(session_dir)
        warn.assert_called_once()
        self.assertIn("browser integration is on", warn.call_args.args[0])


class BrowserMcpArgvTests(unittest.TestCase):
    def test_workspace_client_can_only_connect_to_its_session(self):
        """The agent receives a byte relay, never arbitrary host Podman execution."""
        args = runtime.browser.box_client(Path("/state/browser/claude-1"))
        self.assertEqual(args, ["/usr/bin/python3", "-I", "-S", "/state/browser/claude-1/client.py",
                                "/state/browser/claude-1/mcp.sock"])

    def test_browser_mounts_cannot_expose_a_core_socket_from_the_host(self):
        """A companion browser must honor the same socket boundary as a workspace box."""
        from agent_box.errors import AgentBoxError
        from agent_box.mounts import MountSpec
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            project, core = root / "project", root / "core"
            project.mkdir()
            core.mkdir()
            with mock.patch.dict(os.environ, {"HC_SOCKET": str(core / "core.sock")}):
                with self.assertRaisesRegex(AgentBoxError, "overlaps private host state"):
                    browser.container_command(root / "browser", project, project, [MountSpec(core, True)])
                self.assertTrue(browser.container_command(root / "browser", project, project, []))


class CodexBrowserInjectionTests(IsolatedRuntimeTest):
    def setUp(self):
        super().setUp()
        # An empty Codex home, so a real ~/.codex/config.toml on the machine
        # running the tests cannot add overrides of its own.
        self._codex_tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._codex_tmp.cleanup)
        patch = mock.patch.object(runtime, "CODEX_HOME", Path(self._codex_tmp.name))
        patch.start()
        self.addCleanup(patch.stop)

    def test_disabled_adds_no_mcp_configuration(self):
        command = runtime.codex_command(["exec", "hi"], browser_config(False), None)
        self.assertEqual(command, [
            "codex", "exec", "hi"])

    def test_enabled_registers_the_agent_box_browser_server(self):
        command = runtime.codex_command(
            ["exec", "hi"], browser_config(), Path("/state/browser/codex-7"))
        override = command[command.index("-c") + 1]
        self.assertTrue(override.startswith("mcp_servers.agent_box_browser={"))
        self.assertIn('command="/usr/bin/python3"', override)
        self.assertIn('"/state/browser/codex-7/mcp.sock"', override)

    def test_override_is_valid_toml_naming_a_stdio_server(self):
        import tomllib

        override = runtime.browser_codex_overrides(Path("/state/browser/codex-7"))[0]
        key, _, value = override.partition("=")
        parsed = tomllib.loads(f"x = {value}")["x"]
        self.assertEqual(key, "mcp_servers.agent_box_browser")
        self.assertEqual(parsed["command"], "/usr/bin/python3")
        self.assertEqual(parsed["args"], runtime.browser.box_client(Path("/state/browser/codex-7"))[1:])

    def test_composes_with_chatgpt_desktop_mcp_filtering(self):
        """Both kinds of override reach Codex through the same ephemeral -c
        mechanism; enabling the browser must not stop the desktop-only servers
        from being disabled."""
        with tempfile.TemporaryDirectory() as tmp:
            codex_home = Path(tmp) / "codex"
            codex_home.mkdir()
            config_path = codex_home / "config.toml"
            config_path.write_text(
                "[mcp_servers.node_repl]\n"
                'command = "/usr/lib/chatgpt/resources/cua_node/bin/node_repl"\n'
            )
            before = config_path.read_bytes()
            with mock.patch.object(runtime, "CODEX_HOME", codex_home):
                command = runtime.codex_command(
                    ["exec", "hi"], browser_config(), Path("/state/browser/codex-7"))
            self.assertEqual(before, config_path.read_bytes(),
                             "the host Codex config must never be rewritten")
        overrides = [command[i + 1] for i, arg in enumerate(command) if arg == "-c"]
        self.assertIn("mcp_servers.node_repl.enabled=false", overrides)
        self.assertTrue(any(o.startswith("mcp_servers.agent_box_browser=") for o in overrides))

    def test_composes_with_notifications(self):
        config = Config(host=HostConfig(notifications=NotificationsConfig(
                enabled=True, telegram_token="t", telegram_chat_id="c")),
        )
        config.box.browser.enabled = True
        command = runtime.codex_command(["exec", "hi"], config, Path("/state/b/codex-1"))
        overrides = [command[i + 1] for i, arg in enumerate(command) if arg == "-c"]
        self.assertFalse(any(o.startswith("notify=") for o in overrides))
        self.assertTrue(any(o.startswith("mcp_servers.agent_box_browser=") for o in overrides))


class ClaudeBrowserInjectionTests(unittest.TestCase):
    def test_disabled_adds_no_arguments(self):
        self.assertEqual(runtime.browser_claude_args(None), [])
        self.assertEqual(runtime.claude_session_args(["hi"], []), ["hi"])

    def test_enabled_writes_an_invocation_scoped_mcp_config(self):
        with tempfile.TemporaryDirectory() as tmp:
            session_dir = Path(tmp)
            args = runtime.browser_claude_args(session_dir)
            self.assertEqual(args[0], "--mcp-config")
            written = json.loads(Path(args[1]).read_text())
        server = written["mcpServers"]["agent_box_browser"]
        self.assertEqual(server["command"], "/usr/bin/python3")
        self.assertTrue(server["args"][-1].endswith("mcp.sock"))
        self.assertEqual(server["args"][:2], ["-I", "-S"])
        self.assertTrue(server["args"][-2].endswith("client.py"))

    def test_config_file_lives_in_the_workspace_runtime_state(self):
        with tempfile.TemporaryDirectory() as tmp:
            session_dir = Path(tmp) / "browser" / "claude-1"
            session_dir.mkdir(parents=True)
            path = Path(runtime.browser_claude_args(session_dir)[1])
        self.assertEqual(path.parent, session_dir)

    def test_strict_mcp_config_is_never_passed(self):
        """Without it Claude merges these servers with the user's own; with it
        the user's whole MCP configuration would be ignored."""
        with tempfile.TemporaryDirectory() as tmp:
            self.assertNotIn("--strict-mcp-config", runtime.browser_claude_args(Path(tmp)))

    def test_mcp_config_lands_after_a_positional_prompt(self):
        """--mcp-config is variadic: placed before a prompt it would swallow
        it and try to load the prompt as a second config file."""
        argv = runtime.claude_session_args(
            ["--print", "explain this"], ["--mcp-config", "/state/mcp.json"])
        self.assertEqual(argv, ["--print", "explain this", "--mcp-config", "/state/mcp.json"])

    def test_mcp_config_is_inserted_before_an_explicit_separator(self):
        argv = runtime.claude_session_args(
            ["--model", "opus", "--", "a prompt --with-dashes"],
            ["--mcp-config", "/state/mcp.json"])
        self.assertEqual(argv, [
            "--model", "opus",
            "--mcp-config", "/state/mcp.json", "--", "a prompt --with-dashes"])


class BrowserDoesNotChangeBoxIdentityTests(IsolatedRuntimeTest):
    """Enablement is invocation-level, so an otherwise compatible running box
    must not be destroyed and recreated just because the switch flipped."""

    def test_structural_identity_is_unchanged_by_the_browser_switch(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "project"
            root.mkdir()
            workspace = Workspace(root, root)
            off = runtime.workspace_container_spec(workspace, [], Path.cwd(), browser_config(False))
            on = runtime.workspace_container_spec(workspace, [], Path.cwd(), browser_config(True))
        self.assertEqual(off.base_config_hash, on.base_config_hash)
        self.assertEqual(off.name, on.name)
        policy_label = f"--label={runtime.WORKSPACE_CONTAINER_POLICY_LABEL}="
        self.assertEqual([arg for arg in off.create_argv if not arg.startswith(policy_label)],
                         [arg for arg in on.create_argv if not arg.startswith(policy_label)])

    def test_no_browser_specific_mount_or_env_is_added(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "project"
            root.mkdir()
            args = runtime.container_lifetime_args(
                Workspace(root, root), [], Path.cwd(), browser_config(True))
        joined = " ".join(args)
        self.assertNotIn("playwright", joined.lower())
        self.assertNotIn("chromium", joined.lower())
        # No X11/Wayland/socket passthrough, and no extra capability.
        self.assertNotIn("/tmp/.X11-unix", joined)
        self.assertNotIn("--cap-add", joined)
        self.assertIn("--cap-drop=all", args)
        self.assertIn("--security-opt=no-new-privileges", args)


class HostModeTests(IsolatedRuntimeTest):
    """`--host` runs the user's own installed CLI. The browser lives in the
    image, so there is nothing to give it -- and host agent configuration is
    never rewritten to fake one."""

    def test_host_launch_gets_no_browser_arguments(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "project"
            root.mkdir()
            captured = {}

            def fake_call(argv, **kwargs):
                captured["argv"] = argv
                return 0

            for agent in ("claude", "codex"):
                with self.subTest(agent=agent), \
                     mock.patch.object(runtime.shutil, "which", return_value=f"/usr/bin/{agent}"), \
                     mock.patch.object(
                         runtime, "resolve_workspace", return_value=Workspace(root, root)), \
                     mock.patch.object(runtime, "load_config", return_value=browser_config(True)), \
                     mock.patch.object(runtime.claude_settings, "reconcile_claude_settings"), \
                     mock.patch.object(runtime.subprocess, "call", side_effect=fake_call):
                    runtime.host_main(agent, ["--version"])
                joined = " ".join(captured["argv"])
                self.assertNotIn("--mcp-config", joined)
                self.assertNotIn("agent_box_browser", joined)
                self.assertNotIn("playwright", joined)

    def test_host_mode_writes_no_browser_state(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "project"
            root.mkdir()
            workspace = Workspace(root, root)
            with mock.patch.object(runtime.shutil, "which", return_value="/usr/bin/codex"), \
                 mock.patch.object(runtime, "resolve_workspace", return_value=workspace), \
                 mock.patch.object(runtime, "load_config", return_value=browser_config(True)), \
                 mock.patch.object(runtime.subprocess, "call", return_value=0):
                runtime.host_main("codex", ["--version"])
            state = runtime.browser_session_root(runtime.workspace_runtime_state(workspace))
            self.assertFalse(state.exists())


class DoctorBrowserDiagnosticsTests(IsolatedRuntimeTest):
    def test_health_checks_run_in_the_managed_image_without_network_or_pull(self):
        """Doctor checks real rendering but never installs a missing image."""
        with mock.patch.object(browser.subprocess, "run", return_value=mock.Mock(returncode=0, stdout="123", stderr="")) as run:
            self.assertIn("OK", browser.diagnose())
        args = run.call_args_list[0].args[0]
        self.assertIn("--network=none", args)
        self.assertIn("--pull=never", args)
        self.assertIn(browser.IMAGE, args)

    def test_information_commands_do_not_prepare_session_tools_in_either_mode(self):
        """Even the first help or version query must not download Playwright or open a desktop."""
        root = Path(self._state_tmp.name) / "project"
        root.mkdir()
        config = browser_config()
        config.host.personal_browser.enabled = True
        for args in (["doctor"], ["claude", "--help"], ["claude", "--version"],
                     ["codex", "--version"], ["codex", "--help"]):
            for host in (False, True):
                if host and args == ["doctor"]:
                    continue
                with (self.subTest(host=host, args=args),
                      mock.patch.object(runtime.host_podman, "require"),
                      mock.patch.object(runtime, "resolved_workspace", return_value=Workspace(root, root)),
                      mock.patch.object(runtime, "load_config", return_value=config),
                      mock.patch.object(runtime, "tmux_enabled", return_value=False),
                      mock.patch.object(runtime.shutil, "which", return_value="/fixture/agent"),
                      mock.patch.object(runtime, "ensure_workspace_image", return_value="fixture-image"),
                      mock.patch.object(runtime, "launch_in_workspace_container", return_value=0),
                      mock.patch.object(runtime.subprocess, "call", return_value=0),
                      mock.patch.object(runtime, "browser_session", return_value=root / "session") as session,
                      mock.patch.object(browser, "diagnose", return_value="browser image missing"),
                      mock.patch.object(browser, "prepare", return_value=["test"]) as prepare,
                      mock.patch.object(runtime.personal_browser, "prepare", return_value=([], "test")) as personal):
                    if host:
                        self.assertEqual(runtime.host_main(args[0], args[1:]), 0)
                    else:
                        with self.assertRaises(SystemExit) as result:
                            runtime.runtime_main(args, runtime.PACKAGE_ROOT)
                        self.assertEqual(result.exception.code, 0)
                    session.assert_not_called()
                    prepare.assert_not_called()
                    personal.assert_not_called()

    def test_prompt_looking_like_help_preserves_session_tools(self):
        """Arguments after -- are literal session input in both launch modes."""
        for agent in ("claude", "codex"):
            with self.subTest(agent=agent):
                self.assertTrue(runtime.browser_invocation(agent, ["--", "--help"]))

    def _doctor_env(self, config: Config) -> list[str]:
        captured = {}

        def fake_launch(spec, workspace, command, extra_env, process_env=None):
            captured["env"] = extra_env
            return 0

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "project"
            root.mkdir()
            with mock.patch.object(runtime.host_podman, "require"), \
                 mock.patch.object(runtime, "resolve_workspace", return_value=Workspace(root, root)), \
                 mock.patch.object(runtime, "load_config", return_value=config), \
                 mock.patch.object(runtime, "ensure_workspace_image", return_value="sha256:test-image"), \
                 mock.patch.object(browser, "diagnose", return_value="browser image missing"), \
                 mock.patch.object(runtime, "workspace_container_spec"), \
                 mock.patch.object(runtime, "launch_in_workspace_container", side_effect=fake_launch), \
                 self.assertRaises(SystemExit):
                runtime.runtime_main(["doctor"], runtime.PACKAGE_ROOT)
        return captured["env"]

    def test_doctor_is_told_the_browser_is_off(self):
        self.assertIn("AGENT_BOX_BROWSER=0", self._doctor_env(browser_config(False)))

    def test_doctor_is_told_the_browser_is_on(self):
        self.assertIn("AGENT_BOX_BROWSER=1", self._doctor_env(browser_config(True)))

    def test_doctor_refreshes_only_the_isolated_build_state(self):
        """Doctor must mint its refresh marker in the fixture, never host state."""
        isolated_refresh = runtime.STATE_ROOT / "build/tools-refresh"
        self.assertEqual(runtime.TOOLS_REFRESH_FILE, isolated_refresh)
        self.assertFalse(isolated_refresh.exists())
        self._doctor_env(browser_config(False))
        self.assertEqual(isolated_refresh.read_text(), "initial\n")


class ConfigSurfaceTests(unittest.TestCase):
    """`agent-box config` has to show the switch and say what it means: this
    is the only place a user learns that the browser lives inside the same
    trust boundary as their project."""

    def _show(self, config: Config) -> str:
        buffer = io.StringIO()
        with mock.patch.object(cli_module, "effective_config", return_value=config), \
             contextlib.redirect_stdout(buffer):
            cli_module.config_show()
        return buffer.getvalue()

    def _browser_line(self, config: Config) -> str:
        from test_workflow_config import show_paths
        return show_paths(self._show(config))["box.browser.enabled"]

    def test_config_show_reports_the_switch_off(self):
        line = self._browser_line(browser_config(False))
        self.assertEqual(line, "off")

    def test_config_show_reports_the_switch_on_and_where_it_runs(self):
        line = self._browser_line(browser_config(True))
        self.assertTrue(line.startswith("on "))
        self.assertIn("isolated browser container per session", line)
        self.assertIn("--host", line)

    @contextlib.contextmanager
    def _isolated_config_ui(self, config: Config, answer=None):
        """Run the interactive UI without touching anything the user owns.

        Every derived artifact it writes -- the credential file, Claude's
        settings.json, the Flow-Next hooks, the symlink and shell rc line the
        PATH step would install -- belongs to the real host, so all of them
        are stubbed; only the Config handed to save_config matters here.
        """
        from agent_box import config_menu
        changed = Config.from_dict(config.to_dict())
        if answer is not None:
            changed.box.browser.enabled = answer
        with mock.patch.object(cli_module, "load_config", return_value=config), \
             mock.patch.object(cli_module, "save_config") as save, \
             mock.patch.object(config_menu, "edit", return_value=config_menu.EditResult(changed)), \
             mock.patch.object(runtime, "apply_config", return_value=[]):
            buffer = io.StringIO()
            with contextlib.redirect_stdout(buffer):
                cli_module.config_interactive()
            yield save, buffer.getvalue()

    def _interactive(self, config: Config, answer: bool) -> Config:
        with self._isolated_config_ui(config, answer) as (save, _output):
            return save.call_args.args[0]

    def test_interactive_config_can_turn_the_browser_on(self):
        self.assertTrue(self._interactive(browser_config(False), True).box.browser.enabled)

    def test_interactive_config_can_turn_the_browser_off(self):
        self.assertFalse(self._interactive(browser_config(True), False).box.browser.enabled)

    def test_pressing_enter_keeps_the_stored_answer(self):
        self.assertFalse(self._interactive(browser_config(False), None).box.browser.enabled)
        self.assertTrue(self._interactive(browser_config(True), None).box.browser.enabled)

    def test_menu_explains_the_browser_trust_boundary(self):
        from agent_box.config_menu import help_for
        text = help_for(("box", "browser", "enabled"))
        self.assertIn("browser", text)
        self.assertIn("isolated browser", text)
        self.assertIn("Project", text)
        self.assertIn("Host sessions", text)


if __name__ == "__main__":
    unittest.main()
