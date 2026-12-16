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
from agent_box.herdr_pane import CAPABILITIES, OPEN


class AgyNotifyTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(mock.patch.dict(os.environ, {
            notify.NOTIFY_TOKEN_ENV: "fixture", notify.NOTIFY_CHAT_ID_ENV: "42",
        }, clear=True))
        self.transcript = root / "transcript.jsonl"
        self.transcript.write_text('\n'.join(map(json.dumps, (
            {"type": "USER_INPUT", "content": "Next request"},
            {"type": "PLANNER_RESPONSE", "content": "tool call details", "tool_calls": [{"name": "git"}]},
            {"type": "PLANNER_RESPONSE", "content": "The final response."},
        ))))
        self.payload = {"hookEventName": "Stop", "conversationId": "root", "rootConversationId": "root",
                        "cwd": "/home/fixture/project", "transcriptPath": str(self.transcript),
                        "terminationReason": "NO_TOOL_CALL"}
        self.send = self.enterContext(mock.patch.object(notify, "telegram_send"))
        self.report = self.enterContext(mock.patch.object(notify, "telegram_send_rich_report"))

    def hook(self, **overrides):
        with contextlib.redirect_stdout(io.StringIO()) as output:
            notify.notify_agy(json.dumps({**self.payload, **overrides}))
        self.assertEqual(output.getvalue(), "{}\n")

    def test_hook_uses_final_planner_response_for_root_turn(self):
        """The final response can be included, while tool call arguments stay private."""
        self.hook()
        self.report.assert_called_once_with("Antigravity", "project", "Turn finished", "The final response.")
        self.send.assert_not_called()

    def test_stop_acknowledges_even_in_a_project_with_broken_configuration(self):
        """The hook entry point can run independently of the project's config file."""
        with (mock.patch.object(cli.sys, "argv", ["agent-box", "notify", "agy"]),
              mock.patch.object(cli.sys, "stdin", io.StringIO(json.dumps(self.payload))),
              mock.patch("agent_box.project_config.load", side_effect=AssertionError("read project")),
              contextlib.redirect_stdout(io.StringIO()) as output):
            cli.main()
        self.assertEqual(output.getvalue(), "{}\n")

    def test_error_uses_workspace_fallback_and_never_replays_prior_reply(self):
        """Errors take precedence over text from a previously complete turn."""
        self.hook(cwd="", workspacePaths=["/other/error-project"], terminationReason="ERROR", error="request failed")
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
        self.report.assert_not_called()
        self.send.assert_not_called()

    def test_child_and_disabled_launches_acknowledge_without_notifying(self):
        """Subagents and explicitly silent sessions never notify Telegram."""
        self.hook(conversationId="child")
        with mock.patch.dict(os.environ, {notify.NOTIFY_OFF_ENV: "1"}):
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
        self.assertEqual(seen, ["permission", "question"])

    def test_launch_notification_grants_skip_management_and_respect_notify_off(self):
        """Only opted-in session invocations receive an intact pair."""
        config = Config()
        config.host.notifications.enabled = True
        config.host.notifications.telegram_token = "fixture"
        config.host.notifications.telegram_chat_id = "42"
        expected = {notify.NOTIFY_TOKEN_ENV: "fixture", notify.NOTIFY_CHAT_ID_ENV: "42"}
        with mock.patch.object(runtime, "inside_box", return_value=False):
            self.assertEqual(runtime.session_notifications(config, "agy", []), expected)
            self.assertEqual(runtime.session_notifications(config, "agy", ["-p", "prompt"]), expected)
            self.assertEqual(runtime.session_notifications(config, "agy", ["login"]), {})
            config._launch = {"notify": False}
            self.assertEqual(runtime.session_notifications(config, "agy", [], host_env=expected), {})
