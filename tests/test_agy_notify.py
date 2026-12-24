"""Antigravity hooks acknowledge every call and receive only their launch's notification grant."""

import contextlib
import io
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest import mock

from agent_box import cli, notify, runtime
from agent_box.config import Config
from agent_box.herdr_pane import CAPABILITIES, OPEN, Reports
from agent_box.launch_options import LaunchOptions
from agent_box.workspace import Workspace
from test_notify_service import fixture_route
from test_runtime import IsolatedRuntimeTest


class AgyNotifyTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(mock.patch.dict(os.environ, {}, clear=True))
        self.enterContext(mock.patch.object(runtime, "inside_box", return_value=False))
        self.transcript = root / "transcript.jsonl"
        self.transcript.write_text('\n'.join(map(json.dumps, (
            {"type": "USER_INPUT", "content": "Next request"},
            {"type": "PLANNER_RESPONSE", "content": "tool call details", "tool_calls": [{"name": "git"}]},
            {"type": "PLANNER_RESPONSE", "content": "The final response."},
        ))))
        self.payload = {"hookEventName": "Stop", "conversationId": "root", "rootConversationId": "root",
                        "cwd": "/home/fixture/project", "transcriptPath": str(self.transcript),
                        "terminationReason": "NO_TOOL_CALL"}
        config = Config()
        bot = config.host.notifications
        bot.enabled, bot.telegram_token, bot.telegram_chat_id = True, "host-fixture", "43"
        self.read_credentials = self.enterContext(mock.patch("agent_box.config.load_config", return_value=config))
        self.send = self.enterContext(mock.patch.object(notify, "telegram_send"))
        self.report = self.enterContext(mock.patch.object(notify, "telegram_send_rich_report"))

    def hook(self, **overrides):
        with contextlib.redirect_stdout(io.StringIO()) as output:
            notify.notify_agy(json.dumps({**self.payload, **overrides}))
        self.assertEqual(output.getvalue(), "{}\n")

    def test_pre_invocation_only_marks_the_root_turn_busy(self):
        """The hook must acknowledge children without invalidating a parent's queue or sending a notice."""
        route = fixture_route()
        with (mock.patch.dict(os.environ, route, clear=True),
              mock.patch.object(notify.notify_service, "submit") as submit):
            self.hook(hookEventName="PreInvocation", prompt="private")
            self.hook(hookEventName="PreInvocation", conversationId="child")
            os.environ[notify.NOTIFY_OFF_ENV] = "1"
            self.hook(hookEventName="PreInvocation")
        submit.assert_called_once_with(route, "agy", "started", "")
        self.send.assert_not_called()
        self.report.assert_not_called()

    def test_parallel_background_tasks_leave_one_final_planner_response(self):
        """Each wait runs Stop. Only the last result can make the assistant reply final."""
        with mock.patch.object(notify, "_agy_reply") as reply:
            for execution in range(3):
                self.hook(fullyIdle=False, executionNum=execution)
            reply.assert_not_called()
        self.hook(fullyIdle=True, executionNum=3)
        self.report.assert_called_once_with("Antigravity", "project", "Turn finished", "The final response.", session_id="")
        self.send.assert_not_called()

    def test_only_boolean_false_can_suppress_a_completion(self):
        """A missing or unfamiliar idle flag cannot establish that background work remains."""
        for fields in ({}, {"fullyIdle": None}, {"fullyIdle": 0}, {"fullyIdle": "false"}, {"fullyIdle": []}):
            with self.subTest(fields=fields):
                self.report.reset_mock()
                self.hook(**fields)
                self.report.assert_called_once_with("Antigravity", "project", "Turn finished", "The final response.", session_id="")
        self.send.assert_not_called()

    def test_stop_acknowledges_even_in_a_project_with_broken_configuration(self):
        """The hook entry point can run independently of the project's config file."""
        with (mock.patch.object(cli.sys, "argv", ["agent-box", "notify", "agy"]),
              mock.patch.object(cli.sys, "stdin", io.StringIO(json.dumps(self.payload))),
              mock.patch("agent_box.project_config.load", side_effect=AssertionError("read project")),
              contextlib.redirect_stdout(io.StringIO()) as output):
            cli.main()
        self.assertEqual(output.getvalue(), "{}\n")

    def test_rendered_launch_without_complete_grant_cannot_use_host_file(self):
        """Omitted or partial grants leave both notification paths silent before any local reads."""
        snapshot = {"AGENT_BOX_RUNTIME_CONFIG": "/fixture/session/config.json"}
        route = fixture_route(container=True)
        partial = [{key: value} for key, value in route.items()]
        with mock.patch.object(notify, "_agy_reply") as reply:
            for grant in ({}, *partial, dict.fromkeys(notify.BOT_KEYS, "retired")):
                with (self.subTest(grant=grant),
                      mock.patch.dict(os.environ, snapshot | grant, clear=True)):
                    self.hook()
                    cli.notify_command(["agy", "--event", "blocked", "--kind", "auth"])
            reply.assert_not_called()
        self.read_credentials.assert_not_called()
        self.report.assert_not_called()
        self.send.assert_not_called()

    def test_rendered_launch_with_complete_grant_can_notify(self):
        """Both event types use the launch's socket without reading host configuration."""
        route = fixture_route(container=True)
        with (mock.patch.dict(os.environ, {"AGENT_BOX_RUNTIME_CONFIG": "/fixture/session/config.json", **route}),
              mock.patch.object(notify.notify_service, "submit") as submit):
            self.hook()
            cli.notify_command(["agy", "--event", "blocked", "--kind", "auth"])
        self.read_credentials.assert_not_called()
        self.assertEqual([(args[0], args[1], args[2]) for args, _ in submit.call_args_list],
                         [(route, "agy", "finished"), (route, "agy", "auth")])
        self.report.assert_not_called()
        self.send.assert_not_called()

    def test_independent_native_launch_can_use_host_file(self):
        """Native Antigravity can still use configured host notifications without a rendered session."""
        with mock.patch.dict(os.environ, {}, clear=True):
            self.hook()
            cli.notify_command(["agy", "--event", "blocked", "--kind", "auth"])
        self.assertEqual(self.read_credentials.call_count, 2)
        self.report.assert_called_once()
        self.send.assert_called_once()

    def test_error_uses_workspace_fallback_and_never_replays_prior_reply(self):
        """Errors take precedence over ongoing background work and a previously complete reply."""
        self.hook(cwd="", workspacePaths=["/other/error-project"], terminationReason="ERROR",
                  error="request failed", fullyIdle=False)
        self.report.assert_not_called()
        message = self.send.call_args.args[0]
        self.assertIn("error-project", message)
        self.assertIn("request failed", message)

    def test_later_turn_and_incomplete_records_do_not_replay_old_replies(self):
        """Only a confirmed final record from this turn can be shared with Telegram."""
        previous = self.transcript.read_text()
        for tail in (
            '{"type":"USER_INPUT","content":"new turn"}',
            '{"type":"USER_EXPLICIT","content":"new turn"}\n{"type":"PLANNER_RESPONSE","tool_calls":[{}]}',
            '{"type":"PLANNER_RESPONSE","content":""}',
            '{"type":"PLANNER_RESPONSE"',
        ):
            with self.subTest(tail=tail):
                self.transcript.write_text(f"{previous}\n{tail}\n")
                self.hook()
        self.transcript.write_text(previous)
        self.report.assert_not_called()
        self.assertEqual(self.send.call_count, 4)

    def test_canceled_stop_acknowledges_without_sending_any_notification(self):
        """Canceling a turn never sends a completion or replays its previous reply."""
        self.hook(terminationReason="USER_CANCELED")
        route = fixture_route()
        with (mock.patch.dict(os.environ, route, clear=True),
              mock.patch.object(notify.notify_service, "submit") as submit):
            self.hook(terminationReason="USER_CANCELED", fullyIdle=False)
        submit.assert_called_once_with(route, "agy", "stopped", "")
        self.report.assert_not_called()
        self.send.assert_not_called()

    def test_child_and_disabled_launches_acknowledge_without_notifying(self):
        """Subagents and explicitly silent sessions never notify Telegram."""
        self.hook(conversationId="child")
        with mock.patch.dict(os.environ, {
            "AGENT_BOX_RUNTIME_CONFIG": "/fixture/session/config.json", notify.NOTIFY_OFF_ENV: "1",
        }):
            self.hook()
            cli.notify_command(["agy", "--event", "blocked", "--kind", "auth"])
        self.report.assert_not_called()
        self.send.assert_not_called()

    def test_explicit_blocked_event_validates_kind_and_escapes_message(self):
        """Watcher alerts can be called directly without printing protocol JSON."""
        with contextlib.redirect_stdout(io.StringIO()) as output:
            cli.notify_command(["agy", "--event", "blocked", "--kind", "permission", "--message", "<approval>"])
        self.assertEqual(output.getvalue(), "")
        self.assertIn("Permission required", self.send.call_args.args[0])
        self.assertIn("&lt;approval&gt;", self.send.call_args.args[0])

    def test_status_frames_are_split_safe_and_debounced_until_unblocked(self):
        """Repeated redraws generate one alert per episode and preserve terminal output."""
        seen = []
        watcher = notify.AgyStatusWatcher(seen.append)
        incoming = bytearray()
        permission = OPEN + b"state=blocked:kind=permission\x1b\\"
        self.assertEqual(watcher.feed(b"prompt" + permission[:5], incoming), b"prompt")
        self.assertEqual(watcher.feed(permission[5:-1], incoming), b"")
        self.assertEqual(watcher.feed(permission[-1:], incoming), permission)
        watcher.feed(permission + OPEN + b"state=blocked:kind=auth\x07", incoming)
        working = OPEN + b"state=working\x07"
        question = OPEN + b"state=blocked:kind=question\x07"
        self.assertEqual(watcher.feed(OPEN + b"?\x07" + working + question, incoming), working + question)
        self.assertEqual(incoming, CAPABILITIES)
        self.assertEqual(seen, ["permission", "resumed", "question"])

    def test_child_status_cannot_notify_or_reset_root_debounce(self):
        """Direct and Herdr watchers ignore the same child frames for outbound notices."""
        for desktop in (False, True):
            with self.subTest(desktop=desktop):
                seen = []
                watcher = notify.AgyStatusWatcher(seen.append)
                receiver = Reports("agy", watcher=watcher) if desktop else watcher
                incoming = bytearray()
                frames = (
                    b"state=blocked:kind=question:id=root/child",
                    b"state=blocked:kind=permission",
                    b"state=clear:id=root/child",
                    b"state=blocked:kind=permission",
                    b"state=working",
                    b"state=blocked:kind=auth:id=root/child",
                    b"state=blocked:kind=question",
                )
                for body in frames:
                    receiver.feed(OPEN + body + b"\x07", incoming)
                self.assertEqual(seen, ["permission", "resumed", "question"])

    def test_launch_notification_grants_skip_management_and_respect_notify_off(self):
        """Only opted-in session invocations receive an intact pair."""
        config = Config()
        config.host.notifications.enabled = True
        config.host.notifications.telegram_token = "fixture"
        config.host.notifications.telegram_chat_id = "42"
        expected = ("fixture", "42")
        with mock.patch.object(runtime, "inside_box", return_value=False):
            credentials, proxy = runtime.session_notifications(config, "agy", [])
            self.assertEqual(credentials, expected)
            self.assertEqual(proxy, "")
            credentials, proxy = runtime.session_notifications(config, "agy", ["-p", "prompt"])
            self.assertEqual(credentials, expected)
            self.assertEqual(proxy, "")
            credentials, proxy = runtime.session_notifications(config, "agy", ["login"])
            self.assertIsNone(credentials)
            self.assertEqual(proxy, "")
            config._launch = {"notify": False}
            credentials, proxy = runtime.session_notifications(config, "agy", [], host_env={})
            self.assertIsNone(credentials)
            self.assertEqual(proxy, "")

    def test_sign_in_must_last_before_it_is_reported(self):
        """Antigravity reports a sign-in at every start, before it has read the saved account."""
        for state, expected in ((b"state=idle\x07", []), (b"", ["auth"])):
            with (self.subTest(state=state), mock.patch.object(notify, "emit") as emit,
                  mock.patch.object(notify, "AGY_AUTH_SETTLE", 0.1)):
                watcher = notify.AgyStatusWatcher(environment={})
                watcher.feed(OPEN + b"state=blocked:kind=auth\x07" + (OPEN + state if state else b""), bytearray())
                watcher.queue.put(None)
                watcher.worker.join(5)
                self.assertEqual([call.args[2] for call in emit.call_args_list], expected)


class AgyHostNotifyTests(IsolatedRuntimeTest):
    def setUp(self):
        super().setUp()
        root = Path(self._state_tmp.name)
        self.config = runtime.load_config.return_value
        self.config.host.notifications.enabled = True
        self.config.host.notifications.telegram_token = "fixture"
        self.config.host.notifications.telegram_chat_id = "42"
        self.config._agy_state_mounted = True
        self.grant = fixture_route(container=True)
        self.enterContext(mock.patch.dict(os.environ, {}, clear=True))
        self.enterContext(mock.patch.object(runtime, "resolved_workspace", return_value=Workspace(root, root)))
        self.enterContext(mock.patch("agent_box.project_config.load", return_value={}))
        self.enterContext(mock.patch.object(runtime.shutil, "which", side_effect=lambda name, **_: f"/fixture/{name}"))
        self.enterContext(mock.patch.object(runtime.host_k3s, "reserve", return_value=None))
        self.enterContext(mock.patch.object(runtime, "desktop_launch", return_value=None))
        for stream in (runtime.sys.stdin, runtime.sys.stdout):
            self.enterContext(mock.patch.object(stream, "isatty", return_value=True))
        self.call = self.enterContext(mock.patch.object(runtime.subprocess, "call", return_value=0))

    def launch(self, args=(), *, agent="agy", env=(), no_notify=False):
        options = LaunchOptions(tmux=False, env=list(env), overrides={"notify": False} if no_notify else {})
        self.assertEqual(runtime.host_main(agent, list(args), options), 0)
        return self.call.call_args.args[0], self.call.call_args.kwargs["env"]

    @contextlib.contextmanager
    def box_session(self, environment):
        with (mock.patch.dict(os.environ, environment, clear=True),
              mock.patch.object(runtime, "inside_box", return_value=True),
              mock.patch.object(runtime, "KEEPER_PATH", runtime.PACKAGE_ROOT / "keeper.sh"),
              mock.patch.object(runtime.agy, "check_image"),
              mock.patch.object(runtime.agy, "state_mounted", return_value=True)):
            yield

    def test_nested_host_reuses_admitted_route_for_interactive_and_batch_sessions(self):
        """The observer uses a route that can deliver notices without targeting the parent pane."""
        observer = [*runtime.helper(False), "_session", "agy", "--notify-only"]
        _, parent = self.launch()
        self.assertEqual({key: parent[key] for key in fixture_route()}, fixture_route())
        overrides = [(key, "replacement") for key in (*notify.BOT_KEYS, *self.grant)]
        nested = fixture_route(container=True, inherited=True)
        with self.box_session(parent | self.grant):
            for args, prefix in (([], observer), (["-p", "prompt"], [])):
                with self.subTest(args=args):
                    command, child = self.launch(args, env=overrides)
                    self.assertEqual(command, [*prefix, runtime.agy.BINARY, *args])
                    self.assertEqual({key: child.get(key) for key in nested}, nested)
                    self.assertTrue(set(notify.BOT_KEYS).isdisjoint(child))

            for agent, args in (("agy", ["login"]), ("codex", ["--version"])):
                with self.subTest(agent=agent, args=args):
                    command, child = self.launch(args, agent=agent, env=overrides)
                    expected = runtime.agy.BINARY if agent == "agy" else f"/fixture/{agent}"
                    self.assertEqual(command, [expected, *args])
                    self.assertTrue(self.grant.keys().isdisjoint(child))

    def test_nested_host_tmux_keeps_the_parent_delivery_lifetime(self):
        """An inner tmux pane carries the inherited route without a registration of its own."""
        _, parent = self.launch()
        with (self.box_session(parent | self.grant),
              mock.patch.object(runtime, "host_tmux_launch", return_value=0) as tmux):
            self.assertEqual(runtime.host_main("agy", [], LaunchOptions(tmux=True)), 0)
        tmux.assert_called_once()
        env = tmux.call_args.args[3]
        nested = fixture_route(container=True, inherited=True)
        self.assertEqual({key: env.get(key) for key in nested}, nested)
        self.assertIsNone(tmux.call_args.kwargs["notification_credentials"])

    def test_nested_host_cannot_reconstruct_a_missing_or_suppressed_grant(self):
        """Launch overrides cannot enable Telegram or replace a missing part of its grant."""
        _, parent = self.launch()
        token, chat = self.grant
        off = notify.NOTIFY_OFF_ENV
        snapshot = {"AGENT_BOX_RUNTIME_CONFIG": parent["AGENT_BOX_RUNTIME_CONFIG"]}
        for inherited, overrides, no_notify in (
            ({token: self.grant[token]}, [(chat, "replacement")], False),
            ({f"{runtime.ENV_PREFIX}{token}": "replacement"}, [(chat, "replacement")], False),
            (self.grant | {off: "1"}, [], False),
            (self.grant, [(off, "1")], False),
            (self.grant, [], True),
        ):
            with (self.subTest(inherited=inherited, overrides=overrides, no_notify=no_notify),
                  self.box_session(snapshot | inherited)):
                command, child = self.launch(env=overrides, no_notify=no_notify)
                self.assertEqual(command, [runtime.agy.BINARY])
                self.assertTrue(self.grant.keys().isdisjoint(child))

        _, silent_parent = self.launch(no_notify=True)
        with self.box_session(silent_parent | self.grant):
            command, child = self.launch(env=[(off, "")])
            self.assertEqual(command, [runtime.agy.BINARY])
            self.assertEqual(child[off], "1")
            self.assertTrue(self.grant.keys().isdisjoint(child))
