"""Exercise Telegram control without live credentials, network or user tmux."""
from contextlib import ExitStack
from dataclasses import asdict, replace
import html
import io
import json
import os
from pathlib import Path
import shutil
import socket
import subprocess
import sys
from tempfile import TemporaryDirectory
from threading import Thread
import time
import unittest
from unittest import mock

from agent_box import notify, notify_service, paths, runtime, screen_image, sessions, telegram_control as control
from agent_box.config import Config
from agent_box.herdr_pane import OPEN


CLAUDE_EDITOR = "────\n❯ \n────".encode()
AGY_BUSY = ("● Upgrade the settings form\n○ Validate, review and land\n"
            "────────────────────\n> \n───────── ctx 89% ──\n"
            "esc to cancel                    auto · Gemini Neon · high · 68%(2h)").encode()
QUESTION = {"question": "Which colour?", "multiSelect": False,
            "options": [{"label": "Red"}, {"label": "Blue"}]}
QUESTION_MENU = "Which colour?\n❯ 1. Red\n  2. Blue\nEnter to select".encode()
BASH_REQUEST = '"Bash"\n{"command": "make check", "description": "Run tests"}'
PERMISSION_MENU = ("Bash command\n  make check\n  Run tests\nDo you want to proceed?\n"
                   "❯ 1. Yes\n  2. Yes, and don't ask again\n  3. No").encode()


class TelegramControlTests(unittest.TestCase):
    def setUp(self):
        self.service = notify_service.Service()
        self.api = mock.Mock(return_value={"ok": True, "result": {"message_id": 71}})
        self.bot = control.Bot(self.service, "fake", -101, 202, "", request=self.api)
        self.service.bots["fake"] = self.bot
        self.message_id = 100
        self.one = self.registration("one")
        self.two = self.registration("two")

    def registration(self, name):
        entry = notify_service.Registration(
            notify_service.Origin("claude", name, name, target="claude-" + name),
            ("fake", "-101"), None, control_user=202,
            control_marker=notify_service.pane_marker(name),
        )
        self.service.registrations[name] = entry
        return entry

    def update(self, text, *, user=202, chat=-101, reply=None, date=None):
        self.message_id += 1
        message = {
            "message_id": self.message_id, "date": int(time.time()) if date is None else date,
            "from": {"id": user, "is_bot": False}, "chat": {"id": chat}, "text": text,
        }
        if reply is not None:
            message["reply_to_message"] = {"chat": {"id": chat}, "message_id": reply}
        return {"message": message, "update_id": self.message_id}

    def callback(self, data, message_id, *, user=202, chat=-101, date=1):
        self.message_id += 1
        return {
            "update_id": self.message_id,
            "callback_query": {
                "id": str(self.message_id), "from": {"id": user, "is_bot": False}, "data": data,
                "message": {"message_id": message_id, "chat": {"id": chat}, "date": date,
                            "from": {"id": 901, "is_bot": True}},
            },
        }

    def queued_updates(self, pending, body):
        """Reading a page leaves it queued until Telegram sees a higher offset."""
        self.assertEqual(body["allowed_updates"], ["message", "callback_query"])
        self.assertTrue(1 <= body["limit"] <= 100)
        offset = body["offset"]
        if offset < 0:
            del pending[:offset]
        else:
            pending[:] = [item for item in pending if item["update_id"] >= offset]
        return {"result": pending[:body["limit"]]}

    def press(self, data, message_id, **kwargs):
        self.bot.handle(self.callback(data, message_id, **kwargs), started=0)

    def handle(self, value, **kwargs):
        self.bot.handle(self.update(value, **kwargs), started=0)

    def receipt(self, entry, message_id, *, prompt=None):
        self.bot.remember(message_id, control.Receipt(entry, entry.generation, prompt=prompt))

    def screen(self, **overrides):
        fields = dict.fromkeys(control._FORMATS, "0")
        fields.update(session_activity="10", bracket_paste_flag="1", pane_width="24", pane_height="3")
        return control.Screen(fields | overrides, b"editor")

    def assert_photo(self, raw, screen=None):
        _, method, body = self.api.call_args.args
        self.assertEqual(method, "sendPhoto")
        self.assertEqual(body["chat_id"], -101)
        self.assertEqual(body["parse_mode"], "HTML")
        fields = (screen or self.screen()).fields
        expected = screen_image.render(raw, int(fields["pane_width"]), int(fields["pane_height"]))
        self.assertEqual(body["photo"], expected)
        return body["caption"]

    def event_route(self):
        token = "a" * 64
        self.service.registrations[token] = self.service.registrations.pop("one")
        root = Path(self.enterContext(TemporaryDirectory()))
        listener = self.enterContext(notify_service._listener(root / "events", socket.SOCK_STREAM))
        receiver = Thread(target=self.service.receive_events, args=(listener,), daemon=True)
        receiver.start()
        self.addCleanup(receiver.join, 2)
        self.addCleanup(self.service.stopped.set)
        return {notify_service.ROUTE_ENV: token, notify_service.SOCKET_ENV: listener.getsockname()}

    def advance(self, kind):
        with self.service.lock:
            self.service.advance_locked(self.one, kind)

    def completion(self):
        self.advance("finished")
        remember = self.service.notice_receipt(self.one, "finished", self.one.generation, None)
        for message_id in (11, 12):
            remember(message_id)

    def drain(self):
        # Run scheduled work deterministically, including any resulting outcome edits.
        with mock.patch.object(self.service.stopped, "wait", return_value=False):
            while not self.service.text_jobs.empty():
                self.service.text_jobs.put(None)
                self.service.send_texts()

    def requests(self, method):
        return [call.args[2] for call in self.api.call_args_list if call.args[1] == method]

    def reactions(self):
        return [(body["message_id"], body["reaction"][0]["emoji"]) for body in self.requests("setMessageReaction")]

    def test_opt_in_and_identity(self):
        """Both IDs are required, and an unauthorized update cannot even probe the selected pane."""
        settings = Config().host.notifications
        settings.enabled = True
        settings.telegram_token = "fake"
        settings.telegram_chat_id = "-101"
        settings.telegram_user_id = "202"
        self.assertTrue(settings.usable)
        self.assertIsNone(settings.control_user)
        settings.telegram_control = True
        self.assertEqual(settings.control_user, 202)
        self.assertEqual(type(settings).from_dict(settings.to_dict()), settings)
        settings.telegram_chat_id = "@channel"
        self.assertTrue(settings.usable)
        self.assertIsNone(settings.control_user)
        settings.telegram_chat_id = "-101"
        settings.telegram_user_id = "-202"
        self.assertIsNone(settings.control_user)
        self.bot.selected = self.one
        with mock.patch.object(control, "capture") as capture:
            self.handle("/screen", user=203)
            self.handle("/screen", chat=-102)
            self.handle("/screen", date=int(time.time()) - 100)
            capture.assert_not_called()
            self.api.assert_not_called()
        direct = self.registration("direct")
        direct.control_marker = ""
        self.assertEqual(self.bot.entries(), [self.one, self.two])

    def test_outbound_and_direct_registration_do_not_start_poller(self):
        """A shared daemon only starts a bot from a valid pane registration."""
        with mock.patch.object(self.service, "start_bot") as start:
            for index, target, credentials in [(1, "pane", ["fake", "-101"]),
                                                (2, "", ["fake", "-101", 202]),
                                                (3, "pane", ["fake", "@name", 202]),
                                                (4, "pane", ["fake", "-101", 202])]:
                origin = notify_service.Origin("claude", "test", "test", target)
                request = ["register", str(index) * 64, asdict(origin), credentials, None, "", ""]
                peer = mock.Mock()
                peer.recv.return_value = json.dumps(request).encode()
                self.service.handle_control(peer, None)
                peer.sendall.assert_called_once_with(b"1")
            start.assert_called_once_with(self.service.registrations["4" * 64])

    def test_one_poller_keeps_its_proxy_across_launches(self):
        """Different outbound proxies still allow one bot to list both sessions."""
        self.service.bots.clear()
        self.one.proxy = "http://first"
        self.two.proxy = "http://second"
        with mock.patch.object(control.Bot, "start") as start, self.service.lock:
            self.service.start_bot(self.one)
            self.service.start_bot(self.two)
        start.assert_called_once()
        bot = self.service.bots["fake"]
        polls = 0

        def request(_token, method, body, *, proxy, timeout):
            nonlocal polls
            self.assertEqual(proxy, self.one.proxy)
            if method == "getUpdates":
                polls += 1
                self.assertLessEqual(polls, 3)
                if not body["timeout"]:
                    return {"result": []}
                self.assertEqual(bot.entries(), [self.one, self.two])
                return {"result": [self.update("/sessions", date=int(time.time()) + 2)]}
            self.assertEqual(method, "sendMessage")
            for entry in (self.one, self.two):
                self.assertIn(entry.control_marker[:12], body["text"])
            self.service.stopped.set()
            return {"result": {"message_id": 71}}

        bot.request = request
        bot.poll()

    def test_conflicting_identity_suspends_polling_until_one_identity_remains(self):
        """An in-flight update cannot act during a conflict, and the new identity discards backlog."""
        queued = self.update("/help", date=int(time.time()) + 2)
        conflict = replace(self.two, credentials=("fake", "-102"), control_user=203)
        offsets = []

        def request(_token, method, body, **_kwargs):
            self.assertEqual(method, "getUpdates")
            offsets.append((body["offset"], body["timeout"]))
            if len(offsets) == 1:
                return {"result": []}
            if len(offsets) == 2:
                with self.service.lock:
                    self.service.registrations["conflict"] = conflict
                    self.service.start_bot(conflict)
                self.assertEqual(self.bot.entries(), [])
                return {"result": [queued]}
            self.assertEqual((self.bot.chat, self.bot.user), (-102, 203))
            self.service.stopped.set()
            return {"result": []}

        def wait(_seconds):
            with self.service.lock:
                self.service._drop_registration("one")
                self.service._drop_registration("two")

        self.bot.request = request
        with (mock.patch.object(self.service.stopped, "wait", side_effect=wait),
              mock.patch.object(self.bot, "handle") as handle):
            self.bot.poll()
        self.assertEqual(offsets, [(0, 0), (0, 4), (0, 0)])
        handle.assert_not_called()

    def test_commands_explain_the_missing_step_without_injecting_text(self):
        """Reserved commands must never be sent to the selected pane."""
        with mock.patch.object(control, "capture") as capture, mock.patch.object(control, "send_text") as send:
            for selected in (None, self.one):
                self.bot.selected = selected
                for value, hint in (
                    ("/send", "reserved"),
                    ("/allow", "reply to the permission notice"),
                    ("/deny", "reply to the permission notice"),
                    ("/select", "/select ID"), ("/select bad", "unavailable"),
                    ("/status extra", "without arguments"), ("/screen extra", "without arguments"),
                    ("/help extra", "without arguments"), ("/usage extra", "without arguments"),
                    ("/unknown", "Unknown command"),
                    ("/start", "/sessions"),
                ):
                    with self.subTest(selected=bool(selected), value=value):
                        self.api.reset_mock()
                        self.handle(value)
                        self.assertEqual(len(self.requests("sendMessage")), 1)
                        text = self.api.call_args.args[2]["text"]
                        self.assertIn(hint, text)
                        self.assertLess(len(text), 120)
            self.bot.selected = None
            self.handle("plain text")
            self.assertIn("No session selected", self.api.call_args.args[2]["text"])
            self.handle("/help")
            self.assertEqual(self.api.call_args.args[2]["text"], control.HELP)
            capture.assert_not_called()
            send.assert_not_called()

    def usage_threads(self):
        """Hold the usage thread so a test can act while providers are still answering."""
        thread = mock.patch.object(control, "Thread").start()
        self.addCleanup(mock.patch.stopall)
        return thread

    def test_usage_answers_without_a_selection_and_once_while_running(self):
        """Limits belong to the account, and a repeated command must not start more provider requests."""
        thread = self.usage_threads()
        with mock.patch.object(control.usage_message, "messages", return_value=["<b>Claude</b>"]) as messages:
            self.handle("/usage")
            self.handle("/usage", reply=11)
            messages.assert_not_called()
            thread.assert_called_once()
            thread.call_args.kwargs["target"]()
            sent, = self.requests("sendMessage")
            self.assertEqual((sent["text"], sent["parse_mode"], sent["chat_id"]), ("<b>Claude</b>", "HTML", -101))
            self.handle("/usage")
            self.assertEqual(thread.call_count, 2)

    def test_usage_that_cannot_start_leaves_the_bot_polling(self):
        """A failed thread start would otherwise end polling and block every later /usage."""
        thread = self.usage_threads()
        thread.return_value.start.side_effect = RuntimeError("can't start new thread")
        for _ in range(2):
            self.handle("/usage")
        self.assertEqual([sent["text"] for sent in self.requests("sendMessage")], [control.USAGE_FAILED] * 2)

    def test_usage_is_sent_only_to_the_identity_that_asked(self):
        """Account limits must not reach strangers or a chat configured while providers were answering."""
        thread = self.usage_threads()
        with mock.patch.object(control.usage_message, "messages", return_value=["limits"]):
            self.handle("/usage", user=999)
            thread.assert_not_called()
            self.handle("/usage")
            self.one.control_user = 303
            thread.call_args.kwargs["target"]()
        self.api.assert_not_called()

    def test_usage_stops_when_the_last_grant_expires_during_lookup(self):
        """A matching chat alone cannot authorize account data once every control session has closed."""
        thread = self.usage_threads()

        def lookup():
            self.service.registrations.clear()
            return ["limits"]

        with mock.patch.object(control.usage_message, "messages", side_effect=lookup):
            self.handle("/usage")
            thread.call_args.kwargs["target"]()
            self.handle("/usage")
        thread.assert_called_once()
        self.assertEqual(self.requests("sendMessage"), [])

    def test_usage_rechecks_access_between_parts(self):
        """A slow upload can outlive the last control grant, so later parts must stop."""
        thread = self.usage_threads()

        def revoke(_token, method, body, **_kwargs):
            if method == "sendMessage" and body["text"] == "second":
                self.service.registrations.clear()
            return mock.DEFAULT

        self.api.side_effect = revoke
        with mock.patch.object(control.usage_message, "messages", return_value=["first", "second", "third"]):
            self.handle("/usage")
            thread.call_args.kwargs["target"]()
        self.assertEqual([body["text"] for body in self.requests("sendMessage")], ["first", "second"])

    def test_usage_cannot_follow_a_chat_change_after_the_grant_check(self):
        """The poller can switch chats as soon as the worker releases the registration lock."""
        thread = self.usage_threads()
        say = self.bot.say

        def switch_chat(*args, **kwargs):
            self.bot.chat = -102
            return say(*args, **kwargs)

        with (mock.patch.object(control.usage_message, "messages", return_value=["limits"]),
              mock.patch.object(self.bot, "say", side_effect=switch_chat)):
            self.handle("/usage")
            thread.call_args.kwargs["target"]()
        sent, = self.requests("sendMessage")
        self.assertEqual(sent["chat_id"], -101)

    def test_failed_usage_reports_once_and_allows_a_retry(self):
        """An unexpected failure must neither stay silent nor block the command until a restart."""
        thread = self.usage_threads()
        with mock.patch.object(control.usage_message, "messages", side_effect=RuntimeError("private detail")):
            self.handle("/usage")
            thread.call_args.kwargs["target"]()
        self.assertEqual([body["text"] for body in self.requests("sendMessage")], [control.USAGE_FAILED])
        self.handle("/usage")
        self.assertEqual(thread.call_count, 2)

    def test_selection_and_live_session_errors_do_not_silently_retarget(self):
        """A stale selection differs from a missing one, even during the last poll."""
        with mock.patch.object(control, "capture") as capture, mock.patch.object(control, "pane_fields") as probe:
            for command in ("/status", "/screen"):
                self.handle(command)
                self.assertIn("No session selected", self.api.call_args.args[2]["text"])
            self.bot.selected = self.one
            self.receipt(self.one, 40)
            self.service._drop_registration("one")
            for command in ("/status", "/screen"):
                self.handle(command)
                self.assertIn("unavailable", self.api.call_args.args[2]["text"])
            for data in ("screen", "allow", "deny", "choice:0"):
                self.press(data, 40)
                self.assertIn("expired", self.api.call_args.args[2]["text"])
            self.press("obsolete", 40)
            self.assertIn("Unknown button", self.api.call_args.args[2]["text"])
            self.press("screen", 40, date=0)
            self.assertIn("unavailable", self.api.call_args.args[2]["text"])

            self.service._drop_registration("two")
            for command in ("/sessions", "/select abc", "/status", "/screen", "some text"):
                self.api.reset_mock()
                self.handle(command)
                self.assertEqual(len(self.requests("sendMessage")), 1)
                self.assertIn("No live sessions", self.api.call_args.args[2]["text"])
            for data in ("select:abc", "screen", "send", "allow", "deny", "choice:0"):
                self.api.reset_mock()
                self.press(data, 40)
                self.assertEqual([call.args[1] for call in self.api.call_args_list],
                                 ["answerCallbackQuery", "sendMessage"])
                self.assertIn("No live sessions", self.api.call_args.args[2]["text"])
            capture.assert_not_called()
            probe.assert_not_called()

    def test_sessions_pages_are_bounded_and_list_targets_that_can_be_selected(self):
        """Paging exposes sessions beyond the first twenty without probing every pane."""
        entries = [self.one, self.two, *(self.registration(str(i)) for i in range(3, 22))]
        with mock.patch.object(control, "pane_fields", return_value=self.screen().fields) as fields:
            self.handle("/sessions")
            self.assertEqual(fields.call_count, 20)
            page = self.api.call_args.args[2]["text"]
            self.assertIn("Page 1 of 2 · /sessions 2", page)
            self.assertNotIn(entries[-1].control_marker[:12], page)
            fields.reset_mock()

            self.handle("/sessions 2")
            fields.assert_called_once_with(entries[-1])
            page = self.api.call_args.args[2]["text"]
            self.assertIn("Page 2 of 2 · /sessions 1", page)
            self.assertIn(entries[-1].control_marker[:12], page)
            self.assertNotIn(self.one.control_marker[:12], page)
            fields.reset_mock()

            for number in ("0", "3", "-1", "9" * 5000):
                self.handle("/sessions " + number)
                self.assertIn("Choose a page", self.api.call_args.args[2]["text"])
            fields.assert_not_called()
            self.handle("/select " + entries[-1].control_marker[:12])
            self.assertIs(self.bot.selected, entries[-1])

    def test_session_page_buttons_and_selected_screen_follow_the_bot_message(self):
        """A button can select only a live session offered by its page."""
        self.two.origin = replace(self.two.origin, agent="codex")
        fields = self.screen().fields
        with mock.patch.object(control, "pane_fields", return_value=fields) as probe:
            self.handle("/sessions")
            first, second = self.api.call_args.args[2]["reply_markup"]["inline_keyboard"]
            self.assertIn("one · Claude", first[0]["text"])
            self.assertIn("two · Codex", second[0]["text"])
            select = second[0]["callback_data"]
            probe.reset_mock()
            self.api.reset_mock()
            self.press(select, 71, user=203)
            self.press(select, 71, chat=-102)
            self.api.assert_not_called()
            self.press(select, 70)
            self.press(select, 71, date=0)
            self.assertIsNone(self.bot.selected)
            probe.assert_not_called()

            self.api.return_value = {"result": {"message_id": 72}}
            update = self.callback(select, 71)
            self.bot.handle(update, started=0)
            self.assertIs(self.bot.selected, self.two)
            self.assertIn(mock.call("fake", "answerCallbackQuery", {
                "callback_query_id": update["callback_query"]["id"],
            }, proxy="", timeout=5), self.api.call_args_list)
            screen = self.api.call_args.args[2]["reply_markup"]["inline_keyboard"][0][0]
            self.assertEqual(screen["text"], "Screen")

            self.api.return_value = {"result": {"message_id": 73}}
            self.handle("/select " + self.one.control_marker[:12])
            with mock.patch.object(control, "capture", return_value=(self.screen(), b"Codex pane")) as capture:
                self.press(screen["callback_data"], 72)
                capture.assert_called_once_with(self.two)
                self.assert_photo(b"Codex pane")
                self.assertIs(self.bot.selected, self.one)

            self.registration("two")
            probe.reset_mock()
            self.press(select, 71)
            probe.assert_not_called()
            self.assertIs(self.bot.selected, self.one)
            self.assertIn("unavailable", self.api.call_args.args[2]["text"])

    def test_last_in_flight_command_is_answered_and_confirmed_before_restart(self):
        """The next poller must not ask the user to resend a command already answered."""
        pending = []

        def request(token, method, body, **kwargs):
            if method != "getUpdates":
                return self.api(token, method, body, **kwargs)
            if body["timeout"]:
                self.service.registrations.clear()
                if self.service.bots[token] is self.bot:
                    pending.append(self.update("/status", date=int(time.time()) + 1))
            return self.queued_updates(pending, body)

        self.bot.request = request
        self.bot.poll()
        self.assertNotIn("fake", self.service.bots)
        with mock.patch.object(control.Bot, "start"):
            self.service.start_bot(self.registration("next"))
        second = self.service.bots["fake"]
        second.request = request
        second.poll()
        self.api.assert_called_once()
        self.assertIn("No live sessions", self.api.call_args.args[2]["text"])
        self.assertEqual(pending, [])
        self.assertNotIn("fake", self.service.bots)

    def test_shutdown_confirms_only_the_backlog_already_read(self):
        """A final confirmation must warn about discarded work and leave later commands queued."""
        pending = [self.update("/status")]
        later = self.update("/sessions")

        def request(_token, method, body, **_kwargs):
            self.assertEqual(method, "getUpdates")
            self.assertEqual(body["timeout"], 0)
            if self.service.registrations:
                self.service.registrations.clear()
            else:
                self.assertNotIn(later, pending)
                pending.append(later)
            return self.queued_updates(pending, body)

        self.bot.request = request
        with mock.patch.object(self.bot, "say") as say:
            self.bot.poll()
        say.assert_called_once_with(control.OFFLINE)
        self.assertEqual(pending, [later])

    def test_service_waits_for_the_last_poller_before_idle_shutdown(self):
        """An idle timeout must not kill the daemon thread confirming the last answers."""
        self.service.registrations.clear()
        listener = mock.Mock()
        events = mock.Mock()
        events.getsockname.return_value = "/fixture/events"

        def accept():
            if listener.accept.call_count == 2:
                self.bot.poll()
            raise TimeoutError

        listener.accept.side_effect = accept
        with mock.patch.object(notify_service, "Thread"), mock.patch.object(notify_service, "time") as clock:
            clock.monotonic.side_effect = [0, 2, 4]
            self.service.serve(listener, events)
        self.assertNotIn("fake", self.service.bots)

    def test_failed_final_confirmation_releases_the_poller(self):
        """An unreachable bot must not prevent the next launch from starting its poller."""
        command = self.update("/status", date=int(time.time()) + 1)
        confirmations = []

        def request(token, method, body, **kwargs):
            if method != "getUpdates":
                return self.api(token, method, body, **kwargs)
            if not self.service.registrations:
                self.assertFalse(confirmations)
                confirmations.append((body["offset"], body["timeout"]))
                return None
            if body["timeout"]:
                self.service.registrations.clear()
                return {"result": [command]}
            return {"result": []}

        self.bot.request = request
        self.bot.poll()
        self.assertEqual(confirmations, [(command["update_id"] + 1, 0)])
        self.assertNotIn("fake", self.service.bots)

    def test_poll_discards_backlog_and_duplicate_updates(self):
        """Only fresh messages and button presses may act, including after a lost connection."""
        with mock.patch.object(control.time, "time", return_value=1000):
            self.receipt(self.one, 71)
            old_command = self.update("/sessions", date=1000)
            old_callback = self.callback("screen", 71)
            fresh_message = self.update("/help", date=1000)
            offline_callback = self.callback("screen", 71)
            deleted_command = self.update("/status", date=1000)
            fresh_callback = self.callback("screen", 71)
            handled = []
            live = iter(([fresh_message, fresh_message], None, [fresh_callback], []))
            pending = [old_command, old_callback]

            def request(_token, method, body, **_kwargs):
                if method == "sendPhoto":
                    return self.api(_token, method, body, **_kwargs)
                if method == "answerCallbackQuery":
                    self.assertEqual(body["callback_query_id"], fresh_callback["callback_query"]["id"])
                    return {"result": True}
                self.assertEqual(method, "getUpdates")
                if body["timeout"]:
                    batch = next(live)
                    if batch is None:
                        # Deleting a message does not undo its already queued update.
                        pending.extend([offline_callback, deleted_command])
                        return None
                    if not batch:
                        self.service.stopped.set()
                    pending.extend(batch)
                return self.queued_updates(pending, body)

            self.bot.request = request
            handle = self.bot.handle

            def record(update, **kwargs):
                handled.append(update)
                handle(update, **kwargs)

            with (mock.patch.object(self.bot, "handle", side_effect=record),
                  mock.patch.object(self.bot, "say") as say,
                  mock.patch.object(control, "capture", return_value=(self.screen(), b"fresh pane")) as capture,
                  mock.patch.object(self.service.stopped, "wait", return_value=False)):
                self.bot.poll()
        self.assertEqual(pending, [])
        self.assertEqual(handled, [fresh_message, fresh_callback])
        self.assertEqual(say.call_args_list, [mock.call(control.OFFLINE), mock.call(control.HELP),
                                              mock.call(control.OFFLINE)])
        self.assertIn("offline", control.OFFLINE)
        self.assertIn("resend", control.OFFLINE)
        self.assert_photo(b"fresh pane")
        capture.assert_called_once_with(self.one)

    def test_mixed_backlog_warns_once_even_when_the_latest_update_is_foreign(self):
        """An unrelated chat cannot hide an earlier command, even across queue pages."""
        pending = [self.update("/status")]
        pending.extend(self.update("/help", chat=-102) for _ in range(100))

        def request(_token, method, body, **_kwargs):
            self.assertEqual(method, "getUpdates")
            if body["timeout"]:
                self.assertFalse(pending)
                self.service.stopped.set()
            return self.queued_updates(pending, body)

        self.bot.request = request
        with (mock.patch.object(self.bot, "say") as say,
              mock.patch.object(self.bot, "handle") as handle):
            self.bot.poll()
        handle.assert_not_called()
        say.assert_called_once_with(control.OFFLINE)

    def test_poll_announces_only_new_discards_for_the_authorized_chat(self):
        """A failed confirmation cannot turn a handled command or foreign update into a warning."""
        pending = [self.update("/help", chat=-102), self.callback("screen", 71, user=203)]
        command = self.update("/help", date=int(time.time()) + 1)
        other_user = self.update("/status", user=203)
        button = self.callback("screen", 71, date=0)
        other_chat = self.update("/help", chat=-102)
        live = iter(([command], [other_user], [button, other_chat], []))
        failed_confirmation = False

        def request(_token, method, body, **_kwargs):
            nonlocal failed_confirmation
            self.assertEqual(method, "getUpdates")
            if body["timeout"]:
                batch = next(live)
                pending.extend(batch)
                if not batch:
                    self.service.stopped.set()
                elif batch != [command]:
                    return None
            elif body["offset"] == other_chat["update_id"] + 1 and not failed_confirmation:
                failed_confirmation = True
                return None
            return self.queued_updates(pending, body)

        self.bot.request = request
        with (mock.patch.object(self.bot, "say") as say,
              mock.patch.object(self.service.stopped, "wait", return_value=False)):
            self.bot.poll()
        self.assertTrue(failed_confirmation)
        self.assertEqual(say.call_args_list, [mock.call(control.HELP), mock.call(control.OFFLINE)])

    def test_retired_and_unknown_notice_cannot_select_a_different_pane(self):
        """Missing and retired receipts cannot fall through to the selected or replacement pane."""
        self.bot.selected = self.two
        self.receipt(self.one, 13)
        self.one.generation += 1
        with mock.patch.object(control, "capture") as capture:
            self.handle("/screen", reply=12)
            self.assertIn("reply target expired", self.api.call_args.args[2]["text"])
            self.handle("expired", reply=12)
            with self.service.lock:
                self.service._drop_registration("one")
            self.handle("/screen", reply=13)
            self.assertIn("reply target expired", self.api.call_args.args[2]["text"])
            self.registration("one")
            self.handle("/screen", reply=13)
            self.assertIn("reply target expired", self.api.call_args.args[2]["text"])
            self.handle("replaced", reply=13)
            capture.assert_not_called()
        self.assertIs(self.bot.selected, self.two)

    def test_freehand_screens_and_text_need_a_live_idle_frame_even_after_completion(self):
        """No start event can mark a turn busy, so a draft or a working pane must never queue text."""
        self.one.origin = replace(self.one.origin, agent="freehand", target="freehand-one")
        self.bot.selected = self.one
        screen = self.screen(cursor_y="2", cursor_x="2", pane_width="80", pane_height="5")
        raw = ("╰─ ✓ Worked for 1s\n" + "─" * 76 + "\n› Ask anything · / commands · @ files\n"
               + "─" * 76 + "\n  deepseek-chat · high   ? for shortcuts   context ━━━ 1%").encode()
        # A new session has no context meter in its footer yet.
        initial = raw.replace("╰─ ✓ Worked for 1s".encode(), b"").replace("   context ━━━ 1%".encode(), b"")
        self.assertNotIn(b"context", initial)
        with mock.patch.object(control, "capture", return_value=(screen, initial)) as capture:
            self.handle("/screen")
            self.assertIn("Reply with text", self.assert_photo(initial, screen))
            for turn in ("fresh", "finished", "failed"):
                if turn != "fresh":
                    self.advance(turn)
                    capture.return_value = (screen, raw)
                with (self.subTest(turn=turn),
                      mock.patch.object(control, "_tmux", side_effect=[b"", b"sent\n", b""]) as tmux):
                    self.handle("try again")
                    self.assertEqual(tmux.call_args_list[0].kwargs["data"], b"try again")
                    self.assertEqual(self.reactions()[-1], (self.message_id, "👍"))
                    self.assertIs(self.one.turn, notify_service.Turn.UNKNOWN)
                    self.assertIsNone(self.one.queued)
                for changed in (
                    raw.replace(b"Ask anything", b"\x1b[2mlocal draft\x1b[0m"),
                    raw.replace("╰─ ✓ Worked for 1s".encode(), b"Working (esc to interrupt)"),
                    raw.replace(b"? for shortcuts", b"esc to interrupt"),
                    raw + b"\nAllow once?",
                ):
                    with (self.subTest(pane=changed), mock.patch.object(control, "_tmux") as tmux):
                        capture.return_value = (screen, changed)
                        self.handle("blocked")
                        tmux.assert_not_called()
                        self.assertEqual(self.reactions()[-1], (self.message_id, "👎"))
                        self.assertIsNone(self.one.queued)

    def test_freehand_hook_routes_only_top_level_turn_outcomes_without_private_content(self):
        """Use the launch grant for both success and failure. Bash events and suppressed turns stay local."""
        from agent_box import cli

        self.one.origin = replace(self.one.origin, agent="freehand", target="freehand-one")
        route = self.event_route()
        base = {"event": "post_turn", "session": "root", "cwd": "/work/demo", "elapsed_s": 0.5,
                "status": "replied", "text": "private command"}

        def hook(payload, **env):
            with (mock.patch.dict(os.environ, route | env, clear=True),
                  mock.patch.object(cli.sys, "argv", ["agent-box", "notify", "freehand"]),
                  mock.patch.object(cli.sys, "stdin", io.StringIO(json.dumps(payload)))):
                cli.main()

        for status in ("replied", "done", "error", "context_full", "interrupted", "unexpected"):
            with self.subTest(status=status):
                hook(base | {"status": status})
                entry, agent, kind, detail, *_ = self.service.deliveries.get_nowait()
                self.assertIs(entry, self.one)
                self.assertEqual(agent, "freehand")
                self.assertEqual(kind, "finished" if status in ("replied", "done") else "failed")
                self.assertNotIn("private", detail)
                self.assertIs(self.one.turn, notify_service.Turn.UNKNOWN)
        for changes in ({"event": "pre_bash"}, {"event": "post_bash"}, {"parent_session": "other"},
                        {"agent_id": "child"}, {"session": None}, {"status": []}):
            hook(base | changes)
        hook(base, AGENT_BOX_NOTIFY_OFF="1")
        self.assertTrue(self.service.deliveries.empty())

    def test_waiting_panes_accept_literal_text_without_a_preview_or_detach(self):
        """A selected pane cannot steal a report reply, even long after completion."""
        value = '  <code>literal & "quoted"</code>\nsecond line  '
        for attached, reply in (("0", 11), ("1", 12), ("1", None)):
            with self.subTest(attached=attached, reply=reply):
                self.api.reset_mock()
                self.bot.selected = self.two if reply else self.one
                self.completion()
                screen = self.screen(session_attached=attached, session_activity="999")
                with (mock.patch.object(control.time, "monotonic", return_value=time.monotonic() + 3600),
                      mock.patch.object(control, "capture", return_value=(screen, CLAUDE_EDITOR)),
                      mock.patch.object(control, "_tmux", side_effect=[b"", b"sent\n", b""]) as tmux):
                    update = self.update(value, reply=reply)
                    self.bot.handle(update, started=0)
                    self.bot.handle(update, started=0)
                    self.bot.handle({"edited_message": update["message"]}, started=0)
                self.assertEqual([c.args[0] for c in tmux.call_args_list], [self.one.origin] * 3)
                self.assertEqual(tmux.call_args_list[0].kwargs["data"], value.encode())
                self.assertEqual(tmux.call_args_list[1].args[1][0], "if-shell")
                self.assertEqual(self.reactions(), [(self.message_id, "👀"), (self.message_id, "👍")])
                ack, = self.requests("sendMessage")
                self.assertNotIn("reply_markup", ack)
                self.assertEqual(ack["reply_parameters"], {"message_id": self.message_id})
                self.assertNotIn(value, ack["text"])
                edit, = self.requests("editMessageText")
                self.assertEqual((edit["message_id"], edit["text"]), (71, "Delivered."))

    def test_untrusted_text_and_foreign_replies_do_not_probe_a_selection(self):
        """A selection must never receive someone else's message or a reply from a different chat."""
        self.bot.selected = self.one
        self.completion()
        with mock.patch.object(control, "capture") as capture:
            self.handle("other user", user=203)
            self.handle("other chat", chat=-102)
            self.handle("old update", date=int(time.time()) - 100)
            for key in ("sender_chat", "forward_origin"):
                update = self.update("forwarded")
                update["message"][key] = {"id": -101}
                self.bot.handle(update, started=0)
            self.api.assert_not_called()
            for key in ("external_reply", "reply_to_message"):
                update = self.update("other target")
                update["message"][key] = {"message_id": 11, "chat": {"id": -102}}
                self.bot.handle(update, started=0)
                self.assertEqual(self.reactions()[-1], (self.message_id, "👎"))
            capture.assert_not_called()

    def test_rejected_tmux_guard_leaves_the_waiting_pane_ready_for_another_reply(self):
        """A skipped paste starts no turn, so the next reply must reach the pane without another Stop."""
        self.completion()
        with (mock.patch.object(control, "capture", return_value=(self.screen(), CLAUDE_EDITOR)),
              mock.patch.object(control, "_tmux", side_effect=[b"", b"changed\n", b"", b"", b"sent\n", b""]) as tmux):
            self.handle("refused", reply=11)
            self.drain()
            self.assertEqual(tmux.call_args_list[1].args[1][-1], "display-message -p changed")
            self.assertIs(self.one.turn, notify_service.Turn.WAITING)
            self.assertIsNone(self.one.queued)
            self.assertIn("pane changed", self.requests("editMessageText")[0]["text"])
            self.handle("try again", reply=11)
        self.assertEqual(tmux.call_args_list[3].kwargs["data"], b"try again")
        self.assertEqual(self.reactions(), [(101, "👀"), (101, "👎"), (102, "👀"), (102, "👍")])

    def test_lost_tmux_ack_never_retries_or_claims_the_input_was_absent(self):
        """The guarded paste may already have reached the CLI when the tmux client times out."""
        self.bot.selected = self.one
        self.advance("started")
        with (mock.patch.object(control, "capture", return_value=(self.screen(), CLAUDE_EDITOR)),
              mock.patch.object(control, "_tmux", side_effect=[b"", None, b""]) as tmux):
            self.handle("only once")
            self.advance("finished")
            self.drain()
            self.assertIs(self.one.turn, notify_service.Turn.BUSY)
            self.advance("finished")
            self.drain()
        self.assertEqual(tmux.call_count, 3)
        self.assertEqual(self.reactions(), [(101, "👀"), (101, "👎")])
        edit, = self.requests("editMessageText")
        self.assertIn("unconfirmed", edit["text"])
        self.assertNotIn("Not delivered", edit["text"])

    def test_busy_hook_queues_reply_and_failure_flushes_once_before_notices(self):
        """Hook receipt controls delivery even if sending the completion report is delayed."""
        self.completion()
        self.bot.selected = self.two
        token = "a" * 64
        self.service.registrations[token] = self.service.registrations.pop("one")
        with TemporaryDirectory() as tmp, notify_service._listener(
            Path(tmp) / "events", socket.SOCK_STREAM,
        ) as listener:
            route = {notify_service.ROUTE_ENV: token, notify_service.SOCKET_ENV: listener.getsockname()}
            receiver = Thread(target=self.service.receive_events, args=(listener,), daemon=True)
            receiver.start()

            def hook(event):
                with (mock.patch.dict(os.environ, route, clear=True),
                      mock.patch.object(sys, "stdin", io.StringIO(json.dumps({"hook_event_name": event})))):
                    notify.notify_claude()

            try:
                hook("UserPromptSubmit")
                self.assertTrue(self.service.deliveries.empty())
                with (mock.patch.object(control, "capture", return_value=(self.screen(), CLAUDE_EDITOR)),
                      mock.patch.object(control, "_tmux", side_effect=[b"", b"sent\n", b""]) as tmux):
                    self.api.return_value = {"result": {"message_id": 70}}
                    self.handle("/screen", reply=11)
                    self.assertIn("Reply with text", self.assert_photo(CLAUDE_EDITOR))
                    self.assertIs(self.bot.receipts[70].entry, self.one)
                    self.api.return_value = {"result": {"message_id": 71}}
                    self.handle("follow-up", reply=12)
                    tmux.assert_not_called()
                    self.assertEqual(self.reactions(), [(self.message_id, "👀")])
                    ack, = self.requests("sendMessage")
                    self.assertIn("Queued", ack["text"])
                    self.assertEqual(ack["reply_markup"], notify.inline_keyboard(("Cancel", "cancel")))
                    hook("StopFailure")
                    self.assertIs(self.one.turn, notify_service.Turn.WAITING)
                    self.assertFalse(self.service.text_jobs.empty())
                    hook("Stop")
                    self.drain()
                    self.assertEqual(tmux.call_count, 3)
                    self.assertEqual(tmux.call_args_list[0].kwargs["data"], b"follow-up")
                    self.assertEqual(tmux.call_args_list[1].args[0], self.one.origin)
                    self.assertEqual(self.reactions(), [(self.message_id, "👀"), (self.message_id, "👍")])
                    edit, = self.requests("editMessageText")
                    self.assertEqual(edit["message_id"], 71)
                    self.assertEqual(edit["reply_markup"], {"inline_keyboard": []})
                    self.assertIsNone(self.one.queued)
            finally:
                self.service.stopped.set()
                receiver.join(2)

    def test_cancel_belongs_to_the_current_ack_and_can_win_during_paste_preparation(self):
        """Even after Stop, the last guard must honor a cancellation before tmux commits."""
        self.bot.selected = self.one
        self.advance("started")
        screen = self.screen()

        def cancel(entry):
            self.press("cancel", 71)
            return screen

        with (mock.patch.object(control, "capture", return_value=(screen, CLAUDE_EDITOR)),
              mock.patch.object(control, "read_screen", side_effect=cancel),
              mock.patch.object(control, "_tmux", return_value=b"") as tmux):
            self.handle("withdraw this")
            self.press("cancel", 71, user=203)
            self.press("cancel", 71, chat=-102)
            self.press("cancel", 71, date=0)
            self.press("cancel", 70)
            self.advance("finished")
            self.drain()
            self.press("cancel", 71)
            self.advance("finished")
            self.drain()
        self.assertEqual([c.args[1][0] for c in tmux.call_args_list], ["load-buffer", "delete-buffer"])
        self.assertEqual(self.reactions(), [(101, "👀"), (101, "👎")])
        edit, = self.requests("editMessageText")
        self.assertIn("Cancelled", edit["text"])
        self.assertEqual(edit["reply_markup"], {"inline_keyboard": []})

    def test_new_message_replaces_only_its_sessions_queue(self):
        """An old button cannot withdraw the replacement or retarget another pane."""
        self.bot.selected = self.one
        self.advance("started")
        with self.service.lock:
            self.service.advance_locked(self.two, "started")
        with (mock.patch.object(control, "capture", return_value=(self.screen(), CLAUDE_EDITOR)),
              mock.patch.object(control, "_tmux", side_effect=[b"", b"sent\n", b""]) as tmux):
            self.handle("old")
            self.api.return_value = {"result": {"message_id": 72}}
            self.handle("replacement")
            self.bot.selected = self.two
            self.api.return_value = {"result": {"message_id": 73}}
            self.handle("other")
            self.press("cancel", 71)
            self.advance("finished")
            self.drain()
        old, new = self.requests("editMessageText")
        self.assertIn("Replaced", old["text"])
        self.assertEqual((old["message_id"], new["message_id"]), (71, 72))
        self.assertIn((101, "👎"), self.reactions())
        self.assertIn((102, "👍"), self.reactions())
        self.assertEqual(tmux.call_args_list[0].kwargs["data"], b"replacement")
        self.assertEqual(self.two.queued.value, "other")

    def test_antigravity_model_calls_and_pauses_keep_screen_replies_until_the_final_stop(self):
        """Repeated starts must neither expire a screen nor discard text queued from it."""
        self.one.origin = replace(self.one.origin, agent="agy")
        route = self.event_route()
        self.completion()
        screen = self.screen(cursor_y="3", cursor_x="2", pane_width="80", pane_height="7")
        busy = AGY_BUSY + "\n➜ [13:04] project │ ctx 89%".encode()
        start = json.dumps({"hookEventName": "PreInvocation"})
        with (mock.patch.dict(os.environ, route, clear=True), mock.patch.object(sys, "stdout", io.StringIO()),
              mock.patch.object(control, "capture", return_value=(screen, busy)) as capture,
              mock.patch.object(control, "_tmux", side_effect=[b"", b"sent\n", b""]) as tmux):
            notify.notify_agy(start)
            self.handle("/screen", reply=11)
            self.assertIn("Reply with text", self.assert_photo(busy, screen))
            self.api.return_value = {"result": {"message_id": 72}}
            for _ in range(3):
                notify.notify_agy(json.dumps({"hookEventName": "Stop", "fullyIdle": False}))
                self.assertTrue(self.service.deliveries.empty())
                self.assertIs(self.one.turn, notify_service.Turn.PAUSED)
                self.assertTrue(self.bot.receipts[11].current_text())
                self.assertTrue(self.bot.receipts[71].current_text())
                notify.notify_agy(start)
            self.handle("follow-up", reply=71)
            self.assertIn("Queued", self.requests("sendMessage")[-1]["text"])
            for _ in range(8):
                notify.notify_agy(start)
            self.drain()
            tmux.assert_not_called()
            capture.return_value = self.screen(), b">"
            notify.notify_agy(json.dumps({"hookEventName": "Stop", "fullyIdle": True}))
            self.drain()
            self.assertEqual(self.service.deliveries.get_nowait()[2], "finished")
            self.assertTrue(self.service.deliveries.empty())
            self.assertEqual(tmux.call_args_list[0].kwargs["data"], b"follow-up")
            self.assertEqual(self.reactions(), [(self.message_id, "👀"), (self.message_id, "👍")])
            for reply in (11, 71):
                self.handle("too late", reply=reply)
                self.assertIn("reply target expired", self.requests("sendMessage")[-1]["text"])

    def test_antigravity_resuming_during_paste_waits_for_the_next_idle_prompt(self):
        """A background result can close the first paste window without superseding the message."""
        self.one.origin = replace(self.one.origin, agent="agy")
        self.completion()
        screen = self.screen()
        self.advance("started")

        def resume(entry):
            self.advance("started")
            return screen

        with (mock.patch.object(control, "capture", return_value=(screen, b">")),
              mock.patch.object(control, "_tmux", side_effect=[b"", b"", b"", b"sent\n", b""]) as tmux):
            self.handle("still needed", reply=11)
            self.advance("paused")
            with mock.patch.object(control, "read_screen", side_effect=resume):
                self.drain()
            self.assertEqual(self.one.queued.value, "still needed")
            self.advance("paused")
            self.drain()
            self.assertIsNone(self.one.queued)
            self.advance("finished")
            self.drain()
        self.assertEqual([call.args[1][0] for call in tmux.call_args_list],
                         ["load-buffer", "delete-buffer", "load-buffer", "if-shell", "delete-buffer"])
        self.assertEqual(self.reactions(), [(self.message_id, "👀"), (self.message_id, "👍")])

    def test_claude_pause_accepts_text_but_a_submitted_prompt_starts_a_new_turn(self):
        """A paused request keeps the last report and its screen until a new prompt supersedes the screen."""
        self.completion()
        self.advance("started")
        self.receipt(self.one, 13)
        self.advance("paused")
        with (mock.patch.object(control, "capture", return_value=(self.screen(), CLAUDE_EDITOR)),
              mock.patch.object(control, "_tmux", side_effect=[b"", b"sent\n", b""]) as tmux):
            self.handle("/screen", reply=11)
            self.assertIn("Reply with text", self.assert_photo(CLAUDE_EDITOR))
            self.handle("send now", reply=13)
            self.assertEqual(tmux.call_args_list[0].kwargs["data"], b"send now")
            self.advance("paused")
            self.receipt(self.one, 14)
            self.advance("started")
            self.handle("stale", reply=14)
            self.assertIn("reply target expired", self.requests("sendMessage")[-1]["text"])
            self.handle("next", reply=11)
            self.assertEqual(self.one.queued.value, "next")

    def test_antigravity_stays_blocked_until_its_own_resume_event(self):
        """Antigravity reports resumption itself; a pane that hides its dialog from the parser must not reopen the queue."""
        self.bot.selected = self.one
        self.one.origin = replace(self.one.origin, agent="agy")
        self.advance("started")
        self.advance("terminal-input")
        with mock.patch.object(control, "capture", return_value=(self.screen(), b">")):
            self.handle("while blocked")
        self.assertIs(self.one.turn, notify_service.Turn.DIALOG)
        self.assertEqual(self.requests("sendMessage")[-1]["text"], control.DIALOG)
        self.assertIsNone(self.one.queued)

    def test_local_claude_and_minimax_answers_reopen_the_queue_until_stop(self):
        """A local answer has no resume hook. Only the same dialog's disappearance can reopen the queue."""
        self.bot.selected = self.one
        for agent, kind, editor in (("claude", "permission", CLAUDE_EDITOR), ("mcode", "terminal-permission", b">")):
            with (self.subTest(agent=agent),
                  mock.patch.object(control, "capture", return_value=(self.screen(), b"Allow once")) as capture,
                  mock.patch.object(control, "_tmux", side_effect=[b"", b"sent\n", b""]) as tmux):
                self.one.origin = replace(self.one.origin, agent=agent)
                self.advance("started")
                self.advance(kind)
                self.handle("while open")
                self.assertEqual(self.requests("sendMessage")[-1]["text"], control.DIALOG)
                self.assertIs(self.one.turn, notify_service.Turn.DIALOG)

                def newer_dialog(_entry, **_kwargs):
                    self.advance(kind)
                    return self.screen(), editor

                capture.side_effect = newer_dialog
                self.handle("stale capture")
                self.assertIs(self.one.turn, notify_service.Turn.DIALOG)
                self.assertIsNone(self.one.queued)
                generation = self.one.generation
                capture.side_effect = None
                capture.return_value = self.screen(), editor
                self.handle("after local answer")
                self.assertEqual(self.one.generation, generation)
                self.assertIs(self.one.turn, notify_service.Turn.BUSY)
                self.assertIn("Queued", self.requests("sendMessage")[-1]["text"])
                tmux.assert_not_called()
                self.advance("finished")
                self.drain()
                self.assertEqual(tmux.call_args_list[0].kwargs["data"], b"after local answer")
                self.assertEqual(self.reactions()[-1], (self.message_id, "👍"))

    def test_local_antigravity_answer_silently_reopens_the_queue_for_the_same_turn(self):
        """Working after a dialog must accept follow-ups without sending a notice or discarding queued text."""
        self.one.origin = replace(self.one.origin, agent="agy")
        self.bot.selected = self.one
        route = self.event_route()
        self.advance("started")
        watcher = notify.AgyStatusWatcher(environment=route)
        watcher.feed(OPEN + b"state=blocked:kind=permission\x07", bytearray())
        self.assertEqual(self.service.deliveries.get(timeout=2)[2], "terminal-permission")
        self.service.deliveries.task_done()
        self.assertIs(self.one.turn, notify_service.Turn.DIALOG)
        watcher.feed(OPEN + b"state=working\x07", bytearray())
        watcher.queue.put(None)
        watcher.worker.join(2)
        self.assertIs(self.one.turn, notify_service.Turn.BUSY)
        with (mock.patch.object(control, "capture", return_value=(self.screen(), "›".encode())),
              mock.patch.object(control, "_tmux", side_effect=[b"", b"sent\n", b""]) as tmux):
            self.handle("follow-up")
            self.assertIn("Queued", self.requests("sendMessage")[0]["text"])
            notify_service.submit(route, "agy", "resumed", "")
            tmux.assert_not_called()
            self.advance("finished")
            notify_service.submit(route, "agy", "resumed", "")
            self.drain()
        self.assertTrue(self.service.deliveries.empty())
        self.assertEqual(tmux.call_args_list[0].kwargs["data"], b"follow-up")
        self.assertEqual(self.reactions(), [(101, "👀"), (101, "👍")])

    def test_offline_claude_question_discards_queued_text_before_the_next_stop(self):
        """A polling outage must leave Claude in charge of the dialog and prevent a stale paste on recovery."""
        route = self.event_route()
        self.bot.selected = self.one
        self.bot.connected = True
        self.advance("started")
        with (mock.patch.object(control, "capture", return_value=(self.screen(), CLAUDE_EDITOR)),
              mock.patch.object(control, "send_text") as send):
            self.handle("queued")
            self.bot.connected = False
            question = {"question": "Proceed?", "multiSelect": False, "options": [{"label": "Yes"}]}
            self.assertIsNone(notify_service.submit_prompt(route, "native-question", question))
            self.assertIs(self.one.turn, notify_service.Turn.DIALOG)
            self.assertIsNone(self.one.prompt)
            self.assertEqual(self.service.deliveries.get_nowait()[2], "terminal-question")
            self.bot.connected = True
            self.advance("finished")
            self.drain()
            send.assert_not_called()
        self.assertIsNone(self.one.queued)
        self.assertEqual(self.reactions(), [(101, "👀"), (101, "👎")])
        self.assertIn("dialog", self.requests("editMessageText")[0]["text"])

    def test_local_turn_exit_or_dialog_invalidates_scheduled_delivery(self):
        """No later Stop can resurrect text after its session or turn has been superseded."""
        for event, reason in (("started", "newer local turn"), ("exit", "session closed"),
                              ("permission", "dialog"), ("cancel", "Cancelled")):
            with (self.subTest(event=event),
                  mock.patch.object(control, "capture", return_value=(self.screen(), CLAUDE_EDITOR)),
                  mock.patch.object(control, "send_text") as send):
                self.api.reset_mock()
                self.one = self.bot.selected = self.registration("one")
                self.advance("started")
                self.handle("queued")
                source = self.message_id
                self.advance("finished")
                if event == "exit":
                    with self.service.lock:
                        self.service._drop_registration("one")
                    self.one = self.registration("one")
                elif event == "cancel":
                    self.press("cancel", 71)
                else:
                    self.advance(event)
                self.advance("finished")
                self.drain()
                send.assert_not_called()
                self.assertEqual(self.reactions(), [(source, "👀"), (source, "👎")])
                edit, = self.requests("editMessageText")
                self.assertIn(reason, edit["text"])
                self.assertEqual(edit["reply_markup"], {"inline_keyboard": []})

    def test_ack_races_and_reaction_failures_do_not_strand_input(self):
        """A pause or final Stop may beat the button ID. A missing button must fail closed."""
        for event in ("finished", "paused", "started", "ack failed"):
            with self.subTest(event=event):
                self.api.reset_mock()
                self.bot.selected = self.one
                self.advance("started")

                def request(_token, method, body, **_kwargs):
                    if method == "setMessageReaction":
                        raise TimeoutError
                    if method == "sendMessage" and "reply_markup" in body:
                        if event == "ack failed":
                            return None
                        self.advance(event)
                    return {"result": {"message_id": 71}}

                self.api.side_effect = request
                with (mock.patch.object(control, "capture", return_value=(self.screen(), CLAUDE_EDITOR)),
                      mock.patch.object(control, "_tmux", side_effect=[b"", b"sent\n", b""]) as tmux):
                    self.handle("queued")
                    self.drain()
                self.assertIsNone(self.one.queued)
                delivered = event in ("finished", "paused")
                self.assertEqual(tmux.call_count, 3 if delivered else 0)
                if event == "ack failed":
                    self.assertIn("not sent", self.requests("sendMessage")[-1]["text"])
                else:
                    edit, = self.requests("editMessageText")
                    self.assertIn("Delivered" if delivered else "newer local turn", edit["text"])

    def test_fresh_claude_requires_an_empty_composer_before_the_first_turn(self):
        """The first Telegram message can start Claude without overwriting local input."""
        self.bot.selected = self.one
        with (mock.patch.object(control, "capture") as capture,
              mock.patch.object(control, "_tmux", side_effect=[b"", b"sent\n", b""]) as tmux):
            for raw, refusal in ((CLAUDE_EDITOR.replace(b" ", b" draft"), control.DRAFT),
                                 (QUESTION_MENU, control.DIALOG), (b"starting", control.UNSURE)):
                capture.return_value = self.screen(), raw
                self.handle("please start")
                self.assertEqual(self.requests("sendMessage")[-1]["text"], refusal)
                self.assertIsNone(self.one.queued)
            tmux.assert_not_called()
            capture.return_value = self.screen(), CLAUDE_EDITOR
            self.handle("/screen")
            self.assertIn("Reply with text", self.assert_photo(CLAUDE_EDITOR))
            self.handle("please start", reply=71)
        self.assertEqual(tmux.call_args_list[0].kwargs["data"], b"please start")
        self.assertEqual(self.requests("editMessageText")[-1]["text"], "Delivered.")
        self.assertIs(self.one.turn, notify_service.Turn.BUSY)

    def test_fresh_terminal_refuses_an_active_turn_but_known_busy_sessions_queue(self):
        """A missed start hook leaves a usable composer, but a paste could interrupt the active turn."""
        for agent, raw, row in (
            ("claude", CLAUDE_EDITOR + b"\n\x1b[2m  auto mode on \xc2\xb7 esc to interrupt\x1b[0m", "1"),
            ("claude", "✶ Baking…\n".encode() + CLAUDE_EDITOR, "2"),
            ("codex", "• Working (5s • Esc to interrupt)\n\n›".encode(), "2"),
            ("agy", AGY_BUSY, "3"),
        ):
            with self.subTest(agent=agent, raw=raw):
                entry = self.registration("fresh")
                entry.origin = replace(entry.origin, agent=agent)
                self.bot.selected = entry
                screen = self.screen(cursor_y=row, pane_height="5", pane_width="48")
                with (mock.patch.object(control, "capture", return_value=(screen, raw)),
                      mock.patch.object(control, "_tmux") as tmux):
                    self.handle("/screen")
                    self.assertIn("Input is unavailable", self.assert_photo(raw, screen))
                    self.handle("first message", reply=71)
                    self.assertIn("active turn", self.requests("sendMessage")[-1]["text"])
                    self.assertIsNone(entry.queued)
                    with self.service.lock:
                        self.service.advance_locked(entry, "started")
                    self.handle("follow-up")
                    self.assertIn("Queued", self.requests("sendMessage")[-1]["text"])
                    self.assertEqual(entry.queued.value, "follow-up")
                    tmux.assert_not_called()

    def test_fresh_codex_probes_the_private_server_once_before_starting_a_turn(self):
        """The first turn needs no local Stop, but a second send cannot race turn/start."""
        self.codex_session()

        def start(*args, **kwargs):
            self.handle("second message")
            return mock.Mock(returncode=0, stdout=b"sent\n")

        with (mock.patch.object(control, "capture") as capture,
              mock.patch.object(control.subprocess, "run", side_effect=start) as run):
            self.handle("first message")
        capture.assert_not_called()
        run.assert_called_once()
        self.assertEqual(run.call_args.args[0][-3:], ["notify", "codex-turn", self.one.codex_endpoint])
        self.assertEqual(run.call_args.kwargs["input"], b"first message")
        self.assertIn("previous message", self.requests("sendMessage")[-1]["text"])
        self.assertEqual(self.requests("editMessageText")[-1]["text"], "Delivered.")
        self.assertIs(self.one.turn, notify_service.Turn.BUSY)

    def test_fresh_busy_codex_refuses_instead_of_waiting_for_an_unseen_stop(self):
        """A thread already active before the service saw it promises no Stop to deliver after."""
        self.codex_session()
        with (mock.patch.object(control, "capture") as capture,
              mock.patch.object(control.subprocess, "run",
                                return_value=mock.Mock(returncode=0, stdout=b"busy\n")) as run):
            self.handle("first message")
            self.handle("second message")
        capture.assert_not_called()
        self.assertEqual(run.call_count, 2)
        self.assertIn("not idle yet", self.requests("editMessageText")[-1]["text"])
        self.assertIsNone(self.one.queued)
        self.assertIs(self.one.turn, notify_service.Turn.UNKNOWN)

    def test_dialog_draft_and_reserved_text_refuse_with_reasons(self):
        """An empty-looking history line or a permission menu must never authorize input."""
        self.bot.selected = self.one
        with mock.patch.object(control, "send_text") as send:
            self.completion()
            self.one.prompt = object()
            self.handle("blocked", reply=11)
            self.assertIn("dialog", self.api.call_args.args[2]["text"])
            self.one.prompt = None
            for value in (" /command", "  !shell", "/send"):
                self.handle(value, reply=11)
                self.assertIn("reserved", self.api.call_args.args[2]["text"])
            for state in ("finished", "started"):
                self.advance(state)
                for agent, raw, fields, reason in (
                    ("claude", "❯ local note", {}, "draft"),
                    ("claude", "❯\n  continuation", {}, "draft"),
                    ("claude", "❯\n❯ 1. Yes\n  2. No", {}, "dialog"),
                    ("codex", "›\nEnter to select", {}, "dialog"),
                    ("codex", "› keep this", {}, "draft"),
                    ("codex", "❯", {}, "verify"),
                    ("mcode", "unrecognized editor", {}, "verify"),
                    ("agy", "❯\noutput", {"cursor_y": "1"}, "verify"),
                    ("claude", "❯", {"pane_in_mode": "1"}, "unavailable"),
                    ("claude", "❯", {"pane_input_off": "1"}, "unavailable"),
                    ("claude", "❯", {"bracket_paste_flag": "0"}, "unavailable"),
                ):
                    self.one.origin = replace(self.one.origin, agent=agent)
                    with (self.subTest(state=state, agent=agent, raw=raw, fields=fields),
                          mock.patch.object(control, "capture", return_value=(self.screen(**fields), raw.encode()))):
                        self.handle("blocked")
                        self.assertIn(reason, self.api.call_args.args[2]["text"])
                        self.assertEqual(self.reactions()[-1], (self.message_id, "👎"))
                        self.assertIsNone(self.one.queued)
            send.assert_not_called()

    def test_claude_requires_a_bare_prompt_between_adjacent_rules(self):
        """A bare marker on a continuation line must never authorize a paste over a local draft."""
        for raw, reason in (
            ("────\n❯ Explain this output\n  ❯\n────", control.DRAFT),
            ("────\n❯\n  continuation\n  ❯\n────", control.DRAFT),
            ("❯ Explain this output\n  ❯\n────", control.DRAFT),
            # A prompt frame typed into the draft is indented; only Claude's own frame is flush.
            ("────\n❯ Explain this output\n  ────\n  ❯\n  ────\n────", control.DRAFT),
            ("❯\n────", control.UNSURE),
            ("────\n❯", control.UNSURE),
            ("────\n\n❯\n────", control.UNSURE),
            ("────\n❯\n\n────", control.UNSURE),
            ("────\n❯\n────", ""),
        ):
            with self.subTest(raw=raw):
                screen = self.screen(cursor_y=str(raw.count("\n", 0, raw.rindex("❯"))))
                self.assertEqual(control.input_refusal("claude", screen, raw.encode(), "hello"), reason)

    def test_bare_continuation_markers_cannot_hide_non_claude_drafts(self):
        """Pasting at a bare marker would submit earlier lines of the user's draft with the follow-up."""
        for agent, prompt, marker in (("mcode", "❯", ">"), ("agy", "❯", ">"), ("codex", "›", "›")):
            for prefix in (f"{prompt} Explain this output", f"{prompt} Explain this output\n",
                           "  continuation", "────\nlocal text\n"):
                with self.subTest(agent=agent, prefix=prefix):
                    raw = f"{prefix}\n  {marker}"
                    screen = self.screen(cursor_y=str(raw.count("\n")))
                    self.assertEqual(control.input_refusal(agent, screen, raw.encode(), "hello"), control.DRAFT)

    def test_menu_words_in_history_do_not_block_an_empty_composer(self):
        """Only the active input area or a menu replacing it can signal a dialog."""
        for agent, raw, reason in (
            ("claude", "No permission required\n────\n❯\n────", ""),
            ("codex", "Choose an option\n›", ""),
            ("mcode", "Allow once\n>", ""),
            ("agy", "Enter to confirm\n❯", ""),
            ("claude", "────\n❯\n────\nEsc to cancel", control.DIALOG),
            ("claude", "Permission required\n  1. Yes\n  2. No", control.DIALOG),
        ):
            with self.subTest(agent=agent, raw=raw):
                self.assertEqual(control.input_refusal(agent, self.screen(cursor_y="1"), raw.encode(), "hi"), reason)

    def test_faint_composer_placeholder_is_not_a_draft(self):
        """Idle Codex dims "Ask Codex to do anything" in its composer; treating it as a draft refused every message."""
        screen = self.screen(cursor_y="1")
        idle = b"history\n\x1b[1m\x1b[39m\xe2\x80\xba\x1b[0m \x1b[2mAsk Codex to do anything\x1b[0m   "
        typed = b"history\n\x1b[1m\x1b[39m\xe2\x80\xba\x1b[0m draft text here   "
        framed = "────\n› \x1b[2mAsk Codex to do anything\n────\x1b[0m\nmodel\ncontext left".encode()
        self.assertEqual(control.input_refusal("codex", screen, framed, "hello"), "")
        self.assertEqual(control.input_refusal("codex", screen, idle, "hello"), "")
        self.assertIn("draft", control.input_refusal("codex", screen, typed, "hello"))

    def test_a_busy_claude_with_a_grey_prompt_still_shows_an_empty_editor(self):
        """Claude greys its prompt and rules while working; blanking them refused every queued follow-up."""
        rule = "\x1b[38;2;128;128;128m" + "─" * 20 + "\x1b[39m\n"
        busy = ("✶ Baking…\n" + rule + "\x1b[38;2;168;168;168m❯\xa0\x1b[39m\n" + rule
                + "  status\n  auto mode on · esc to interrupt").encode()
        self.assertEqual(control.input_refusal("claude", self.screen(cursor_y="2"), busy, "hello"), "")

    def test_antigravity_cancel_shortcut_needs_a_complete_empty_editor(self):
        """A menu can end with the same shortcut. Only the busy editor may take a queued reply."""
        screen = self.screen(cursor_y="3", cursor_x="2")
        self.assertEqual(control.input_refusal("agy", screen, AGY_BUSY, "hello"), "")
        # A live pane lists running background commands, whose text is arbitrary.
        rule = "────────────────────\n"
        tasks = ("  ● [14:05:51] agent-box workflow delegate 13 --role worker\n"
                 "  ● [14:06:02] ./allow once.sh\n" * 6 + rule)
        waiting = AGY_BUSY.decode().replace("esc to cancel", tasks + "esc to cancel")
        for footer in ("esc to cancel", "? for shortcuts"):
            self.assertEqual(control.input_refusal(
                "agy", screen, waiting.replace("esc to cancel", footer).encode(), "hello"), "")
        self.assertEqual(control.input_refusal(
            "agy", screen, waiting.replace(tasks, "  Permission required\n" + rule).encode(), "hello"), control.DIALOG)
        self.assertEqual(control.input_refusal(
            "agy", screen, waiting.replace("> ", "> draft").encode(), "hello"), control.DRAFT)
        for raw, reason in (
            (b"  Continue\n  Exit\n\n>\nesc to cancel", control.DIALOG),
            (AGY_BUSY.replace(b"esc to cancel", b"Enter to select   esc to cancel"), control.DIALOG),
            (AGY_BUSY + b"\nPermission required", control.DIALOG),
            (AGY_BUSY.replace(b"Validate, review and land", b"No permission required"), ""),
            (AGY_BUSY.replace(b"> ", b"> draft"), control.DRAFT),
            (AGY_BUSY.replace(b"> ", b"> \x1b[2mdraft\x1b[0m"), control.DRAFT),
            (AGY_BUSY.replace("────────────────────".encode(), b""), control.DIALOG),
            (AGY_BUSY.replace("───────── ctx 89% ──".encode(), b""), control.DIALOG),
        ):
            with self.subTest(raw=raw):
                self.assertEqual(control.input_refusal("agy", screen, raw, "hello"), reason)
        self.assertEqual(control.input_refusal("agy", self.screen(cursor_y="4"), AGY_BUSY, "hello"), control.DIALOG)
        self.assertEqual(control.input_refusal("mcode", screen, AGY_BUSY, "hello"), control.DIALOG)

    def test_grey_placeholders_and_labelled_rules_leave_an_idle_composer_empty(self):
        """Live Antigravity and MiniMax panes draw placeholders and rules in grey; reading them as drafts refused every message."""
        rule = "\x1b[90m" + "─" * 20 + "\x1b[39m\n"
        agy_idle = (rule + "\x1b[94m>\x1b[39m \x1b[90mAuto mode: edits auto-approved\x1b[39m\n"
                    "\x1b[90m" + "─" * 12 + " ctx 0% ──\x1b[39m\n? for shortcuts\nstatus").encode()
        mcode_idle = ("    ────\n  \x1b[1m›  \x1b[0m\x1b[7m\x1b[38;2;173;173;173mA\x1b[0m"
                      "\x1b[38;2;173;173;173msk Mcode to do anything\x1b[39m\n    ────\n  status").encode()
        self.assertEqual(control.input_refusal("agy", self.screen(cursor_y="1"), agy_idle, "hello"), "")
        self.assertEqual(control.input_refusal("mcode", self.screen(cursor_y="1"), mcode_idle, "hello"), "")
        typed = agy_idle.replace("\x1b[90mAuto mode: edits auto-approved".encode(), b"draft text")
        self.assertEqual(control.input_refusal("agy", self.screen(cursor_y="1"), typed, "hello"), control.DRAFT)
        menu = b"  Not now\n  Wait until quota resets\nKeyboard: \xe2\x86\x91/\xe2\x86\x93 Navigate  enter Select  esc Close"
        self.assertEqual(control.input_refusal("agy", self.screen(cursor_y="2"), menu, "hello"), control.DIALOG)

    def test_streaming_output_allows_queueing_but_must_settle_before_paste(self):
        """Scrolling must not lose a follow-up, but a moving pane cannot authorize the final paste."""
        self.bot.selected = self.one
        self.advance("started")
        screen = self.screen(pane_id="%7")
        fields = screen.fields
        moved = fields | {"history_size": "1", "cursor_x": "2", "cursor_y": "1"}
        with (mock.patch.object(control, "_tmux", return_value=CLAUDE_EDITOR) as tmux,
              mock.patch.object(control, "pane_fields") as probe):
            for change in ({"pane_id": "%8"}, {"pane_width": "80"}, {"pane_in_mode": "1"}):
                with self.subTest(change=change):
                    probe.side_effect = [fields, moved | change]
                    self.handle("unsafe")
                    self.assertIsNone(self.one.queued)
                    self.assertEqual(self.reactions()[-1], (self.message_id, "👎"))

            probe.side_effect = [fields, moved]
            self.handle("follow-up")
            self.assertEqual(self.one.queued.pane, screen.identity)
            self.assertIn("Queued", self.requests("sendMessage")[-1]["text"])
            self.advance("finished")
            probe.side_effect = [moved, moved, moved, moved | {"history_size": "2"}]
            self.drain()
        self.assertNotIn("if-shell", [call.args[1][0] for call in tmux.call_args_list])
        self.assertIn("pane changed", self.requests("editMessageText")[-1]["text"])

    def test_stop_rechecks_queued_composer_and_original_pane(self):
        """A draft or a replacement pane can appear while the agent is still working."""
        self.bot.selected = self.one
        for agent, marker, changed, reason in (("codex", "›", {}, "draft"),
                                               ("mcode", "❯", {"pane_id": "%9"}, "replaced"),
                                               ("agy", "›", {"pane_pid": "100"}, "replaced")):
            self.one.origin = replace(self.one.origin, agent=agent)
            self.advance("started")
            self.api.reset_mock()
            raw = marker if changed else marker + " local draft"
            with (self.subTest(agent=agent), mock.patch.object(control, "send_text") as send,
                  mock.patch.object(control, "capture", side_effect=[
                      (self.screen(), marker.encode()), (self.screen(**changed), raw.encode()),
                  ])):
                self.handle("queued")
                self.advance("finished")
                self.drain()
                send.assert_not_called()
                edit, = self.requests("editMessageText")
                self.assertIn(reason, edit["text"])
                self.assertEqual(self.reactions()[-1], (self.message_id, "👎"))

    def test_colored_photo_reply_rechecks_the_entire_frame_before_paste(self):
        """A color-only redraw must abort input, even with the same visible prompt."""
        self.completion()
        self.bot.selected = self.two
        raw = "────\n\x1b[31m❯\x1b[m\n────".encode()
        fields = self.screen(pane_id="%7").fields
        with (mock.patch.object(control, "pane_fields", return_value=fields),
              mock.patch.object(control, "_tmux", return_value=raw) as tmux):
            self.handle("/screen", reply=11)
            tmux.assert_called_once_with(self.one.origin, ("capture-pane", "-p", "-e", "-N", "-t", "%7"))
            self.assertIn("Reply with text", self.assert_photo(raw))
            self.assertIs(self.bot.receipts[71].entry, self.one)
            tmux.reset_mock()
            tmux.side_effect = [raw, b"", raw.replace(b"31m", b"32m"), b""]
            self.api.return_value = {"result": {"message_id": 72}}
            self.handle("follow-up", reply=71)
            self.drain()
            self.assertIn("pane changed", self.api.call_args.args[2]["text"])
            self.assertEqual([call.args[1][0] for call in tmux.call_args_list],
                             ["capture-pane", "load-buffer", "capture-pane", "delete-buffer"])

    def test_screen_document_only_outside_photo_limits(self):
        """The Bot API counts pixels and rejects extreme proportions in either orientation."""
        self.bot.selected = self.one
        for cols, rows, document in [(100, 3, False), (101, 3, True), (1, 13, True),
                                     (1000, 66, False), (1000, 67, True)]:
            screen = self.screen(pane_width=str(cols), pane_height=str(rows))
            with (self.subTest(cols=cols, rows=rows),
                  mock.patch.object(control, "capture", return_value=(screen, b"pane")),
                  mock.patch.object(control, "render", return_value=b"png")):
                self.handle("/screen")
                _, method, body = self.api.call_args.args
                self.assertEqual(method, "sendDocument" if document else "sendPhoto")
                self.assertEqual(body["document" if document else "photo"], b"png")
                self.assertEqual(body["chat_id"], -101)
                self.assertIn("Input is unavailable", body["caption"])
                self.assertIs(self.bot.receipts[71].entry, self.one)

    def test_command_age_counts_to_its_fetch_not_to_a_slow_batch(self):
        """Screen uploads earlier in a batch can take minutes; a fresh command must still get its answer."""
        fetched = time.time() - 200
        self.bot.handle(self.update("/help", date=int(fetched) - 10), started=0, received=fetched)
        self.assertEqual(self.api.call_args.args[2]["text"], control.HELP)

    def test_screen_offers_text_only_when_the_pane_accepts_it(self):
        """Copy mode or disabled input refuses a later reply, so the caption must not invite one."""
        self.bot.selected = self.one
        self.completion()
        for fields, invited in (({}, True), ({"pane_in_mode": "1"}, False), ({"bracket_paste_flag": "0"}, False)):
            with (self.subTest(fields=fields),
                  mock.patch.object(control, "capture", return_value=(self.screen(**fields), b"pane"))):
                self.handle("/screen")
                caption = self.assert_photo(b"pane")
                self.assertEqual(caption.startswith("Reply with text"), invited, caption)

    def test_screen_failures_keep_a_readable_text_reply_target(self):
        """An unavailable renderer or upload must not leave the user without a usable screen."""
        raw = b"\x1b]8;;https://hidden\x1b\\\x1b[1m<&>\x1b[0m\x1b]8;;\x07"
        self.bot.selected = self.one
        self.completion()
        for stage in ("render", "upload"):
            with (self.subTest(stage=stage), ExitStack() as stack,
                  mock.patch.object(control, "capture", return_value=(self.screen(), raw))):
                self.api.reset_mock()
                self.bot.receipts.clear()
                if stage == "render":
                    stack.enter_context(mock.patch.object(control, "render", side_effect=ValueError))
                else:
                    self.api.side_effect = [None, {"result": {"message_id": 71}}]
                self.handle("/screen")
                methods = [call.args[1] for call in self.api.call_args_list]
                self.assertEqual(methods, ["sendMessage"] if stage == "render" else ["sendPhoto", "sendMessage"])
                body = self.api.call_args.args[2]
                self.assertEqual(body["text"], "Reply with text for this session.\n<pre>&lt;&amp;&gt;</pre>")
                self.assertEqual(body["parse_mode"], "HTML")
                self.assertIs(self.bot.receipts[71].entry, self.one)

    def test_revoked_pane_does_not_retry_with_text(self):
        """The first upload can outlive the grant authorizing the fallback."""
        self.bot.selected = self.one

        def retire(_token, method, *_args, **_kwargs):
            if method == "sendPhoto":
                del self.service.registrations["one"]

        self.api.side_effect = retire
        with mock.patch.object(control, "capture", return_value=(self.screen(), b"private")):
            self.handle("/screen")
        self.assertEqual([call.args[1] for call in self.api.call_args_list], ["sendPhoto", "sendMessage"])
        self.assertIn("unavailable", self.api.call_args.args[2]["text"])
        self.assertNotIn("private", self.api.call_args.args[2]["text"])
        self.assertFalse(self.bot.receipts)

    def test_a_frame_outdated_during_a_failed_upload_asks_for_a_new_screen(self):
        """A stale frame is never sent as text, but a still-authorized chat must not be left without an answer."""
        self.bot.selected = self.one

        def advance(_token, method, *_args, **_kwargs):
            if method == "sendPhoto":
                self.one.generation += 1
                return None
            return {"ok": True, "result": {"message_id": 41}}

        self.api.side_effect = advance
        with mock.patch.object(control, "capture", return_value=(self.screen(), b"private")):
            self.handle("/screen")
        self.assertEqual([call.args[1] for call in self.api.call_args_list], ["sendPhoto", "sendMessage"])
        text = self.api.call_args.args[2]["text"]
        self.assertIn("Try /screen again", text)
        self.assertNotIn("private", text)
        self.assertFalse(self.bot.receipts)

    def test_delayed_notice_cannot_rewind_a_newer_completion(self):
        """An earlier turn still identifies the screen without granting input to a later turn."""
        self.bot.selected = self.two
        self.completion()
        generation = self.one.generation
        self.advance("started")
        self.advance("finished")
        self.service.notice_receipt(self.one, "finished", generation, None)(13)
        with mock.patch.object(control, "capture", return_value=(self.screen(), b"origin pane")) as capture:
            self.handle("/screen", reply=13)
            self.assertIn("Input is unavailable", self.assert_photo(b"origin pane"))
            for message_id in (11, 12, 13, 71):
                self.handle("stale text", reply=message_id)
                self.assertIn("reply target expired", self.api.call_args.args[2]["text"])
            capture.assert_called_once_with(self.one)
        self.assertIs(self.bot.selected, self.two)

    def test_screen_reply_discards_capture_if_the_live_turn_changes(self):
        """A read-only request still discards a frame captured across turn turnover."""
        self.receipt(self.one, 11)
        self.one.generation += 1

        def capture(entry):
            entry.generation += 1
            return self.screen(), b"changed frame"

        with mock.patch.object(control, "capture", side_effect=capture):
            self.handle("/screen", reply=11)
        self.assertIn("changed during capture", self.api.call_args.args[2]["text"])
        self.assertNotIn("changed frame", self.api.call_args.args[2]["text"])

    def test_pane_fields_allow_only_bracketed_paste_to_be_unreported(self):
        """Older tmux can omit paste state, while missing identity or safety fields fail closed."""
        fields = self.screen().fields | {
            control.PANE_MARKER: f"{self.one.control_marker}:3:4",
            "pid": "4", "pane_pid": "3", "session_id": "$0", "window_id": "@0", "pane_id": "%0",
            "session_windows": "1", "window_panes": "1",
        }
        with mock.patch.object(control, "_tmux") as tmux:
            for name in control._FORMATS:
                with self.subTest(field=name):
                    incomplete = fields | {name: ""}
                    tmux.return_value = ("|".join(incomplete[k] for k in control._FORMATS) + "\n").encode()
                    self.assertEqual(control.pane_fields(self.one),
                                     incomplete if name == "bracket_paste_flag" else None)

    def test_unreported_bracketed_paste_allows_only_literal_one_line_reply(self):
        """A multiline or control-character reply cannot paste or consume an older tmux turn."""
        screen = self.screen(bracket_paste_flag="")
        self.completion()
        with (mock.patch.object(control, "capture", return_value=(screen, b"editor")),
              mock.patch.object(control, "read_screen", return_value=screen),
              mock.patch.object(control, "_tmux", side_effect=[b"", b"sent\n", b""]) as tmux):
            self.handle("/screen", reply=11)
            self.assertIn("(one line only).", self.assert_photo(b"editor"))
            self.api.return_value = {"result": {"message_id": 72}}
            for value in ("first\nsecond", "trailing newline\n", "first\u2028second", "escape\x1b", "return\r"):
                with self.subTest(value=value):
                    self.handle(value, reply=71)
                    tmux.assert_not_called()
                    self.assertIsNone(self.one.queued)
            with mock.patch.object(control, "capture", return_value=(screen, CLAUDE_EDITOR)):
                self.handle("$(echo literal); quoted", reply=71)
        self.assertEqual([call.args[1][0] for call in tmux.call_args_list],
                         ["load-buffer", "if-shell", "delete-buffer"])
        self.assertEqual(tmux.call_args_list[0].kwargs["data"], b"$(echo literal); quoted")
        self.assertIs(self.one.turn, notify_service.Turn.BUSY)

    def test_workspace_tmux_keeps_stdin_only_for_buffer_writes(self):
        """Podman exec otherwise drops the literal text destined for tmux load-buffer."""
        origin = notify_service.Origin("claude", "one", "one", container="box", executable="/podman")
        with mock.patch.object(control.subprocess, "run", return_value=mock.Mock(returncode=0, stdout=b"")) as run:
            control._tmux(origin, ("load-buffer", "-b", "fixture", "-"), data=b"literal")
            control._tmux(origin, ("capture-pane", "-p"))
        write, read = run.call_args_list
        self.assertEqual(write.args[0], ["/podman", "--remote=false", "exec", "-i", "box",
                                        *sessions.tmux_argv("load-buffer", "-b", "fixture", "-")])
        self.assertEqual(write.kwargs["input"], b"literal")
        self.assertEqual(read.args[0], ["/podman", "--remote=false", "exec", "box",
                                       *sessions.tmux_argv("capture-pane", "-p")])
        self.assertIsNone(read.kwargs["input"])

    def test_inherited_and_mismatched_events_remain_targetless(self):
        """A notification from a nested or different CLI never grants parent input."""
        token = "a" * 64
        self.service.registrations[token] = self.one
        self.bot.selected = self.two
        self.completion()
        with TemporaryDirectory() as tmp, notify_service._listener(
            Path(tmp) / "events", socket.SOCK_STREAM,
        ) as listener:
            worker = Thread(target=self.service.receive_events, args=(listener,), daemon=True)
            worker.start()
            try:
                for key, agent in [(token + notify_service.INHERITED_ROUTE_SUFFIX, "claude"), (token, "codex")]:
                    route = {notify_service.ROUTE_ENV: key, notify_service.SOCKET_ENV: listener.getsockname()}
                    notify_service.submit(route, agent, "started", "")
                    self.assertTrue(self.service.deliveries.empty())
                    notify_service.submit(route, agent, "finished", "reply")
                    job = self.service.deliveries.get(timeout=2)
                    self.assertEqual(job[0].origin.target, "")
                    self.service.deliveries.task_done()
            finally:
                self.service.stopped.set()
                worker.join(2)
        self.assertEqual(self.one.generation, 1)
        self.assertIs(self.one.turn, notify_service.Turn.WAITING)
        with mock.patch.object(control, "send_text") as send:
            self.handle("never use the selected pane", reply=88)
            send.assert_not_called()

    def test_reply_ids_record_rich_parts_and_plain_fallback(self):
        """The Bot API IDs are recorded per successful part, even when rich delivery stops early."""
        receipt = mock.Mock()
        with (mock.patch.object(notify, "split_rich_markdown", return_value=["a", "b", "c", "d"]),
              mock.patch.object(notify, "bot_request", side_effect=[
                  {"ok": True, "result": {"message_id": 11}}, {"ok": True, "result": {"message_id": 12}},
                  None, {"ok": True, "result": {"message_id": 13}},
              ]) as request):
            notify.deliver_event(self.one.origin, "Claude", "finished", "report", ("fake", "-101"),
                                 receipt=receipt)
        self.assertEqual(receipt.call_args_list, [mock.call(11), mock.call(12), mock.call(13)])
        self.assertEqual(request.call_args.args[1], "sendMessage")
        for call in request.call_args_list:
            self.assertEqual(call.args[2]["reply_markup"], {
                "inline_keyboard": [[{"text": "Screen", "callback_data": "screen"}]],
            })

    def test_multipart_notice_keeps_its_origin_when_turn_changes_in_flight(self):
        """Every returned part ID can show the pane, including IDs returned after turnover."""
        self.bot.selected = self.two
        screen = self.screen()
        self.advance("finished")
        generation = self.one.generation
        ids = iter((11, 12, 13))

        def deliver_part(_token, _method, _body, **_kwargs):
            message_id = next(ids)
            if message_id == 12:
                self.advance("finished")
            return {"result": {"message_id": message_id}}

        self.service.deliveries.put((self.one, "claude", "finished", "report", "", generation, None))
        self.service.deliveries.put(None)
        with (mock.patch.object(control, "pane_fields", return_value=screen.fields),
              mock.patch.object(notify, "split_rich_markdown", return_value=["a", "b", "c"]),
              mock.patch.object(notify, "bot_request", side_effect=deliver_part)):
            self.service.send_events()

        with mock.patch.object(control, "capture", return_value=(screen, b"current origin")) as capture:
            for message_id in (11, 12, 13):
                self.handle("/screen", reply=message_id)
                self.assertIn("Input is unavailable", self.assert_photo(b"current origin"))
                self.handle("stale text", reply=message_id)
                self.assertIn("reply target expired", self.api.call_args.args[2]["text"])
            self.assertEqual(capture.call_args_list, [mock.call(self.one)] * 3)
        self.assertIs(self.one.turn, notify_service.Turn.WAITING)
        self.assertIs(self.bot.selected, self.two)

    def test_prompt_turnover_and_native_decisions(self):
        """Only the still pending Claude hook receives a decision or question answer."""
        for kind, response, expected in [("native-permission", "/deny", "deny"), ("native-input", "answer", "answer")]:
            with self.subTest(kind=kind), ExitStack() as stack:
                hook, peer = socket.socketpair()
                stack.enter_context(hook)
                stack.enter_context(peer)
                hook.settimeout(1)
                peer.settimeout(0.5)
                prompt = notify_service.Prompt(peer, kind, time.monotonic() + 20)
                self.one.prompt = prompt
                self.receipt(self.one, 61, prompt=prompt)
                self.one.generation += 1
                self.receipt(self.one, 62, prompt=prompt)
                with (mock.patch.object(control, "pane_fields", return_value={"live": "1"}),
                      mock.patch.object(control, "capture", return_value=(self.screen(), b"current prompt"))):
                    self.handle("/screen", reply=61)
                    self.assert_photo(b"current prompt")
                    for message_id in (61, 71):
                        self.handle(response, reply=message_id)
                        self.assertIn("reply target expired", self.api.call_args.args[2]["text"])
                    self.handle(response, reply=62)
                    self.handle(response, reply=62)
                self.assertEqual(json.loads(hook.recv(1024)), expected)
                self.assertEqual(hook.recv(1), b"")

    def test_reserved_prefixes_never_answer_a_native_question(self):
        """`!` and padded `/` replies stay commands; submitting them would consume Claude's request."""
        hook, peer = socket.socketpair()
        with hook, peer:
            peer.settimeout(0.5)
            prompt = notify_service.Prompt(peer, "native-input", time.monotonic() + 20)
            self.one.prompt = prompt
            self.receipt(self.one, 61, prompt=prompt)
            with mock.patch.object(control, "pane_fields", return_value={"live": "1"}):
                for value in ("!help", "  /deny"):
                    self.handle(value, reply=61)
                    self.assertIn("text answer", self.api.call_args.args[2]["text"])
            self.assertIs(self.one.prompt, prompt)
            hook.setblocking(False)
            with self.assertRaises(BlockingIOError):
                hook.recv(1)

    def test_codex_endpoint_activates_only_its_own_remote_grant_until_retirement(self):
        """A fallback, another CLI or a nested launch must not redirect Telegram to a different socket."""
        other = self.event_route()
        token = "b" * 64
        route = other | {notify_service.ROUTE_ENV: token}
        origin = notify_service.Origin("codex", "project", "work", target="pane", provider_remote=True)
        peer = mock.Mock()
        peer.recv.return_value = json.dumps(["register", token, asdict(origin), ["fake", "-101", 202],
                                             None, "", ""]).encode()
        self.service.handle_control(peer, None)
        entry = self.service.registrations[token]
        endpoint = "/tmp/ab-rc-test/server.sock"
        for grant, agent, path in (
            (other, "codex", endpoint),
            (route, "claude", endpoint),
            (notify_service.route_environment(route, inherited=True), "codex", endpoint),
            (route | {notify_service.ROUTE_ENV: "c" * 64}, "codex", endpoint),
            (route, "codex", "relative.sock"),
            (route, "codex", "/" + "x" * 108),
            (route, "codex", "/invalid\0socket"),
        ):
            notify_service.submit(grant, agent, notify_service.CODEX_ENDPOINT, path)
        self.assertFalse(self.one.codex_endpoint)
        self.assertFalse(entry.codex_endpoint)
        self.assertNotIn(entry, self.bot.entries())
        notify_service.submit(route, "codex", notify_service.CODEX_ENDPOINT, endpoint)
        notify_service.submit(route, "codex", notify_service.CODEX_ENDPOINT, "/tmp/replacement")
        self.assertIn(entry, self.bot.entries())
        self.assertEqual(entry.codex_endpoint, endpoint)
        self.assertEqual(entry.generation, 0)
        self.assertTrue(self.service.deliveries.empty())
        with self.service.lock:
            self.service._drop_registration(token)
        self.assertFalse(entry.codex_endpoint)
        self.assertNotIn(entry, self.bot.entries())

    def test_codex_endpoint_cannot_redirect_local_input_or_enable_outbound_only_control(self):
        """Only a remote launch with the host's control opt-in can expose a private turn target."""
        route = self.event_route()
        self.one.origin = replace(self.one.origin, agent="codex")
        notify_service.submit(route, "codex", notify_service.CODEX_ENDPOINT, "/tmp/local.sock")
        self.assertFalse(self.one.codex_endpoint)
        self.assertIn(self.one, self.bot.entries())
        self.one.origin = replace(self.one.origin, provider_remote=True)
        self.one.control_marker = ""
        self.one.control_user = None
        notify_service.submit(route, "codex", notify_service.CODEX_ENDPOINT, "/tmp/private.sock")
        self.assertNotIn(self.one, self.bot.entries())

    def codex_session(self, *, container=""):
        self.one.origin = replace(self.one.origin, agent="codex", provider_remote=True, container=container,
                                  executable="/podman" if container else "/tmux")
        self.one.codex_endpoint = "/tmp/ab-rc-test/server.sock"
        self.bot.selected = self.one

    def queue_prompt(self, route, kind, detail):
        client = self.enterContext(socket.socket(socket.AF_UNIX))
        client.settimeout(2)
        client.connect(route[notify_service.SOCKET_ENV])
        client.sendall(json.dumps([route[notify_service.ROUTE_ENV], self.one.origin.agent, kind, detail]).encode()
                       + b"\n")
        self.assertEqual(client.recv(1), b"1")
        job = self.service.deliveries.get(timeout=2)
        self.service.deliveries.task_done()
        self.service.deliveries.put(job)
        return client

    def native_prompt(self, route, detail="make check", *, kind="native-permission", message_id=88, during_send=None):
        client = self.queue_prompt(route, kind, detail)
        self.service.deliveries.put(None)
        with (mock.patch.object(control, "pane_fields", return_value=self.screen().fields),
              mock.patch.object(notify, "bot_request", return_value={"result": {"message_id": message_id}},
                                side_effect=during_send) as api):
            self.service.send_events()
        return client, api.call_args.args[2] if api.called else None

    def test_codex_permissions_require_the_sessions_own_private_endpoint(self):
        """A grant for local input, an inherited route or another agent must never authorize an approval."""
        route = self.event_route()
        self.bot.connected = True
        self.one.origin = replace(self.one.origin, agent="codex", provider_remote=True)

        def refused(grant, agent, kind):
            with socket.socket(socket.AF_UNIX) as client:
                client.settimeout(2)
                client.connect(grant[notify_service.SOCKET_ENV])
                client.sendall(json.dumps([grant[notify_service.ROUTE_ENV], agent, kind, "check"]).encode() + b"\n")
                self.assertEqual(client.recv(1), b"")
                self.assertTrue(self.service.deliveries.empty())
                self.assertIs(self.one.turn, notify_service.Turn.UNKNOWN)

        refused(route, "codex", "native-permission")
        notify_service.submit(route, "codex", notify_service.CODEX_ENDPOINT, "/tmp/ab-rc-test/server.sock")
        refused(notify_service.route_environment(route, inherited=True), "codex", "native-permission")
        refused(route, "claude", "native-permission")
        refused(route, "codex", "native-input")
        self.bot.selected = self.one
        self.advance("started")
        with mock.patch.object(control, "_codex_turn", return_value="busy"):
            self.handle("queued before approval")
        self.assertIsNotNone(self.one.queued)
        client, notice = self.native_prompt(route)
        self.assertIn("Codex", notice["text"])
        self.assertNotIn("Claude", notice["text"])
        self.assertIn("make check", notice["text"])
        self.assertEqual(notice["reply_markup"], notify.inline_keyboard(("Screen", "screen"), ("Allow", "allow"),
                                                                        ("Deny", "deny")))
        self.assertIsNone(self.one.queued)
        self.assertIs(self.one.turn, notify_service.Turn.DIALOG)
        with mock.patch.object(control, "pane_fields", return_value=self.screen().fields):
            self.handle("/allow", reply=88)
        self.assertEqual(json.loads(client.recv(1024)), "allow")
        self.assertIs(self.one.turn, notify_service.Turn.BUSY)
        self.assertIn("sent to Codex", self.requests("sendMessage")[-1]["text"])
        self.drain()
        self.assertIn(control.DIALOG, self.requests("editMessageText")[-1]["text"])

    def test_offline_codex_permission_still_notifies_without_decision_buttons(self):
        """While polling reconnects, the user must know to answer in the terminal or app without a live grant."""
        self.codex_session()
        route = self.event_route()
        self.bot.connected = False
        detail = {"detail": "make check", "action": "allow"}
        self.assertIsNone(notify_service.submit_prompt(route, "native-permission", detail, agent="codex"))
        self.assertIs(self.one.turn, notify_service.Turn.DIALOG)
        self.assertIsNone(self.one.prompt)
        self.bot.connected = True
        self.service.deliveries.put(None)
        with mock.patch.object(notify, "bot_request", return_value={"result": {"message_id": 88}}) as api:
            self.service.send_events()
        api.assert_called_once()
        notice = api.call_args.args[2]
        self.assertIn("Permission required", notice["text"])
        self.assertIn("terminal or the ChatGPT app", notice["text"])
        self.assertEqual(notice["reply_markup"], notify.inline_keyboard(("Screen", "screen")))

    def test_codex_offers_only_available_decisions(self):
        """A forged button or typed reply cannot turn a decline-only prompt into an approval."""
        self.codex_session()
        route = self.event_route()
        self.bot.connected = True
        for offered, missing, action in (("allow", "deny", "decline"), ("deny", "allow", "approve")):
            with self.subTest(offered=offered):
                client, notice = self.native_prompt(route, {"detail": "make check", "action": offered})
                self.assertEqual(notice["reply_markup"], notify.inline_keyboard(
                    ("Screen", "screen"), (offered.title(), offered)))
                self.assertNotIn("/" + missing, notice["text"])
                with mock.patch.object(control, "pane_fields", return_value=self.screen().fields):
                    self.press(missing, 88)
                    self.handle("/" + missing, reply=88)
                    self.assertEqual(self.requests("sendMessage")[-1]["text"],
                                     f"Codex offers only {offered.title()} here. Use Codex to {action}.")
                    self.assertIs(self.one.turn, notify_service.Turn.DIALOG)
                    self.press(offered, 88)
                self.assertEqual(json.loads(client.recv(1024)), offered)

    def test_codex_local_answer_retires_buttons_and_resumes_queueing(self):
        """A terminal answer can race the Telegram upload but must leave no actionable permission behind."""
        self.codex_session()
        route = self.event_route()
        self.bot.connected = True

        def resolve(*args, **kwargs):
            notify_service.submit(route, "codex", "resumed", "")
            return {"result": {"message_id": 88}}

        for during_send, stopped in ((None, False), (resolve, False), (None, True)):
            with self.subTest(in_flight=bool(during_send), stopped=stopped):
                self.api.reset_mock()
                self.advance("started")
                client, _ = self.native_prompt(route, during_send=during_send)
                if stopped:
                    notify_service.submit(route, "codex", "finished", "")
                if not during_send:
                    resolve()
                self.assertEqual(client.recv(1), b"")
                self.assertIsNone(self.one.prompt)
                expected = notify_service.Turn.WAITING if stopped else notify_service.Turn.BUSY
                self.assertIs(self.one.turn, expected)
                self.drain()
                edit, = self.requests("editMessageText")
                self.assertEqual(edit["message_id"], 88)
                self.assertIn("Approval closed here", edit["text"])
                self.assertEqual(edit["reply_markup"], notify.inline_keyboard(("Screen", "screen")))
                self.press("allow", 88)
                self.assertIn("expired", self.requests("sendMessage")[-1]["text"])
                if stopped:
                    continue
                with mock.patch.object(control, "_codex_turn", return_value="busy"):
                    self.handle("follow-up")
                self.assertIsNotNone(self.one.queued)
                self.press("cancel", 71)
                self.drain()

    def test_codex_screen_reply_uses_host_or_box_launcher_with_stdin_only(self):
        """A private turn bypasses the composer and paste limits even when the visible pane is attached."""
        value = '  $(literal) & π\nsecond line  '
        for container, attached in (("", "0"), ("box-id", "1")):
            with self.subTest(container=container):
                self.api.reset_mock()
                self.codex_session(container=container)
                self.completion()
                screen = self.screen(session_attached=attached, bracket_paste_flag="")
                with mock.patch.object(control, "capture", return_value=(screen, b"draft")) as capture:
                    self.handle("/screen")
                    self.assertEqual(self.assert_photo(b"draft", screen), "Reply with text for this session.")
                    with mock.patch.object(control.subprocess, "run",
                                           return_value=mock.Mock(returncode=0, stdout=b"sent\n")) as run:
                        self.handle(value, reply=71)
                    capture.assert_called_once_with(self.one)
                prefix = ["/podman", "--remote=false", "exec", "-i", container] if container else []
                run.assert_called_once()
                self.assertEqual(run.call_args.args[0], [*prefix, *runtime.helper(bool(container)),
                                                         "notify", "codex-turn", self.one.codex_endpoint])
                self.assertEqual(run.call_args.kwargs["input"], value.encode())
                self.assertEqual(self.reactions(), [(self.message_id, "👀"), (self.message_id, "👍")])
                self.assertIs(self.one.turn, notify_service.Turn.BUSY)
                self.assertIsNone(self.one.queued)

    def test_codex_hooks_queue_cancel_and_flush_once_at_stop(self):
        """Only the surviving message may start a turn, even with duplicate Stop events."""
        self.codex_session()
        route = self.event_route()

        def hook(event):
            notify.notify_codex(json.dumps({"hook_event_name": event,
                                            "transcript_path": route[notify_service.SOCKET_ENV] + ".jsonl"}))

        replies = [mock.Mock(returncode=0, stdout=word) for word in (b"busy", b"busy tui", b"sent")]
        with (mock.patch.dict(os.environ, route, clear=True),
              mock.patch.object(control, "capture") as capture,
              mock.patch.object(control.subprocess, "run", side_effect=replies) as send):
            hook("UserPromptSubmit")
            self.handle("cancel me")
            self.assertEqual(self.requests("editMessageText")[-1]["reply_markup"],
                             notify.inline_keyboard(("Cancel", "cancel")))
            self.press("cancel", 71)
            hook("Stop")
            self.drain()
            send.assert_called_once()
            self.assertEqual(send.call_args.kwargs["input"], b"cancel me")
            self.assertIn("Cancelled", self.requests("editMessageText")[-1]["text"])
            hook("UserPromptSubmit")
            self.handle("follow-up")
            self.assertIsNotNone(self.one.queued)
            hook("Stop")
            hook("Stop")
            self.drain()
            self.assertEqual([call.kwargs["input"] for call in send.call_args_list],
                             [b"cancel me", b"follow-up", b"follow-up"])
            self.assertEqual(send.call_args.args[0][-3:], [self.one.codex_endpoint, "--thread", "tui"])
            capture.assert_not_called()
        self.assertEqual(self.reactions(), [(101, "👀"), (101, "👎"), (103, "👀"), (103, "👍")])
        self.assertEqual(self.requests("editMessageText")[-1]["text"], "Delivered.")

    def test_codex_refusals_never_fall_through_to_the_pane(self):
        """A refused private turn must leave both the terminal editor and the queue untouched."""
        self.codex_session()
        self.completion()
        for output, reason in ((b"dialog", control.DIALOG), (b"unavailable", control.UNAVAILABLE)):
            with (self.subTest(output=output),
                  mock.patch.object(control.subprocess, "run", return_value=mock.Mock(
                      returncode=0, stdout=output)) as run,
                  mock.patch.object(control, "_tmux") as tmux):
                self.handle("refuse this")
                self.drain()
                run.assert_called_once()
                tmux.assert_not_called()
                self.assertIn(reason, self.requests("editMessageText")[-1]["text"])
                self.assertEqual(self.reactions()[-1], (self.message_id, "👎"))
                self.assertIs(self.one.turn, notify_service.Turn.WAITING)
                self.assertIsNone(self.one.queued)

    def test_codex_busy_race_preserves_cancel_and_fast_stop(self):
        """Hooks can arrive while the command is running and its reply must not rewind them."""
        self.codex_session()
        self.completion()

        outcomes = iter(("busy", "sent"))

        def deliver(*_args):
            result = next(outcomes)
            self.advance("started")
            if result == "sent":
                self.advance("finished")
            return result

        with mock.patch.object(control, "_codex_turn", side_effect=deliver) as send:
            self.handle("next")
            edit, = self.requests("editMessageText")
            self.assertEqual(edit["reply_markup"], notify.inline_keyboard(("Cancel", "cancel")))
            self.assertIsNotNone(self.one.queued)
            self.advance("finished")
            self.drain()
        self.assertEqual(send.call_count, 2)
        self.assertIs(self.one.turn, notify_service.Turn.WAITING)
        self.assertIsNone(self.one.queued)
        self.assertEqual(self.reactions(), [(101, "👀"), (101, "👍")])

    def test_codex_text_sent_just_after_stop_waits_for_the_thread_to_settle(self):
        """Codex can report active briefly after Stop; with no later Stop the text must still go out once."""
        self.codex_session()
        self.completion()
        with mock.patch.object(control, "_codex_turn", side_effect=["busy", "busy", "sent"]) as send:
            self.handle("follow-up")
            self.assertIsNotNone(self.one.queued)
            self.drain()
        self.assertEqual(send.call_count, 3)
        self.assertIsNone(self.one.queued)
        self.assertEqual(self.reactions(), [(101, "👀"), (101, "👍")])

    def test_codex_recheck_delayed_past_its_deadline_still_probes_once(self):
        """No later Stop may follow; a busy worker must not strand text that Codex would now accept."""
        self.codex_session()
        self.completion()
        with (mock.patch.object(control, "CODEX_RECHECK", 0),
              mock.patch.object(control, "_codex_turn", side_effect=["busy", "sent"]) as send):
            self.handle("follow-up")
            self.drain()
        self.assertEqual(send.call_count, 2)
        self.assertIsNone(self.one.queued)
        self.assertEqual(self.reactions(), [(101, "👀"), (101, "👍")])

    def test_codex_cancel_during_a_probe_is_not_lost_to_a_busy_answer(self):
        """A tap on Cancel while the server is being asked must win unless the turn already started."""
        self.codex_session()
        self.advance("started")
        with mock.patch.object(control, "_codex_turn", return_value="busy") as send:
            self.handle("old")
            message_id = self.one.queued.message_id
            self.assertTrue(message_id)

            def cancel_while_probing(*_args):
                self.press("cancel", message_id)
                return "busy"

            send.side_effect = cancel_while_probing
            self.advance("finished")
            self.drain()
        self.assertIsNone(self.one.queued)
        self.assertNotIn("This queued message is no longer available.",
                         [body["text"] for body in self.requests("sendMessage")])
        self.assertEqual(self.reactions(), [(101, "👀"), (101, "👎")])

    def test_codex_stop_during_a_busy_probe_keeps_the_text_for_a_recheck(self):
        """A Stop that lands while Codex still answers active must not discard the queued text."""
        self.codex_session()
        self.advance("started")

        answers = iter(("busy", "sent"))

        def stop_during_the_first_probe(*_args):
            if send.call_count == 2:
                self.advance("finished")
            return next(answers)

        with mock.patch.object(control, "_codex_turn", return_value="busy") as send:
            self.handle("follow-up")
            self.assertIsNotNone(self.one.queued)
            send.side_effect = stop_during_the_first_probe
            self.advance("finished")
            self.drain()
        self.assertEqual(send.call_count, 3)
        self.assertIsNone(self.one.queued)
        self.assertEqual(self.reactions(), [(101, "👀"), (101, "👍")])

    def test_codex_stop_during_the_first_probe_still_offers_cancel(self):
        """Text kept for a post-Stop recheck can wait; it must stay withdrawable while it does."""
        self.codex_session()
        self.completion()

        def stop_while_probing(*_args):
            self.advance("finished")
            return "busy"

        with mock.patch.object(control, "_codex_turn", side_effect=stop_while_probing):
            self.handle("follow-up")
        self.assertIsNotNone(self.one.queued)
        self.assertEqual(self.requests("editMessageText")[-1]["reply_markup"],
                         control.inline_keyboard(("Cancel", "cancel")))

    def test_codex_turn_started_and_finished_during_a_probe_supersedes_the_text(self):
        """Only a lone Stop during the probe may keep text; a whole newer turn makes it stale."""
        self.codex_session()
        self.completion()

        def local_turn_while_probing(*_args):
            self.advance("started")
            self.advance("finished")
            return "busy"

        with mock.patch.object(control, "_codex_turn", side_effect=local_turn_while_probing):
            self.handle("old")
            self.drain()
        self.assertIsNone(self.one.queued)
        self.assertEqual(self.reactions(), [(101, "👀"), (101, "👎")])

    def test_codex_new_local_turn_during_stop_delivery_discards_the_old_text(self):
        """A busy reply after a new local turn must never resurrect the previous turn's queue."""
        self.codex_session()
        self.advance("started")

        def deliver(*_args):
            self.advance("started")
            return "busy"

        with mock.patch.object(control, "_codex_turn", return_value="busy") as send:
            self.handle("old")
            self.assertIsNotNone(self.one.queued)
            send.side_effect = deliver
            self.advance("finished")
            self.drain()
            self.assertIsNone(self.one.queued)
            self.advance("finished")
            self.drain()
        self.assertEqual(send.call_count, 2)
        self.assertEqual(self.reactions(), [(101, "👀"), (101, "👎")])
        self.assertIn("A newer local turn started.", self.requests("editMessageText")[-1]["text"])

    def test_codex_workspace_exec_failure_leaves_delivery_unconfirmed_without_retry(self):
        """Podman can return 125 after turn/start, so a failed exec cannot prove non-delivery."""
        self.codex_session(container="box-id")
        self.completion()
        with mock.patch.object(control.subprocess, "run", return_value=mock.Mock(returncode=125, stdout=b"")) as run:
            self.handle("once")
            self.advance("finished")
            self.drain()
        run.assert_called_once()
        self.assertEqual(run.call_args.args[0][:5], ["/podman", "--remote=false", "exec", "-i", "box-id"])
        self.assertEqual(self.requests("editMessageText")[-1]["text"], control.UNCONFIRMED)
        self.assertIsNone(self.one.queued)

    def test_codex_new_text_rechecks_the_server_after_an_unconfirmed_turn_without_stop(self):
        """A lost reply must neither block later text on a missing Stop nor retry the original message."""
        self.codex_session()
        self.completion()
        with mock.patch.object(control, "_codex_turn", side_effect=[None, "sent", "busy", "sent"]) as send:
            self.handle("uncertain")
            self.assertEqual(self.requests("editMessageText")[-1]["text"], control.UNCONFIRMED)
            self.handle("fresh")
            self.assertEqual(self.requests("editMessageText")[-1]["text"], "Delivered.")
            self.handle("later")
            self.assertEqual(self.one.queued.value, "later")
            self.assertEqual(self.requests("editMessageText")[-1]["reply_markup"],
                             notify.inline_keyboard(("Cancel", "cancel")))
            self.advance("finished")
            self.drain()
        self.assertEqual([call.args[2].value for call in send.call_args_list], ["uncertain", "fresh", "later", "later"])
        self.assertIsNone(self.one.queued)
        self.assertEqual(self.reactions()[-1], (103, "👍"))

    def test_codex_command_timeout_does_not_retry_or_claim_non_delivery(self):
        """The box command may already have submitted the text when Podman stops answering."""
        self.codex_session(container="box-id")
        self.advance("started")
        with mock.patch.object(control.subprocess, "run", side_effect=subprocess.TimeoutExpired("podman", 5)) as run:
            self.handle("once")
            self.drain()
            self.assertIs(self.one.turn, notify_service.Turn.BUSY)
            self.advance("finished")
            self.drain()
            run.assert_called_once()
        edit, = self.requests("editMessageText")
        self.assertIn("unconfirmed", edit["text"])
        self.assertNotIn("Not delivered", edit["text"])

    def test_provider_remote_sessions_keep_screens_and_native_decisions_without_text(self):
        """A phone turn may have no terminal activity for the completion guard to detect."""
        self.one.origin = replace(self.one.origin, provider_remote=True)
        self.bot.connected = True
        screen = self.screen()
        with (mock.patch.object(control, "pane_fields", return_value=screen.fields) as fields,
              mock.patch.object(control, "capture", return_value=(screen, b"visible")),
              mock.patch.object(control, "send_text") as send):
            self.service.notice_receipt(self.one, "finished", 0, None)(11)
            fields.assert_not_called()
            self.assertIs(self.one.turn, notify_service.Turn.UNKNOWN)
            self.handle("/select " + self.one.control_marker[:12])
            self.assertIs(self.bot.selected, self.one)
            self.handle("/screen", reply=11)
            self.assertEqual(self.assert_photo(b"visible"), html.escape(control.PROVIDER_REMOTE))
            for target in (11, 71):
                self.handle("text", reply=target)
                self.assertEqual(self.api.call_args.args[2]["text"], control.PROVIDER_REMOTE)
            send.assert_not_called()

            hook, peer = socket.socketpair()
            with hook, peer:
                hook.settimeout(1)
                prompt = notify_service.Prompt(peer, "native-permission", time.monotonic() + 20)
                self.one.prompt = prompt
                self.service.notice_receipt(self.one, prompt.kind, 0, prompt)(12)
                self.handle("/allow", reply=12)
                self.assertEqual(json.loads(hook.recv(1024)), "allow")

    def test_sender_downgrades_delayed_native_notices_and_releases_unroutable_hooks(self):
        """Only a saved reply target lets a native hook keep waiting for Telegram."""
        self.bot.connected = True
        permission_reply = "Reply /allow or /deny"
        for case, kind, expected in (
            ("expired", "native-permission", "Permission required in the terminal"),
            ("expired", "native-question", "question in the terminal"),
            ("canceled", "native-input", "Waiting for input in the terminal"),
            ("turnover", "native-permission", "Permission required in the terminal"),
            ("unavailable pane", "native-input", "Waiting for input in the terminal"),
            ("no hook", "native-permission", "Permission required in the terminal"),
            ("delivery failed", "native-permission", permission_reply),
            ("missing message ID", "native-permission", permission_reply),
            ("receipt rejected", "native-permission", permission_reply),
            ("expires in flight", "native-permission", permission_reply),
            ("pending", "native-permission", permission_reply),
        ):
            with self.subTest(case=case):
                self.bot.receipts.clear()
                hook, peer = socket.socketpair()
                with hook, peer, ExitStack() as stack:
                    hook.settimeout(1)
                    now = time.monotonic()
                    deadline = now - 1 if case == "expired" else now + 20
                    prompt = None if case == "no hook" else notify_service.Prompt(peer, kind, deadline)
                    self.one.prompt = prompt
                    generation = self.one.generation
                    self.service.deliveries.put((self.one, "claude", kind, "detail", "",
                                                 generation, prompt))
                    self.service.deliveries.put(None)
                    if case == "canceled":
                        hook.close()
                    replacement = None
                    if case == "turnover":
                        replacement = mock.Mock(spec=notify_service.Prompt)
                        self.one.prompt = replacement
                        self.one.generation += 1

                    def send_notice(*_args, **_kwargs):
                        if case == "delivery failed":
                            return None
                        if case == "missing message ID":
                            return {"result": {}}
                        if case == "receipt rejected":
                            stack.enter_context(mock.patch.object(self.two, "control_user", 203))
                        if case == "expires in flight":
                            prompt.deadline = now - 1
                        return {"result": {"message_id": 88}}

                    fields = None if case == "unavailable pane" else self.screen().fields
                    with (mock.patch.object(control, "pane_fields", return_value=fields),
                          mock.patch.object(notify, "bot_request", side_effect=send_notice) as api):
                        self.service.send_events()
                        api.assert_called_once()
                        self.assertIn(expected, api.call_args.args[2]["text"])
                        if case == "expired":
                            self.assertEqual(api.call_args.args[2]["reply_markup"], notify.inline_keyboard(("Screen", "screen")))
                        receipt = self.bot.receipts.get(88)
                        if case == "pending":
                            self.assertIs(receipt.prompt, prompt)
                            self.assertIs(self.one.prompt, prompt)
                            self.handle("/allow", reply=88)
                            self.assertEqual(json.loads(hook.recv(1024)), "allow")
                        else:
                            if case in {"delivery failed", "missing message ID", "receipt rejected"}:
                                self.assertIsNone(receipt)
                            else:
                                self.assertIsNone(receipt.prompt)
                                with mock.patch.object(control, "capture", return_value=(self.screen(), b"origin pane")):
                                    self.handle("/screen", reply=88)
                                self.assert_photo(b"origin pane")
                            self.assertIs(self.one.prompt, replacement)
                            if prompt is not None and case not in {"canceled", "turnover"}:
                                self.assertEqual(hook.recv(1), b"")
                    if replacement is not None:
                        replacement.finish.assert_not_called()

    def test_permission_buttons_decide_only_their_own_request_once(self):
        """A stale button, another user or a forged action cannot decide a live permission."""
        self.bot.connected = True
        self.receipt(self.two, 87)
        for message_id, decision in enumerate(("allow", "deny"), 88):
            hook, peer = socket.socketpair()
            with self.subTest(decision=decision), hook, peer:
                hook.settimeout(1)
                now = time.monotonic()
                prompt = notify_service.Prompt(peer, "native-permission", now + 20)
                self.one.prompt = prompt
                generation = self.one.generation
                self.service.deliveries.put((self.one, "claude", prompt.kind, "detail", "",
                                             generation, prompt))
                self.service.deliveries.put(None)
                with (mock.patch.object(control, "pane_fields", return_value=self.screen().fields) as probe,
                      mock.patch.object(notify, "bot_request", return_value={"result": {"message_id": message_id}}) as api):
                    self.service.send_events()
                    keyboard = api.call_args.args[2]["reply_markup"]["inline_keyboard"]
                    buttons = {row[0]["text"]: row[0]["callback_data"] for row in keyboard}
                    self.assertEqual(set(buttons), {"Screen", "Allow", "Deny"})
                    action = buttons[decision.title()]
                    probe.reset_mock()
                    self.api.reset_mock()
                    self.press(action, message_id, user=203)
                    self.press(action, message_id, chat=-102)
                    self.api.assert_not_called()
                    self.press(action, message_id - 1)
                    self.assertIn("expired", self.api.call_args.args[2]["text"])
                    self.press("choice:0", message_id)
                    probe.assert_not_called()
                    self.assertIs(self.one.prompt, prompt)
                    self.press(action, message_id)
                    self.assertIn("sent to Claude", self.api.call_args.args[2]["text"])
                    self.press(action, message_id)
                    self.assertIn("expired", self.api.call_args.args[2]["text"])
                    probe.assert_called_once_with(self.one)
                    self.assertEqual(json.loads(hook.recv(1024)), decision)
                    self.assertEqual(hook.recv(1), b"")
                    self.assertEqual(self.one.generation, generation + 1)

    def reap_once(self):
        with (mock.patch.object(self.service.stopped, "wait", side_effect=[False, True]),
              mock.patch.object(notify_service, "_target_live", return_value=notify_service.TargetState.LIVE)):
            self.service.retire_closed()

    def expire_hook(self, client):
        # A stale open socket must not mask a lost receipt.
        self.one.prompt.deadline = time.monotonic() - 1
        self.reap_once()
        self.assertEqual(client.recv(1), b"")

    def test_question_reply_returns_only_a_unique_complete_label_to_the_live_hook(self):
        """A reply selects the original spelling. Prefixes and case collisions cannot choose for the user."""
        self.bot.connected = True
        route = self.event_route()
        client, _ = self.native_prompt(route, QUESTION, kind="native-question")
        with (mock.patch.object(control, "pane_fields", return_value=self.screen().fields),
              mock.patch.object(control, "capture") as capture):
            self.handle("blu", reply=88)
            self.assertIn("Tap an option", self.requests("sendMessage")[-1]["text"])
            self.handle("  bLUE\n", reply=88)
            self.assertEqual(json.loads(client.recv(1024)), "Blue")
            ambiguous = QUESTION | {"options": [{"label": "Tea"}, {"label": "TEA"}]}
            client, _ = self.native_prompt(route, ambiguous, kind="native-question")
            self.handle("tea", reply=88)
            self.assertIn("Tap an option", self.requests("sendMessage")[-1]["text"])
            self.press("choice:0", 88)
            self.assertEqual(json.loads(client.recv(1024)), "Tea")
            capture.assert_not_called()

    def test_literal_question_reply_wins_over_a_case_insensitive_collision(self):
        """Distinct spellings are unambiguous only when the reply preserves the label's case."""
        self.bot.connected = True
        route = self.event_route()
        question = QUESTION | {"options": [{"label": "Tea"}, {"label": "TEA"}]}
        with mock.patch.object(control, "pane_fields", return_value=self.screen().fields):
            for label in ("Tea", "TEA"):
                with self.subTest(label=label):
                    client, _ = self.native_prompt(route, question, kind="native-question")
                    self.handle("tea", reply=88)
                    self.assertIn("Tap an option", self.requests("sendMessage")[-1]["text"])
                    self.handle(f"  {label} ", reply=88)
                    self.assertEqual(json.loads(client.recv(1024)), label)

    def test_expired_question_uses_the_original_menu_once_for_a_button_or_label(self):
        """A timeout changes the delivery path without changing the answer or the target."""
        self.bot.connected = True
        self.bot.selected = self.two
        route = self.event_route()
        for reply, digit in ((None, "2"), (" red ", "1")):
            with self.subTest(reply=reply):
                client, _ = self.native_prompt(route, QUESTION, kind="native-question")
                self.expire_hook(client)
                with (mock.patch.object(control, "capture", return_value=(self.screen(), QUESTION_MENU)),
                      mock.patch.object(control, "_tmux", return_value=b"sent\n") as tmux):
                    if reply:
                        self.handle(reply, reply=88)
                    else:
                        self.press("choice:1", 88)
                    self.assertIn("sent to Claude", self.requests("sendMessage")[-1]["text"])
                    self.press("choice:1", 88)
                tmux.assert_called_once()
                origin, command = tmux.call_args.args
                self.assertIs(origin, self.one.origin)
                self.assertEqual(command[0], "if-shell")
                self.assertEqual(command[-2], f"send-keys -t 0 {digit} ; display-message -p sent")
                self.assertIs(self.one.turn, notify_service.Turn.BUSY)
                self.assertIs(self.bot.selected, self.two)

    def test_expired_question_rejects_different_menu_replacement_and_turn_races(self):
        """Transcript matches, renumbered answers and a stale capture must never type into a new pane."""
        self.bot.connected = True
        route = self.event_route()
        client, _ = self.native_prompt(route, QUESTION, kind="native-question")
        self.expire_hook(client)
        screen = self.screen()
        with mock.patch.object(control, "_tmux") as tmux:
            for frame, raw in (
                (screen, QUESTION_MENU.replace(b"Which", b"Another")),
                (screen, QUESTION_MENU.replace(b"Blue", b"Blueberry")),
                (screen, QUESTION_MENU.replace(b"2.", b"3.")),
                (screen, QUESTION_MENU + b"\n" + CLAUDE_EDITOR),
                (screen, QUESTION_MENU + b"\n" + PERMISSION_MENU),
                (screen, QUESTION_MENU + b"\nPermission required"),
                (self.screen(pane_id="%2"), QUESTION_MENU),
                (self.screen(pane_in_mode="1"), QUESTION_MENU),
                (None, b""),
            ):
                with self.subTest(raw=raw, frame=frame), mock.patch.object(control, "capture", return_value=(frame, raw)):
                    self.press("choice:1", 88)
                    self.assertIn("Screen", self.requests("sendMessage")[-1]["text"])
            changed = replace(screen, digest=b"changed")
            with mock.patch.object(control, "capture", side_effect=[(screen, QUESTION_MENU), (changed, b"")]):
                self.press("choice:1", 88)
                self.assertIn("Screen", self.requests("sendMessage")[-1]["text"])

            def stop_before_commit(entry):
                self.advance("finished")
                return screen

            with (mock.patch.object(control, "capture", return_value=(screen, QUESTION_MENU)),
                  mock.patch.object(control, "read_screen", side_effect=stop_before_commit)):
                self.press("choice:1", 88)
                self.assertIn("Screen", self.requests("sendMessage")[-1]["text"])
            self.assertIs(self.one.turn, notify_service.Turn.WAITING)
            tmux.assert_not_called()

    def test_guard_refusal_allows_a_fresh_capture_but_a_lost_key_ack_consumes_the_choice(self):
        """Only explicit guard failure proves that a second tap cannot submit the same answer twice."""
        self.bot.connected = True
        route = self.event_route()
        client, _ = self.native_prompt(route, QUESTION, kind="native-question")
        self.expire_hook(client)
        with (mock.patch.object(control, "capture", return_value=(self.screen(), QUESTION_MENU)),
              mock.patch.object(control, "_tmux", side_effect=[b"changed\n", None]) as tmux):
            self.press("choice:0", 88)
            self.assertIn("Screen", self.requests("sendMessage")[-1]["text"])
            self.press("choice:0", 88)
            self.assertIn("unconfirmed", self.requests("sendMessage")[-1]["text"])
            self.press("choice:0", 88)
            self.assertIn("expired", self.requests("sendMessage")[-1]["text"])
        self.assertEqual(tmux.call_count, 2)

    def test_queued_question_cannot_regain_buttons_after_an_early_disconnect(self):
        """Slow delivery can outlast a live hook, but must never revive a cancelled one."""
        self.bot.connected = True
        route = self.event_route()
        for outcome in ("cancelled", "cancelled between checks", "timed out"):
            with self.subTest(outcome=outcome):
                if outcome == "timed out":
                    with mock.patch.object(notify_service, "PROMPT_TIMEOUT", 0.02):
                        self.assertIsNone(notify_service.submit_prompt(route, "native-question", QUESTION))
                else:
                    client = self.queue_prompt(route, "native-question", QUESTION)
                    client.close()
                with self.service.lock:
                    prompt = self.one.prompt
                if outcome == "cancelled":
                    self.reap_once()
                prompt.deadline = time.monotonic() - 1
                self.reap_once()
                self.service.deliveries.put(None)
                with (mock.patch.object(control, "pane_fields", return_value=self.screen().fields),
                      mock.patch.object(notify, "bot_request", return_value={"result": {"message_id": 88}}) as api,
                      mock.patch.object(control, "capture", return_value=(self.screen(), QUESTION_MENU)),
                      mock.patch.object(control, "_tmux", return_value=b"sent\n") as tmux):
                    self.service.send_events()
                    markup = api.call_args.args[2]["reply_markup"]
                    self.press("choice:0", 88)
                    if outcome != "timed out":
                        self.assertEqual(markup, notify.inline_keyboard(notify.SCREEN_BUTTON))
                        self.assertIn("Screen", self.requests("sendMessage")[-1]["text"])
                        tmux.assert_not_called()
                    else:
                        self.assertEqual(markup, notify.inline_keyboard(
                            notify.SCREEN_BUTTON, ("Red", "choice:0"), ("Blue", "choice:1")))
                        tmux.assert_called_once()
                        self.assertIn("send-keys -t 0 1 ", tmux.call_args.args[1][-2])

    def test_cancelled_hook_and_expired_codex_approval_never_gain_menu_access(self):
        """An early disconnect or a different agent cannot authorize a later lookalike menu."""
        self.bot.connected = True
        route = self.event_route()
        client, _ = self.native_prompt(route)
        cancelled = self.one.prompt
        client.close()
        self.reap_once()
        self.assertIsNone(self.one.prompt)
        cancelled.deadline = time.monotonic() - 1
        with (mock.patch.object(control, "capture", return_value=(self.screen(), PERMISSION_MENU)) as capture,
              mock.patch.object(control, "_tmux") as tmux):
            self.press("allow", 88)
            self.assertIn("expired", self.requests("sendMessage")[-1]["text"])
            self.codex_session()
            client, _ = self.native_prompt(route, message_id=89)
            self.expire_hook(client)
            self.press("allow", 89)
            self.assertIn("expired", self.requests("sendMessage")[-1]["text"])
            capture.assert_not_called()
            tmux.assert_not_called()

    def test_expired_permissions_use_only_the_numbered_one_time_decision(self):
        """Deny can move below a persistent grant. Neither button may authorize that grant."""
        self.bot.connected = True
        route = self.event_route()
        for action, digit in (("allow", "1"), ("deny", "3")):
            with self.subTest(action=action):
                client, _ = self.native_prompt(route, BASH_REQUEST)
                self.expire_hook(client)
                self.assertTrue(notify_service.submit(route, "claude", "permission", ""))
                self.assertTrue(self.service.deliveries.empty())
                with (mock.patch.object(control, "capture") as capture,
                      mock.patch.object(control, "_tmux", return_value=b"sent\n") as tmux):
                    for pane in (CLAUDE_EDITOR, QUESTION_MENU, PERMISSION_MENU.replace(b"1. Yes", b"1. Yes, always"),
                                 PERMISSION_MENU.replace(b"Do you want to proceed?", b"Is this useful?")):
                        capture.return_value = self.screen(), pane
                        self.press(action, 88)
                        self.assertIn("Screen", self.requests("sendMessage")[-1]["text"])
                    tmux.assert_not_called()
                    capture.return_value = self.screen(), PERMISSION_MENU
                    self.press(action, 88)
                    self.assertIn("sent to Claude", self.requests("sendMessage")[-1]["text"])
                tmux.assert_called_once()
                self.assertEqual(tmux.call_args.args[1][-2], f"send-keys -t 0 {digit} ; display-message -p sent")

    def test_expired_permission_must_identify_the_request_in_the_active_menu(self):
        """A generic companion event cannot transfer either button to another command or file."""
        self.bot.connected = True
        route = self.event_route()
        generic = PERMISSION_MENU[PERMISSION_MENU.index(b"Do you want"):]
        options = generic[generic.index(b"\n"):]
        for detail, expected, changed in (
            (BASH_REQUEST, PERMISSION_MENU, PERMISSION_MENU.replace(b"make check", b"make check && make install")),
            (BASH_REQUEST, PERMISSION_MENU, b"Bash command\n  make install\n  make check\n" + generic),
            ('"Edit"\n{"file_path": "/work/config"}', b"Do you want to make this edit to /work/config?" + options,
             b"Do you want to make this edit to /work/config.old?" + options),
            ('"Read"\n{"file_path": "/work/config"}', b"Allow Claude to read /work/config?" + options,
             b"Allow Claude to edit /work/config?" + options),
            ('"WebFetch"\n{}', b"Allow Claude to use WebFetch?" + options, b"Allow Claude to use WebSearch?" + options),
            (notify.ASK_PERMISSION + "Which colour?\nRed\nBlue", b"Allow Claude to use AskUserQuestion?" + options,
             b"Allow Claude to use Bash?" + options),
        ):
            with self.subTest(detail=detail, changed=changed):
                client, _ = self.native_prompt(route, detail)
                self.expire_hook(client)
                self.assertTrue(notify_service.submit(route, "claude", "permission", ""))
                with (mock.patch.object(control, "capture") as capture,
                      mock.patch.object(control, "_tmux", return_value=b"sent\n") as tmux):
                    for pane in (generic, changed, expected + b"\n" + changed):
                        capture.return_value = self.screen(), pane
                        self.press("allow", 88)
                        self.assertIn("Screen", self.requests("sendMessage")[-1]["text"])
                        self.handle("/deny", reply=88)
                        self.assertIn("Screen", self.requests("sendMessage")[-1]["text"])
                    tmux.assert_not_called()
                    capture.return_value = self.screen(), expected
                    self.press("allow", 88)
                    tmux.assert_called_once()
                    self.assertIn("send-keys -t 0 1 ", tmux.call_args.args[1][-2])

    def test_expired_permission_with_unshown_arguments_never_matches_by_tool_name(self):
        """A heading naming only the tool could belong to a later fetch of another URL."""
        self.bot.connected = True
        route = self.event_route()
        generic = PERMISSION_MENU[PERMISSION_MENU.index(b"Do you want"):]
        options = generic[generic.index(b"\n"):]
        client, _ = self.native_prompt(route, '"WebFetch"\n{"url": "https://a.example/"}')
        self.expire_hook(client)
        self.assertTrue(notify_service.submit(route, "claude", "permission", ""))
        with (mock.patch.object(control, "capture") as capture,
              mock.patch.object(control, "_tmux", return_value=b"sent\n") as tmux):
            capture.return_value = self.screen(), b"Allow Claude to use WebFetch?" + options
            self.press("allow", 88)
            self.assertIn("Screen", self.requests("sendMessage")[-1]["text"])
            tmux.assert_not_called()

    def test_expired_permission_matches_claudes_framed_four_option_menu(self):
        """Live Claude draws the description first, dashed rules around the command and two grant rows."""
        self.bot.connected = True
        route = self.event_route()
        rule = "╌" * 40
        live = (f"Bash command\n Run tests\n{rule}\n make check\n{rule}\nDo you want to proceed?\n"
                "❯ 1. Yes\n  2. Yes, and always allow access to /work from this project\n"
                "  3. Yes, and switch to auto mode · auto mode handles these prompts for you\n  4. No\n"
                "tab to amend · esc to cancel").encode()
        client, _ = self.native_prompt(route, BASH_REQUEST)
        self.expire_hook(client)
        with (mock.patch.object(control, "capture", return_value=(self.screen(), live)),
              mock.patch.object(control, "_tmux", return_value=b"sent\n") as tmux):
            self.handle("/deny", reply=88)
        tmux.assert_called_once()
        self.assertIn("send-keys -t 0 4 ", tmux.call_args.args[1][-2])

    def test_expired_permission_follows_wrapped_rows_but_not_a_changed_command(self):
        """A long command or description wraps in the pane; only its own spaces may vanish at a break."""
        self.bot.connected = True
        route = self.event_route()
        rule = "╌" * 40
        command = "make check TESTS='unit integration' && make lint"
        detail = '"Bash"\n' + json.dumps({"command": command, "description": "Run the unit and integration tests"})
        options = ("Do you want to proceed?\n❯ 1. Yes\n  2. Yes, and always allow access to /work from this project\n"
                   "  3. No\ntab to amend · esc to cancel")

        def pane(rows):
            return (f"Bash command\n Run the unit and\n integration tests\n{rule}\n" + "\n".join(rows)
                    + f"\n{rule}\n" + options).encode()

        wrapped = pane([" make check TESTS='unit", " integration' && make lint"])
        joined = pane([" make check TESTS='unitintegration' && make lint"])
        changed = pane([" make check TESTS='unit", " integration' && make install"])
        client, _ = self.native_prompt(route, detail)
        self.expire_hook(client)
        with (mock.patch.object(control, "capture") as capture,
              mock.patch.object(control, "_tmux", return_value=b"sent\n") as tmux):
            for refused in (changed, joined):
                capture.return_value = self.screen(), refused
                self.handle("/allow", reply=88)
                self.assertIn("Screen", self.requests("sendMessage")[-1]["text"])
            tmux.assert_not_called()
            capture.return_value = self.screen(), wrapped
            self.handle("/allow", reply=88)
        tmux.assert_called_once()
        self.assertIn("send-keys -t 0 1 ", tmux.call_args.args[1][-2])

    def test_expired_permission_never_reads_a_description_as_part_of_the_framed_command(self):
        """A description repeating the command's prefix must not complete a shorter command."""
        self.bot.connected = True
        route = self.event_route()
        rule = "╌" * 40
        detail = '"Bash"\n' + json.dumps({"command": "DRY_RUN=1 make deploy", "description": "DRY_RUN=1"})
        options = ("Do you want to proceed?\n❯ 1. Yes\n  2. No\ntab to amend · esc to cancel")
        changed = f"Bash command\n DRY_RUN=1\n{rule}\n make deploy\n{rule}\n{options}".encode()
        same = f"Bash command\n DRY_RUN=1\n{rule}\n DRY_RUN=1 make deploy\n{rule}\n{options}".encode()
        client, _ = self.native_prompt(route, detail)
        self.expire_hook(client)
        with (mock.patch.object(control, "capture") as capture,
              mock.patch.object(control, "_tmux", return_value=b"sent\n") as tmux):
            capture.return_value = self.screen(), changed
            self.handle("/allow", reply=88)
            self.assertIn("Screen", self.requests("sendMessage")[-1]["text"])
            tmux.assert_not_called()
            capture.return_value = self.screen(), same
            self.handle("/allow", reply=88)
        tmux.assert_called_once()

    def test_expired_permission_treats_a_short_row_break_as_a_changed_command(self):
        """`echo ./release.sh` fits on one row, so the same words on two rows are a new command."""
        self.bot.connected = True
        route = self.event_route()
        rule = "╌" * 40
        detail = '"Bash"\n' + json.dumps({"command": "echo ./release.sh"})
        options = "Do you want to proceed?\n❯ 1. Yes\n  2. No\ntab to amend · esc to cancel"
        split = f"Bash command\n{rule}\n echo\n ./release.sh\n{rule}\n{options}".encode()
        same = f"Bash command\n{rule}\n echo ./release.sh\n{rule}\n{options}".encode()
        client, _ = self.native_prompt(route, detail)
        self.expire_hook(client)
        wide = self.screen(pane_width="130")
        with (mock.patch.object(control, "capture") as capture,
              mock.patch.object(control, "_tmux", return_value=b"sent\n") as tmux):
            capture.return_value = wide, split
            self.handle("/allow", reply=88)
            self.assertIn("Screen", self.requests("sendMessage")[-1]["text"])
            tmux.assert_not_called()
            capture.return_value = wide, same
            self.handle("/allow", reply=88)
        tmux.assert_called_once()

    def test_expired_question_matches_a_decomposed_title_against_the_normalized_capture(self):
        """The pane capture is NFC; the hook's own spelling of the same text must still match."""
        self.bot.connected = True
        route = self.event_route()
        question = {"question": "Cafe\u0301 or tea?", "multiSelect": False,
                    "options": [{"label": "Cafe\u0301"}, {"label": "Tea"}]}
        client, _ = self.native_prompt(route, question, kind="native-question")
        self.expire_hook(client)
        menu = "Café or tea?\n❯ 1. Café\n  2. Tea\nEnter to select".encode()
        with (mock.patch.object(control, "capture", return_value=(self.screen(), menu)),
              mock.patch.object(control, "_tmux", return_value=b"sent\n") as tmux):
            self.press("choice:1", 88)
        tmux.assert_called_once()
        self.assertIn("send-keys -t 0 2 ", tmux.call_args.args[1][-2])

    def test_oversized_claude_permission_retires_the_old_buttons_before_its_companion(self):
        """An omitted tool input can share the old command, so even a matching menu is unsafe."""
        self.bot.connected = True
        route = self.event_route()
        client, _ = self.native_prompt(route, BASH_REQUEST)
        self.expire_hook(client)
        request = {"hook_event_name": "PermissionRequest", "tool_name": "Bash",
                   "tool_input": {"command": "make check", "description": "Run tests", "extra": "x" * 1000}}
        with (mock.patch.dict(os.environ, route, clear=True),
              mock.patch.object(sys, "stdin", io.StringIO(json.dumps(request))),
              mock.patch.object(sys, "stdout", io.StringIO()) as output,
              mock.patch.object(control, "capture", return_value=(self.screen(), PERMISSION_MENU)),
              mock.patch.object(control, "_tmux", return_value=b"sent\n") as tmux):
            notify.notify_claude()
            self.assertEqual(output.getvalue(), "")
            self.press("allow", 88)
            self.assertIn("Screen", self.requests("sendMessage")[-1]["text"])
            self.assertTrue(notify_service.submit(route, "claude", "permission", ""))
            self.press("allow", 88)
            self.assertIn("Screen", self.requests("sendMessage")[-1]["text"])
            tmux.assert_not_called()
        notice = self.service.deliveries.get(timeout=2)
        self.service.deliveries.task_done()
        self.assertEqual(notice[2:4], ("permission", ""))
        self.assertTrue(self.service.deliveries.empty())

    def test_question_permission_preserves_the_choice_after_allow_and_skips_a_visible_question(self):
        """AskUserQuestion can interpose a permission before the menu, or the menu can already be live."""
        self.bot.connected = True
        route = self.event_route()
        for visible in (False, True):
            with self.subTest(visible=visible):
                client, _ = self.native_prompt(route, QUESTION, kind="native-question")
                self.expire_hook(client)
                pane = QUESTION_MENU if visible else PERMISSION_MENU
                with mock.patch.object(control, "capture", return_value=(self.screen(), pane)):
                    permission, notice = self.native_prompt(route, "Allow Claude to ask?\nWhich colour?\nRed\nBlue",
                                                            message_id=89)
                if visible:
                    self.assertIsNone(notice)
                    self.assertEqual(permission.recv(1), b"")
                else:
                    self.assertIn("Which colour?\nRed\nBlue", notice["text"])
                    self.assertEqual(notice["reply_markup"], notify.inline_keyboard(
                        ("Screen", "screen"), ("Allow", "allow"), ("Deny", "deny")))
                    with mock.patch.object(control, "pane_fields", return_value=self.screen().fields):
                        self.handle("/allow", reply=89)
                    self.assertEqual(json.loads(permission.recv(1024)), "allow")
                with (mock.patch.object(control, "capture", return_value=(self.screen(), QUESTION_MENU)),
                      mock.patch.object(control, "_tmux", return_value=b"sent\n") as tmux):
                    self.press("choice:1", 88)
                tmux.assert_called_once()
                self.assertIn("send-keys -t 0 2 ", tmux.call_args.args[1][-2])

    def test_native_input_outlives_its_decision_window_for_screen_only(self):
        """An MCP text field has no numbered menu to answer after the hook expires."""
        self.bot.connected = True
        self.bot.selected = self.two
        now = time.monotonic()
        hook, peer = socket.socketpair()
        with hook, peer:
            prompt = notify_service.Prompt(peer, "native-input", now + 20)
            self.one.prompt = prompt
            with mock.patch.object(control, "pane_fields", return_value=self.screen().fields):
                self.service.notice_receipt(self.one, prompt.kind, 0, prompt)(11)

            with (mock.patch.object(control.time, "monotonic", return_value=prompt.deadline + 1),
                  mock.patch.object(control, "capture", return_value=(self.screen(), b"origin pane")) as capture,
                  mock.patch.object(control, "pane_fields") as fields):
                self.handle("text answer", reply=11)
                self.assertIn("reply target expired", self.api.call_args.args[2]["text"])
                for action in ("allow", "deny"):
                    self.press(action, 11)
                    self.assertIn("reply target expired", self.api.call_args.args[2]["text"])
                fields.assert_not_called()
                self.handle("/screen", reply=11)
                self.assertIn("Input is unavailable", self.assert_photo(b"origin pane"))
                capture.assert_called_once_with(self.one)

        self.assertIs(self.bot.selected, self.two)

    def test_local_screen_change_blocks_the_paste_commit(self):
        """Local activity after viewing a screen blocks the paste even with identical visible text."""
        screen = self.screen()
        changed = self.screen(session_activity="12")
        commit = mock.Mock()
        with (mock.patch.object(control, "_tmux", return_value=b"") as tmux,
              mock.patch.object(control, "read_screen", return_value=changed)):
            self.assertFalse(control.send_text(self.one, screen, "text", commit=commit))
        self.assertEqual([call.args[1][0] for call in tmux.call_args_list], ["load-buffer", "delete-buffer"])
        commit.assert_not_called()

    def test_question_button_returns_only_the_offered_label_to_the_waiting_hook(self):
        """A choice reaches Claude through the original receipt even when another pane is selected."""
        token = "a" * 64
        self.service.registrations[token] = self.one
        self.bot.connected = True
        self.bot.selected = self.two
        label = "Detailed <answer> & " + "é" * 60
        question = {
            "question": "Which <format>?", "header": "Format", "multiSelect": False,
            "options": [{"label": "Brief", "description": "Summary"},
                        {"label": label, "description": "Include examples"}],
        }
        tool_input = {"questions": [question], "metadata": {"source": "test"}}
        payload = {"hook_event_name": "PreToolUse", "tool_name": "AskUserQuestion", "tool_input": tool_input}
        with TemporaryDirectory() as tmp, notify_service._listener(
            Path(tmp) / "events", socket.SOCK_STREAM,
        ) as listener:
            route = {notify_service.ROUTE_ENV: token, notify_service.SOCKET_ENV: listener.getsockname()}
            worker = Thread(target=self.service.receive_events, args=(listener,), daemon=True)
            worker.start()
            with (mock.patch.dict(os.environ, route, clear=True),
                  mock.patch.object(sys, "stdin", io.StringIO(json.dumps(payload))),
                  mock.patch.object(sys, "stdout", io.StringIO()) as output,
                  mock.patch.object(control, "pane_fields", return_value=self.screen().fields) as probe,
                  mock.patch.object(notify, "bot_request", return_value={"result": {"message_id": 88}}) as api):
                hook = Thread(target=notify.notify_claude, daemon=True)
                hook.start()
                try:
                    job = self.service.deliveries.get(timeout=2)
                    self.service.deliveries.task_done()
                    self.service.deliveries.put(job)
                    self.service.deliveries.put(None)
                    self.service.send_events()
                    notice = api.call_args.args[2]
                    self.assertIn("Which &lt;format&gt;?", notice["text"])
                    self.assertIn("Include examples", notice["text"])
                    buttons = {row[0]["text"]: row[0]["callback_data"]
                               for row in notice["reply_markup"]["inline_keyboard"]}
                    self.assertEqual(set(buttons), {"Screen", "Brief", label})
                    choice = buttons[label]
                    self.assertLessEqual(len(choice.encode()), 64)
                    probe.reset_mock()
                    self.press(choice, 88, user=203)
                    self.press(choice, 88, chat=-102)
                    self.api.assert_not_called()
                    self.handle(label + " extra", reply=88)
                    self.assertIn("Tap an option", self.api.call_args.args[2]["text"])
                    for action in ("allow", "deny", "choice:999"):
                        self.press(action, 88)
                        self.assertIn("expired", self.api.call_args.args[2]["text"])
                    self.press(choice, 87)
                    probe.assert_not_called()
                    self.press(choice, 88)
                    self.assertIn("sent to Claude", self.api.call_args.args[2]["text"])
                    self.press(buttons["Brief"], 88)
                    self.assertIn("expired", self.api.call_args.args[2]["text"])
                    probe.assert_called_once_with(self.one)
                    self.assertIs(self.bot.selected, self.two)
                finally:
                    self.service.stopped.set()
                    worker.join(2)
                    if self.one.prompt:
                        self.one.prompt.finish()
                    hook.join(2)
                self.assertFalse(hook.is_alive())
                self.assertEqual(json.loads(output.getvalue()), {"hookSpecificOutput": {
                    "hookEventName": "PreToolUse", "permissionDecision": "allow",
                    "updatedInput": {**tool_input, "answers": {question["question"]: label}},
                }})

    def test_terminal_question_never_waits_or_grants_a_choice(self):
        """A partial answer could skip a whole dialog, so the fallback offers only Screen."""
        token = "a" * 64
        self.service.registrations[token] = self.one
        with TemporaryDirectory() as tmp, notify_service._listener(
            Path(tmp) / "events", socket.SOCK_STREAM,
        ) as listener:
            route = {notify_service.ROUTE_ENV: token, notify_service.SOCKET_ENV: listener.getsockname()}
            worker = Thread(target=self.service.receive_events, args=(listener,), daemon=True)
            worker.start()
            try:
                # Before polling connects, the question still gets its terminal notice.
                self.assertIsNone(notify_service.submit_prompt(route, "native-question", {}))
                queued = self.service.deliveries.get(timeout=2)
                self.assertEqual((queued[2], queued[-1]), ("terminal-question", None))
                self.bot.connected = True
                self.assertIsNone(notify_service.submit_prompt(route, "native-question", {}))
                self.assertIsNone(self.one.prompt)
                self.service.deliveries.put(None)
                with mock.patch.object(notify, "bot_request", return_value={"result": {"message_id": 88}}) as api:
                    self.service.send_events()
                notice = api.call_args.args[2]
                self.assertIn("question in the terminal", notice["text"])
                self.assertEqual(notice["reply_markup"], notify.inline_keyboard(("Screen", "screen")))
                self.press("choice:0", 88)
                self.assertIn("expired", self.api.call_args.args[2]["text"])
                with mock.patch.object(control, "capture", return_value=(self.screen(), b"question")):
                    self.press("screen", 88)
                    self.assert_photo(b"question")
            finally:
                self.service.stopped.set()
                worker.join(2)

    def test_claude_companion_notice_keeps_one_native_permission(self):
        """Claude's visible-dialog event leaves the pending decision and its notice intact."""
        token = "b" * 64
        self.service.registrations[token] = self.one
        self.bot.connected = True
        with TemporaryDirectory() as tmp, notify_service._listener(
            Path(tmp) / "events", socket.SOCK_STREAM,
        ) as listener, socket.socket(socket.AF_UNIX) as hook:
            worker = Thread(target=self.service.receive_events, args=(listener,), daemon=True)
            worker.start()
            try:
                hook.settimeout(2)
                hook.connect(listener.getsockname())
                hook.sendall(json.dumps([token, "claude", "native-permission", "example"]).encode() + b"\n")
                self.assertEqual(hook.recv(1), b"1")
                job = self.service.deliveries.get(timeout=2)
                entry, _, kind, _, _, generation, prompt = job
                self.service.deliveries.task_done()
                self.assertEqual(kind, "native-permission")

                route = {notify_service.ROUTE_ENV: token, notify_service.SOCKET_ENV: listener.getsockname()}
                notify_service.submit(route, "claude", "permission", "")
                self.assertTrue(self.service.deliveries.empty())
                self.assertIs(entry.prompt, prompt)
                self.assertEqual(entry.generation, generation)
                with mock.patch.object(control, "pane_fields", return_value=self.screen().fields):
                    self.service.notice_receipt(entry, kind, generation, prompt)(11)
                    self.handle("/deny", reply=11)
                with hook.makefile("rb") as response:
                    self.assertEqual(response.readline(), b'"deny"\n')

                notify_service.submit(route, "claude", "permission", "")
                self.assertEqual(self.service.deliveries.get(timeout=2)[2], "permission")
                self.service.deliveries.task_done()
            finally:
                self.service.stopped.set()
                worker.join(2)

    def test_disconnected_hook_cannot_receive_an_approval(self):
        """A local cancellation closes the native request before a delayed reply can act."""
        hook, peer = socket.socketpair()
        hook.close()
        with peer:
            prompt = notify_service.Prompt(peer, "native-permission", time.monotonic() + 20)
            self.assertFalse(prompt.finish("allow"))

    @unittest.skipUnless(shutil.which("tmux"), "private tmux is required")
    def test_private_tmux_screen_literal_input_and_replacement(self):
        """A real tmux editor must keep drafts intact and receive only literal bracketed input."""
        script = (
            "import os,sys,time,tty; tty.setraw(0); os.write(1,'\\x1b[?2004h❯ READY DRAFT'.encode())\n"
            "while not os.path.exists(sys.argv[1]+'.same'): time.sleep(.02)\n"
            "os.write(1,'\\r❯ READY DRAFT'.encode())\n"
            "while not os.path.exists(sys.argv[1]+'.redraw'): time.sleep(.02)\n"
            "os.write(1,'\\r\\x1b[2KUPDATED\\r\\n────\\r\\n❯ \\r\\n────'.encode())\n"
            "data=b''\n"
            "while not data.endswith(b'\\r'): data += os.read(0,64)\n"
            "open(sys.argv[1],'wb').write(data)\n"
            "os.write(1,b'\\r\\nRECEIVED'); time.sleep(30)\n"
        )
        for desktop in (False, True):
            with self.subTest(desktop=desktop), TemporaryDirectory() as tmp:
                root = Path(tmp)
                output = root / "input"
                name = "claude-" + ("c" * 32 if desktop else "one")
                self.one.origin = notify_service.Origin(
                    "claude", "one", "one", name, desktop, str(root), executable=shutil.which("tmux"),
                )
                self.one.control_marker = notify_service.pane_marker("one")
                with mock.patch.object(paths, "private_host_tmux_socket", return_value=root / "tmux"):
                    command = sessions.tmux_argv(
                        "new-session", "-d", "-s", name, sys.executable, "-c", script, str(output),
                        host_root=root, desktop=desktop,
                    )
                    notify_service.mark_pane(command, name, ("fake", "-101", 202), {notify_service.ROUTE_ENV: "one"})
                    subprocess.run(command, check=True, capture_output=True, timeout=4, env=sessions.host_tmux_env())
                    try:
                        screen = self.wait_screen(b"READY")
                        self.assertTrue(screen.accepts_text)
                        self.completion()
                        self.bot.selected = self.two
                        self.api.return_value = {"result": {"message_id": 71}}
                        self.handle("proposed follow-up", reply=11)
                        self.assertIn("local draft", self.api.call_args.args[2]["text"])
                        self.assertFalse(output.exists())
                        activity = ("display-message", "-p", "-t", screen.fields["pane_id"], "#{window_activity}")
                        previous = int(control._tmux(self.one.origin, activity))
                        # Distinguish the two output events despite tmux's one-second timestamps.
                        time.sleep(max(0, min(1.05, previous + 1.05 - time.time())))
                        (root / "input.same").touch()
                        deadline = time.monotonic() + 4
                        while int(control._tmux(self.one.origin, activity)) == previous:
                            self.assertLess(time.monotonic(), deadline, "tmux did not record the repaint")
                            time.sleep(0.04)
                        self.assertEqual(control.read_screen(self.one), screen)

                        (root / "input.redraw").touch()
                        refreshed = self.wait_screen(b"UPDATED")
                        self.api.return_value = {"result": {"message_id": 72}}
                        self.handle("/screen", reply=12)
                        self.assertIn("Reply with text", self.assert_photo(b"UPDATED\n" + CLAUDE_EDITOR, refreshed))
                        value = '$(echo literal); "quoted" \\ paths'
                        if refreshed.single_line_only:
                            self.handle(value + "\nsecond line", reply=72)
                            self.assertIn("only one line", self.api.call_args.args[2]["text"])
                        else:
                            value += "\nsecond line"
                        self.api.return_value = {"result": {"message_id": 73}}
                        self.handle(value, reply=72)
                        self.assertEqual(self.api.call_args.args[2]["text"], "Delivered.")
                        self.wait_screen(b"RECEIVED")
                        self.assertEqual(output.read_bytes(), b"\x1b[200~" + value.encode() + b"\x1b[201~\r")
                        self.assertIs(self.one.turn, notify_service.Turn.BUSY)
                        self.assertIs(self.bot.selected, self.two)
                        self.assertIsNotNone(control._tmux(self.one.origin, (
                            "respawn-pane", "-k", "-t", screen.fields["pane_id"], sys.executable,
                            "-c", script, str(output),
                        )))
                        self.handle("/screen", reply=12)
                        self.assertIn("pane is unavailable", self.api.call_args.args[2]["text"])
                    finally:
                        control._tmux(self.one.origin, ("kill-server",))

    def wait_screen(self, expected):
        deadline = time.monotonic() + 4
        while time.monotonic() < deadline:
            screen, raw = control.capture(self.one)
            if screen and expected in raw:
                return screen
            time.sleep(0.04)
        self.fail(f"private tmux did not display {expected!r}")
