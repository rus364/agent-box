"""Recovery binds Antigravity Desktop panes to the original root conversation and account."""

from contextlib import nullcontext, redirect_stderr, redirect_stdout
import io
import json
import os
from pathlib import Path
import subprocess
import tempfile
from types import SimpleNamespace
import unittest
from unittest import mock

from test_notify_service import fixture_route

from agent_box import agy, agy_bridge, agy_settings, herdr, herdr_pane, host_k3s, notify, paths, runtime
from agent_box.config import Config
from agent_box.errors import AgentBoxError, HerdrStateUnavailable
from agent_box.launch_options import LaunchOptions
from agent_box.workspace import Workspace


CONVERSATION = "12345678-abcd-1234-abcd-123456789012"


class AgyHerdrTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.home = self.root / "profile"
        self.cwd = self.root / "worktree" / "subdir"
        self.cwd.mkdir(parents=True)
        self.enterContext(mock.patch.object(paths, "CONTAINER_AGY_ROOT", self.home))
        self.enterContext(mock.patch.dict(os.environ, {}, clear=True))

    @staticmethod
    def _json(path, data):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(data))

    def test_menu_uses_the_native_icon_for_both_launch_modes(self):
        """The generated entries use the shipped Antigravity icon and the normal admission commands."""
        programs = dict(herdr._programs())
        for mode, flags in (("host", ["--host"]), ("box", [])):
            entry = programs[f"agent-box-agy-{mode}"]
            self.assertEqual(entry["icon"], "icons/antigravity.svg")
            self.assertEqual(entry["run"], ["agent-box", *flags, "agy"])

    def test_hook_reconciliation_preserves_customizations_and_emits_inactive_reply(self):
        """Desktop identity can retire independently of the two notification hooks."""
        path = paths.agy_hooks_path()
        personal = {"enabled": True, "Stop": [{"type": "command", "command": "true"}]}
        self._json(path, {"personal": personal})
        self.assertTrue(agy_settings.reconcile_hooks(self.home, notify=True, herdr_desktop=True))
        result = subprocess.run(["/bin/sh", "-c", agy_settings.herdr_hook_command()],
                                capture_output=True, text=True, env={}, check=True, timeout=5)
        self.assertEqual(result.stdout, "{}\n")
        data = json.loads(path.read_text())
        self.assertEqual(data[agy_settings.HERDR_KEY], agy_settings.herdr_hook_entry())
        self.assertTrue(agy_settings.reconcile_hooks(self.home, herdr_desktop=False))
        self.assertEqual(json.loads(path.read_text()), {
            "personal": personal, agy_settings.NOTIFY_KEY: agy_settings.NOTIFY_HOOK,
            agy_settings.TURN_KEY: {
                "enabled": True, "PreInvocation": [{"type": "command", "command": "exec agent-box notify agy"}],
            },
        })
        data[agy_settings.HERDR_KEY]["enabled"] = False
        self._json(path, data)
        report = []
        self.assertEqual(agy_settings.cleanup(self.home, report=report), [])
        del data[agy_settings.NOTIFY_KEY]
        del data[agy_settings.TURN_KEY]
        self.assertEqual(json.loads(path.read_text()), data)
        self.assertTrue(any(agy_settings.HERDR_KEY in line for line in report))

    def test_root_identity_requires_native_event_and_exact_parent(self):
        """Antigravity always gets JSON, while only root events from its pane can bind recovery."""
        other = "00000000-0000-0000-0000-000000000000"
        os.environ.update({herdr.RUN_ENV: "agy/" + "a" * 32, herdr.ROOT_PID_ENV: "500"})
        for event, root, parent, accepted in (
                ("SessionStart", None, 500, True), ("PreInvocation", CONVERSATION, 500, True),
                ("PreInvocation", other, 500, False), ("Stop", None, 500, False),
                ("SessionStart", None, 501, False)):
            with self.subTest(event=event, root=root, parent=parent):
                payload = {"hookEventName": event, "conversationId": CONVERSATION}
                if root is not None:
                    payload["rootConversationId"] = root
                with (mock.patch.object(herdr.os, "getppid", return_value=parent),
                      mock.patch.object(herdr.sys, "stdin", SimpleNamespace(buffer=io.BytesIO(json.dumps(payload).encode()))),
                      mock.patch.object(herdr, "save_conversation") as save,
                      redirect_stdout(io.StringIO()) as output):
                    herdr.identity_hook()
                self.assertEqual(output.getvalue(), "{}\n")
                if accepted:
                    save.assert_called_once_with(["agy", "a" * 32], CONVERSATION)
                else:
                    save.assert_not_called()

    def test_oauth_uses_file_evidence_or_verified_login_status(self):
        """Recovery requires native OAuth evidence when a Gemini key is absent or unused."""
        settings = {"modelProvider": "gemini"}
        key_env = {"GEMINI_API_KEY": "private-key"}
        for filename in paths.agy_oauth_paths(self.home):
            filename.parent.mkdir(parents=True, exist_ok=True)
            filename.write_text("private-token")
            with mock.patch.object(herdr.subprocess, "run") as probe:
                account = herdr.native_account("agy", self.home, {})
                for environment, provider in (({}, settings), ({"GEMINI_API_KEY": ""}, settings), (key_env, {})):
                    self.assertEqual(herdr.native_account("agy", self.home, environment, settings=provider), account)
                keyed = herdr.native_account("agy", self.home, key_env, settings=settings)
                self.assertEqual(keyed[0], "gemini")
                self.assertNotIn("private-key", repr(keyed))
            self.assertEqual(account[0], "oauth-files")
            self.assertNotIn("private-token", repr(account))
            probe.assert_not_called()
            filename.unlink()
        result = subprocess.CompletedProcess([], 0, b"Signed in as fixture@example.invalid (Google OAuth).\n", b"")
        self._json(paths.agy_settings_path(), settings)
        with (mock.patch.object(agy, "in_managed_workspace", return_value=False),
              mock.patch.object(agy, "executable", return_value="/test/agy"),
              mock.patch.object(herdr.subprocess, "run", return_value=result) as probe):
            account = herdr.native_account("agy", self.home, {}, settings=settings)
            self.assertEqual(account[0], "oauth-status")
            self.assertNotIn("fixture@example.invalid", repr(account))
            self.assertEqual(probe.call_args.args[0], ["/test/agy", "login", "--status"])
            self.assertEqual(probe.call_args.kwargs["timeout"], 5)
            self.assertEqual(probe.call_args.kwargs["env"]["HOME"], str(paths.HOST_HOME))
            self.assertIsNone(herdr.native_account("agy", self.home, {"HOME": "/unverified-home"}))
            self.assertIsNotNone(herdr.provider_settings("agy", self.cwd, {}))
            result.stdout = b"Sign in first."
            self.assertIsNone(herdr.provider_settings("agy", self.cwd, {}))

    def test_api_key_and_worktree_trust_are_bound_but_browser_registrations_are_transient(self):
        """A sibling's trust or browser changes cannot invalidate the original workspace binding."""
        env = {"GEMINI_API_KEY": "private-key"}
        path = paths.agy_settings_path()
        self._json(path, {"modelProvider": "gemini"})
        unconfirmed = herdr.provider_settings("agy", self.cwd, env)
        self.assertIsNotNone(unconfirmed)
        with mock.patch.object(agy, "oauth_status_fingerprint", return_value=None):
            self.assertIsNone(herdr.provider_settings("agy", self.cwd, {}))
        self.assertNotEqual(unconfirmed, herdr.provider_settings("agy", self.cwd, {"GEMINI_API_KEY": "different"}))
        self._json(path, {"modelProvider": "gemini", "trustedWorkspaces": {str(self.cwd.parent): True}})
        confirmed = herdr.provider_settings("agy", self.cwd, env, confirmed=True)
        self.assertNotEqual(unconfirmed, confirmed)
        self._json(path, {"modelProvider": "gemini", "trustedWorkspaces": {
            str(self.cwd.parent): True, str(self.root / "sibling"): False}})
        isolated, personal = agy_bridge.server_names()
        self._json(paths.agy_mcp_path(), {"mcpServers": {personal: agy_bridge.server_entry(personal)}})
        persistent = herdr.provider_settings("agy", self.cwd, env, confirmed=True)
        self.assertNotEqual(persistent, confirmed)
        (paths.agy_config_dir() / agy_bridge.LOCK).touch()
        agy_bridge.reconcile_servers(self.home, (isolated, personal), False)
        self.assertEqual(herdr.provider_settings("agy", self.cwd, env, confirmed=True), persistent)
        self.assertEqual(agy_bridge.cleanup(self.home), [])
        self.assertEqual(herdr.provider_settings("agy", self.cwd, env, confirmed=True), persistent)
        self._json(self.cwd.parent / ".agents" / "skills.json", {"entries": [{"path": "/skills"}]})
        self.assertNotEqual(herdr.provider_settings("agy", self.cwd, env, confirmed=True), persistent)

    def test_empty_mcp_registry_keeps_recovery_policy_valid(self):
        """Only the native MCP placeholder equals a missing file for recovery purposes."""
        env = {"GEMINI_API_KEY": "private-key"}
        self._json(paths.agy_settings_path(), {"modelProvider": "gemini"})
        policy = herdr.provider_settings("agy", self.cwd, env)
        self.assertIsNotNone(policy)
        registry = paths.agy_mcp_path()
        registry.parent.mkdir()
        registry.touch()
        self.assertEqual(herdr.provider_settings("agy", self.cwd, env), policy)
        for contents in (b" \n", b"{"):
            with self.subTest(contents=contents):
                registry.write_bytes(contents)
                self.assertIsNone(herdr.provider_settings("agy", self.cwd, env))
                self.assertEqual(registry.read_bytes(), contents)
        self._json(registry, {"mcpServers": {"custom": {"command": "local-tool"}}})
        self.assertNotEqual(herdr.provider_settings("agy", self.cwd, env), policy)
        registry.write_bytes(b"")
        paths.agy_hooks_path().touch()
        self.assertIsNone(herdr.provider_settings("agy", self.cwd, env))

    def test_resume_selectors_are_exact_and_support_native_aliases(self):
        """Only a plain launch or a recognized selector can be replayed as an exact conversation."""
        for args in (["-c"], ["--continue"], ["--conversation", CONVERSATION],
                     ["--resume", CONVERSATION], ["-r=" + CONVERSATION]):
            self.assertTrue(herdr.agy_selector(args), args)
        for args in (["-r", "latest"], ["--continue", "prompt"], ["--settings", "file.json"]):
            self.assertFalse(herdr.agy_selector(args), args)
        self.assertEqual(herdr.RESUME_SELECTOR["agy"], "--conversation")

    def test_manual_recovery_lists_conversations_in_the_original_mode(self):
        """Without verified recovery evidence the hint uses a native listing and asks for its ID."""
        workspace = str(self.cwd.parent)
        with mock.patch.object(paths, "public_launcher", return_value="/test/agent-box"):
            for host in (False, True):
                with self.subTest(host=host):
                    notice = herdr.direct_notice("agy", host, workspace=workspace, args=["--resume", CONVERSATION])
                    prefix = f"agent-box {'--host ' if host else ''}--workspace {workspace} agy"
                    self.assertIn(f"{prefix} conversations list", notice)
                    self.assertIn(f"{prefix} --conversation ID", notice)
                    self.assertIn("original account", notice)
                    self.assertNotIn(CONVERSATION, notice)

    def test_box_recovery_requires_the_private_state_and_rechecks_confirmed_policy(self):
        """Ordinary recovery rechecks private state and policy. Guided setup can only reattach."""
        workspace = Workspace(self.cwd.parent, self.cwd)
        state = self.root / "state"
        private = self.root / "host-private"
        self.enterContext(mock.patch.object(paths, "HOST_PRIVATE_STATE_ROOT", private))
        self.enterContext(mock.patch.object(paths, "STATE_ROOT", state))
        self.enterContext(mock.patch.object(runtime, "STATE_ROOT", state))
        self.enterContext(mock.patch.object(runtime, "inside_box", return_value=False))
        self.enterContext(mock.patch.dict(os.environ, {"HC_TERMINAL_SOCKET": "/fixture", "HC_TERMINAL_ID": "t1"}))
        self.enterContext(mock.patch.object(herdr, "terminal", return_value=True))
        self.enterContext(mock.patch.object(herdr, "terminal_created", return_value=23))
        for stream in ("stdin", "stdout"):
            self.enterContext(mock.patch(f"sys.{stream}.isatty", return_value=True))
        config = Config()
        config.host.herdr_desktop = True
        options = LaunchOptions(agy_state=True)
        spec = SimpleNamespace(name="box", base_config_hash="base", extra_mounts_hash=runtime.explicit_mounts_hash([]),
                               recovery_config_hash="recovery")
        source = paths.agy_state_root(state, runtime.workspace_identity(workspace))
        admitted = {"Id": "box-id", "HostConfig": {"IpcMode": "private"}, "Mounts": []}
        key = "d" * 32

        self.enterContext(mock.patch.object(runtime, "launch_config", return_value=config))
        self.enterContext(mock.patch.object(runtime, "resolved_workspace", return_value=workspace))
        self.enterContext(mock.patch.object(runtime, "inspect_workspace_container", return_value=admitted))
        self.enterContext(mock.patch.object(runtime, "protect_container_mounts"))
        self.enterContext(mock.patch.object(runtime, "private_host_state", return_value=nullcontext([])))
        self.enterContext(mock.patch.object(runtime.host_k3s, "admission_lock", return_value=nullcontext()))
        self.enterContext(mock.patch.object(runtime.host_podman, "require"))
        self.enterContext(mock.patch.object(herdr, "box_running", return_value=False))
        self.enterContext(mock.patch.object(herdr, "check_recovery_admission"))
        self.enterContext(mock.patch.object(herdr, "check_admitted_access"))
        creation = {"format_version": runtime.migrations.BOX_POLICY.version, "workflow_mount": False}
        self.enterContext(mock.patch.object(herdr, "box_creation_policy", return_value=creation))
        self.enterContext(mock.patch.object(herdr, "box_runtime_package", return_value=self.root / "package"))
        self.enterContext(mock.patch.object(herdr, "protected_launchers", return_value=(["agent-box"], None, [])))
        native = self.enterContext(mock.patch.object(herdr, "native_policy", return_value="a" * 64))
        self.enterContext(mock.patch.object(herdr, "keep_recovery_dependencies", return_value=nullcontext()))
        self.enterContext(mock.patch.object(herdr.subprocess, "Popen"))
        self.enterContext(mock.patch.object(herdr, "read_binding", return_value=(CONVERSATION, "b" * 64, "")))

        ephemeral = "c" * 32
        herdr.start_record(ephemeral, "agy", workspace, config, options, ["-c"], "", created_ms=23, spec=spec)
        record = herdr.read_receipt(herdr.private_root() / ephemeral)
        self.assertFalse(record["agy_state"])
        self.assertFalse(record["cold"])

        admitted["Mounts"] = [{"Type": "bind", "RW": True, "Destination": str(self.home), "Source": str(source)}]
        herdr.start_record(key, "agy", workspace, config, options, ["-c"], "", created_ms=23, spec=spec)
        record = herdr.read_receipt(herdr.private_root() / key)
        self.assertTrue(record["agy_state"])
        self.assertTrue(record["cold"])

        guided = "f" * 32
        herdr.start_record(guided, "agy", workspace, config, options, ["guided prompt"], "",
                           created_ms=23, spec=spec, allow_cold=False)
        guided_record = herdr.read_receipt(herdr.private_root() / guided)
        self.assertTrue(guided_record["agy_state"])
        self.assertFalse(guided_record["cold"])
        with (mock.patch.object(runtime, "runtime_main") as launch,
              self.assertRaisesRegex(AgentBoxError, "cannot safely restore this conversation automatically")):
            herdr.restore(guided)
        launch.assert_not_called()

        def replace(args, package, restored_options):
            self.assertEqual(args, ["agy", "--conversation", CONVERSATION])
            self.assertTrue(restored_options.agy_state)
            with (mock.patch.object(herdr, "native_policy", return_value="c" * 64),
                  self.assertRaisesRegex(HerdrStateUnavailable, "native provider settings changed")):
                herdr.start_record("e" * 32, "agy", workspace, config, restored_options,
                                   args[1:], "", created_ms=23, spec=spec)
            # The initial policy still matches. The confirmed trust differs.
            with self.assertRaisesRegex(HerdrStateUnavailable, "confirmed Antigravity"):
                herdr.start_record("e" * 32, "agy", workspace, config, restored_options,
                                   args[1:], "", created_ms=23, spec=spec)

        with mock.patch.object(runtime, "runtime_main", side_effect=replace) as launch:
            herdr.restore(key)
        launch.assert_called_once()
        self.assertTrue(any(call.kwargs.get("confirmed") for call in native.call_args_list))

        # Guided setup can also reattach without starting a new provider.
        labels = {runtime.WORKSPACE_CONTAINER_LABEL: "true",
                  runtime.WORKSPACE_CONTAINER_WORKSPACE_LABEL: runtime.workspace_identity(workspace),
                  runtime.WORKSPACE_CONTAINER_BASE_CONFIG_LABEL: "base",
                  runtime.WORKSPACE_CONTAINER_EXTRA_MOUNTS_LABEL: spec.extra_mounts_hash}
        admitted["Config"] = {"Labels": labels}
        with (mock.patch.object(herdr, "box_running", return_value=True),
              mock.patch("agent_box.sessions.tmux_sessions", return_value=["agy-" + guided]),
              mock.patch.object(herdr, "observe"),
              mock.patch.object(herdr, "publish"),
              mock.patch.object(runtime, "attach_main", return_value=0) as attach,
              mock.patch.object(runtime.TmuxSession, "recorded_status", return_value=None),
              mock.patch.object(runtime, "runtime_main") as launch):
            self.assertEqual(herdr.restore(guided), 0)
            launch.assert_not_called()
        attach.assert_called_once_with(["agy-" + guided], "", observe_desktop=False, container_id=admitted["Id"],
                                       recovery_scope=herdr.recovery_scope(guided_record, guided))


    def test_native_reports_are_forwarded_and_blocked_episodes_notify_once(self):
        """The same OSC frame reaches Desktop and Telegram without parsing the replay twice."""
        seen = []
        reports = herdr_pane.Reports("agy", notify.AgyStatusWatcher(seen.append))
        incoming = bytearray()
        report = b"state=blocked:app=antigravity:kind=permission"
        frame = herdr_pane.OPEN + b"state=blocked:kind=permission:app=antigravity\x07"
        self.assertEqual(reports.feed(frame[:12], incoming), b"")
        self.assertEqual(reports.feed(frame[12:] + frame, incoming), herdr_pane.passthrough_frame(report) * 2)
        self.assertEqual(seen, ["permission"])
        reports.request_replay()
        self.assertIn(herdr_pane.passthrough_frame(report), reports.replay())
        self.assertEqual(seen, ["permission"])
        reports.feed(herdr_pane.OPEN + b"state=working\x07" + herdr_pane.OPEN + b"state=blocked:kind=auth\x07", incoming)
        self.assertEqual(seen, ["permission", "resumed", "auth"])

    def test_tmux_without_passthrough_keeps_the_admitted_notification_watcher(self):
        """Hosts and boxes can notify about blocked episodes when tmux cannot relay Desktop status."""
        key = "a" * 32
        grant = fixture_route()
        marker = {herdr.RUN_ENV: f"agy/{key}"}
        watcher_type = notify.AgyStatusWatcher
        for boxed in (False, True):
            seen = []
            command = ["/tools/agy"]
            env = {"TMUX_PANE": "%1", host_k3s.CHILD_ENV: "reservation"}
            if boxed:
                command = [key, "launcher", "_herdr-start", "agy", key, *command]
                env[notify.NOTIFY_OFF_ENV] = "1"  # The shared tmux server has no grant for this pane.
            else:
                env.update(marker | grant | {herdr.HELPERS_ENV: "tmux"})

            def tmux(argv, **kwargs):
                return subprocess.CompletedProcess(argv, int("allow-passthrough" in argv))

            with (self.subTest(boxed=boxed), mock.patch.dict(os.environ, env, clear=True),
                  mock.patch.object(runtime, "inside_box", return_value=boxed),
                  mock.patch("agent_box.herdr_identity.pane_environment", return_value=marker | grant),
                  mock.patch.object(herdr_pane.subprocess, "run", side_effect=tmux) as tmux_run,
                  mock.patch.object(herdr_pane, "TerminalProxy") as relay,
                  mock.patch.object(herdr_pane.signal, "signal") as signal,
                  mock.patch.object(herdr_pane.os, "execvpe") as execute,
                  mock.patch.object(notify, "AgyStatusWatcher", side_effect=lambda **_: watcher_type(seen.append)) as watcher,
                  redirect_stderr(io.StringIO())):
                proxy = relay.return_value

                def feed_events():
                    feed = relay.call_args.kwargs["output_filter"]
                    incoming = bytearray()
                    working = herdr_pane.OPEN + b"state=working\x07"
                    output = b""
                    for kind in (b"permission", b"question", b"auth"):
                        blocked = herdr_pane.OPEN + b"state=blocked:kind=" + kind + b"\x07"
                        output += working + blocked * 2
                    self.assertEqual(feed(herdr_pane.OPEN + b"?\x07" + output, incoming), output)
                    self.assertEqual(incoming, herdr_pane.CAPABILITIES)
                    return -15

                proxy.wait.side_effect = feed_events
                self.assertEqual(herdr_pane.run("agy", command), 143)
                self.assertEqual(seen, ["permission", "resumed", "question", "resumed", "auth"])
                watcher.assert_called_once()
                self.assertEqual({name: watcher.call_args.kwargs["environment"][name] for name in grant}, grant)
                execute.assert_not_called()
                signal.assert_not_called()
                self.assertNotIn("replay_output", relay.call_args.kwargs)
                expected_actions = ["set-option"] if boxed else ["wait-for", "set-hook", "set-option"]
                self.assertEqual([call.args[0][1] for call in tmux_run.call_args_list], expected_actions)
                if not boxed:
                    self.assertEqual(tmux_run.call_args_list[1].args[0][2], "-u")
                proxy.start.assert_called_once()
                proxy.close.assert_called_once()
                launch = proxy.start.call_args.args[0]
                self.assertEqual(launch[4:], ["_herdr-provider", *(command[1:] if boxed else command)])
                launched_env = proxy.start.call_args.kwargs["env"]
                self.assertEqual(launched_env[herdr.RUN_ENV], marker[herdr.RUN_ENV])
                self.assertEqual(launched_env[host_k3s.CHILD_ENV], "reservation")
                self.assertEqual(launched_env["TERM_PROGRAM"], "ghostty")
                for name, value in grant.items():
                    self.assertEqual(launched_env[name], value)

    def test_tmux_without_passthrough_execs_without_an_agy_notification_grant(self):
        """An opt-out, incomplete box grant or different provider keeps the ordinary exec path."""
        grant = fixture_route()
        key = "a" * 32
        for agent, boxed, admitted in (
            ("agy", False, grant | {notify.NOTIFY_OFF_ENV: "1"}),
            ("agy", True, {next(iter(grant)): next(iter(grant.values()))}),
            ("codex", False, grant),
        ):
            parent = {"TMUX_PANE": "%1", host_k3s.CHILD_ENV: "reservation"}
            parent.update(grant if boxed else admitted)
            command = [key if boxed else "--status-only", agent]
            with (self.subTest(agent=agent, boxed=boxed), mock.patch.dict(os.environ, parent, clear=True),
                  mock.patch.object(runtime, "inside_box", return_value=boxed),
                  mock.patch("agent_box.herdr_identity.pane_environment", return_value=admitted.copy()),
                  mock.patch.object(herdr_pane.subprocess, "run", return_value=subprocess.CompletedProcess([], 1)),
                  mock.patch.object(herdr_pane, "TerminalProxy") as relay,
                  mock.patch.object(notify, "AgyStatusWatcher") as watcher,
                  mock.patch.object(herdr_pane.os, "execvpe", side_effect=SystemExit) as execute,
                  redirect_stderr(io.StringIO()), self.assertRaises(SystemExit)):
                herdr_pane.run(agent, command)
            relay.assert_not_called()
            watcher.assert_not_called()
            execute.assert_called_once()
            self.assertEqual(execute.call_args.args[1][4:], ["_herdr-provider", agent])
            self.assertEqual(execute.call_args.args[2][host_k3s.CHILD_ENV], "reservation")
