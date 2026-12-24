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
from threading import Event, Thread
import time
import unittest
from unittest import mock

from agent_box import notify, notify_service, paths, runtime, screen_image, sessions, telegram_control as control
from agent_box.config import Config
from agent_box.herdr_pane import OPEN


CLAUDE_EDITOR = "────\n❯ \n────".encode()
CLAUDE_BUSY = "✽ Working… (3s)\n".encode() + CLAUDE_EDITOR
CODEX_BUSY = "›\n  esc to interrupt".encode()
SCREEN_KEYBOARD = notify.inline_keyboard(notify.SCREEN_BUTTON)
AGY_BUSY = ("● Upgrade the settings form\n○ Validate, review and land\n"
            "────────────────────\n> \n───────── ctx 89% ──\n"
            "esc to cancel                    auto · Gemini Neon · high · 68%(2h)").encode()
CODEX_DIALOG = (b"Would you like to run the following command?\n\n"
                b"  $ make check\n\n"
                b"\xe2\x80\xba 1. Yes, proceed (y)\n  2. No, and tell Codex what to do differently (esc)\n\n"
                b"  Press enter to confirm or esc to cancel\n"
                b"  12:02\n")


class TelegramControlTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(mock.patch.object(control, "SAMPLE_PAUSE", 0))
        # Queue tests draw a running turn as a bare editor, which a real CLI never does.
        self.idle_picture = control.Bot.idle_picture
        self.enterContext(mock.patch.object(control.Bot, "idle_picture", return_value=None))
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

    def key_button(self, key, message_id=71):
        receipt = self.bot.receipts.get(message_id)
        revision = receipt.revision if isinstance(receipt, control.Receipt) else "0" * 16
        return f"key:{key}:{revision or '0' * 16}"

    def press_key(self, key, message_id=71):
        self.press(self.key_button(key, message_id), message_id)

    def assert_picture_keyboard(self, body):
        markup = body["reply_markup"]
        revision = markup["inline_keyboard"][0][0]["callback_data"].rsplit(":", 1)[-1]
        self.assertRegex(revision, r"^[0-9a-f]{16}$")
        self.assertEqual(markup, control.screen_keyboard(revision))
        self.assertEqual(markup["inline_keyboard"][-1][-1], {"text": "☰ Menu", "callback_data": "menu"})

    def handle(self, value, **kwargs):
        self.bot.handle(self.update(value, **kwargs), started=0)

    def show(self):
        self.bot.show(self.bot.selected)

    def receipt(self, entry, message_id):
        self.bot.remember(message_id, control.Receipt(entry, entry.generation))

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
        remember = self.service.notice_receipt(self.one, "finished", self.one.generation)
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
                return {"result": [self.update("/menu", date=int(time.time()) + 2)]}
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
                    ("/allow", "Unknown command"),
                    ("/deny", "Unknown command"),
                    ("/sessions", "Unknown command"), ("/select bad", "Unknown command"),
                    ("/status", "Unknown command"), ("/screen", "Unknown command"),
                    ("/menu extra", "without arguments"),
                    ("/help extra", "without arguments"), ("/usage extra", "without arguments"),
                    ("/unknown", "Unknown command"),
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
            self.handle("some text")
            self.assertIn("No session selected", self.api.call_args.args[2]["text"])
            self.bot.selected = self.one
            self.receipt(self.one, 40)
            self.service._drop_registration("one")
            self.handle("some text")
            self.assertIn("unavailable", self.api.call_args.args[2]["text"])
            self.press(f"select:{self.one.session_id}", 40)
            self.assertIn("unavailable", self.api.call_args.args[2]["text"])
            self.press("screen", 40)
            self.assertIn("no controllable session", self.api.call_args.args[2]["text"])
            self.press_key("Enter", 40)
            self.assertIn("unavailable", self.api.call_args.args[2]["text"])
            self.press("obsolete", 40)
            self.assertIn("Unknown button", self.api.call_args.args[2]["text"])
            self.press("screen", 40, date=0)
            self.assertIn("unavailable", self.api.call_args.args[2]["text"])

            self.service._drop_registration("two")
            for command in ("/menu", "some text"):
                self.api.reset_mock()
                self.handle(command)
                self.assertEqual(len(self.requests("sendMessage")), 1)
                self.assertIn("No live sessions", self.api.call_args.args[2]["text"])
            for data in ("select:abc", "screen", "key:Enter"):
                self.api.reset_mock()
                self.press(data, 40)
                self.assertEqual([call.args[1] for call in self.api.call_args_list],
                                 ["answerCallbackQuery", "sendMessage"])
                self.assertIn("No live sessions", self.api.call_args.args[2]["text"])
            capture.assert_not_called()
            probe.assert_not_called()

    def test_menu_pages_edit_in_place_and_outlive_their_sessions(self):
        """Paging exposes sessions beyond the first twenty without probing every pane, even from an old menu."""
        entries = [self.one, self.two, *(self.registration(str(i)) for i in range(3, 22))]
        with mock.patch.object(control, "pane_fields", return_value=self.screen().fields) as fields:
            self.handle("/menu")
            self.assertEqual(fields.call_count, 20)
            sent, = self.requests("sendMessage")
            page = sent["text"]
            self.assertEqual(len(page.splitlines()), 20)
            self.assertNotIn(entries[-1].control_marker[:12], page)
            next_page, = sent["reply_markup"]["inline_keyboard"][-2]
            self.assertEqual(next_page["text"], "›")
            fields.reset_mock()

            self.press(next_page["callback_data"], 71)
            fields.assert_called_once_with(entries[-1])
            edit, = self.requests("editMessageText")
            self.assertEqual(edit["message_id"], 71)
            page = edit["text"]
            self.assertIn(entries[-1].control_marker[:12], page)
            self.assertNotIn(self.one.control_marker[:12], page)
            self.assertEqual(self.requests("sendMessage"), [sent])
            previous, = edit["reply_markup"]["inline_keyboard"][-2]
            self.assertEqual(previous["text"], "‹")
            fields.reset_mock()
            self.press(previous["callback_data"], 71)
            self.assertEqual(self.requests("editMessageText")[-1]["text"], sent["text"])
            # The second page is gone by now, so its button shows what is left.
            self.service._drop_registration("21")
            self.press(next_page["callback_data"], 71)
            last = self.requests("editMessageText")[-1]
            self.assertIn(self.one.session_id, last["text"])
            self.assertEqual(len(last["reply_markup"]["inline_keyboard"]), 21)
            with mock.patch.object(self.bot, "show") as show:
                self.press(f"select:{self.two.session_id}", 5)
            show.assert_called_once_with(self.two)
            self.assertIs(self.bot.selected, self.two)

    def test_session_page_buttons_and_selected_screen_follow_the_bot_message(self):
        """Only the owner can select a session, and its picture leads back to the menu."""
        self.two.origin = replace(self.two.origin, agent="codex")
        fields = self.screen().fields
        with (mock.patch.object(control, "pane_fields", return_value=fields) as probe,
              mock.patch.object(control, "capture", return_value=(self.screen(), "›".encode())) as capture):
            self.handle("/start")
            first, second, actions = self.api.call_args.args[2]["reply_markup"]["inline_keyboard"]
            self.assertEqual(first[0]["text"], f"🟠 Claude · one · {self.one.session_id}")
            self.assertEqual(second[0]["text"], f"🟢 Codex · two · {self.two.session_id}")
            self.assertIn(second[0]["text"], self.api.call_args.args[2]["text"])
            self.assertEqual([item["text"] for item in actions], ["📊 Usage", "❓ Help"])
            self.press(actions[1]["callback_data"], 71)
            self.assertEqual(self.requests("sendMessage")[-1]["text"], control.HELP)
            with mock.patch.object(self.bot, "show_usage") as usage:
                self.press(actions[0]["callback_data"], 71)
                usage.assert_called_once_with()
            select = second[0]["callback_data"]
            probe.reset_mock()
            self.api.reset_mock()
            self.press(select, 71, user=203)
            self.press(select, 71, chat=-102)
            self.api.assert_not_called()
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
            capture.assert_called_with(self.two)
            self.assert_photo("›".encode())
            photo, = self.requests("sendPhoto")
            self.assert_picture_keyboard(photo)

            self.api.return_value = {"result": {"message_id": 73}}
            menu = photo["reply_markup"]["inline_keyboard"][-1][-1]
            self.press(menu["callback_data"], 72)
            self.assertEqual(self.requests("editMessageText"), [])
            self.assertIn(f"✓ {second[0]['text']}", self.requests("sendMessage")[-1]["text"])
            self.assertIs(self.bot.selected, self.two)
            with mock.patch.object(self.bot, "accept_text") as accept:
                self.handle("follow-up")
                accept.assert_called_once_with(self.two, "follow-up", self.message_id)

            self.service._drop_registration("two")
            probe.reset_mock()
            self.press(select, 71)
            probe.assert_not_called()
            self.assertIn("unavailable", self.api.call_args.args[2]["text"])
            # A restarted service registers the same session again.
            again = self.registration("two")
            self.press(select, 71)
            self.assertIs(self.bot.selected, again)

    def test_last_in_flight_command_is_answered_and_confirmed_before_restart(self):
        """The next poller must not ask the user to resend a command already answered."""
        pending = []

        def request(token, method, body, **kwargs):
            if method != "getUpdates":
                return self.api(token, method, body, **kwargs)
            if body["timeout"]:
                self.service.registrations.clear()
                if self.service.bots[token] is self.bot:
                    pending.append(self.update("/menu", date=int(time.time()) + 1))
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
        pending = [self.update("/screen")]
        later = self.update("/menu")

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
        with (mock.patch.object(notify_service, "Thread"), mock.patch.object(notify_service, "time") as clock,
              mock.patch.object(self.service.deliveries, "join")):
            clock.monotonic.side_effect = [0, 2, 4]
            self.service.serve(listener, events)
        self.assertNotIn("fake", self.service.bots)

    def test_failed_final_confirmation_releases_the_poller(self):
        """An unreachable bot must not prevent the next launch from starting its poller."""
        command = self.update("/screen", date=int(time.time()) + 1)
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
            old_command = self.update("/menu", date=1000)
            old_callback = self.callback("screen", 71)
            fresh_message = self.update("/help", date=1000)
            offline_callback = self.callback("screen", 71)
            deleted_command = self.update("/screen", date=1000)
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
                  mock.patch.object(control, "capture", return_value=(self.screen(), CLAUDE_EDITOR)) as capture,
                  mock.patch.object(self.service.stopped, "wait", return_value=False)):
                self.bot.poll()
        self.assertEqual(pending, [])
        self.assertEqual(handled, [fresh_message, fresh_callback])
        self.assertEqual(say.call_args_list, [mock.call(control.OFFLINE), mock.call(control.HELP),
                                              mock.call(control.OFFLINE)])
        self.assertIn("offline", control.OFFLINE)
        self.assertIn("resend", control.OFFLINE)
        self.assert_photo(CLAUDE_EDITOR)
        capture.assert_called_with(self.one)

    def test_mixed_backlog_warns_once_even_when_the_latest_update_is_foreign(self):
        """An unrelated chat cannot hide an earlier command, even across queue pages."""
        pending = [self.update("/screen")]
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
        other_user = self.update("/screen", user=203)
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
            self.press("screen", 12)
            self.assertIn("no controllable session", self.api.call_args.args[2]["text"])
            self.handle("expired", reply=12)
            with self.service.lock:
                self.service._drop_registration("one")
            self.press("screen", 13)
            self.assertIn("no controllable session", self.api.call_args.args[2]["text"])
            self.registration("one")
            self.press("screen", 13)
            self.assertIn("no controllable session", self.api.call_args.args[2]["text"])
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
            self.show()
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
                with (mock.patch.object(control, "capture", return_value=(self.screen(), CLAUDE_BUSY)) as capture,
                      mock.patch.object(control, "_tmux", side_effect=[b"", b"sent\n", b""]) as tmux):
                    self.api.return_value = {"result": {"message_id": 70}}
                    self.press("screen", 11)
                    self.assertIn("Reply with text", self.assert_photo(CLAUDE_BUSY))
                    capture.return_value = self.screen(), CLAUDE_EDITOR
                    self.assertIs(self.bot.receipts[70].entry, self.one)
                    self.api.return_value = {"result": {"message_id": 71}}
                    self.handle("follow-up", reply=12)
                    tmux.assert_not_called()
                    self.assertEqual(self.reactions(), [(self.message_id, "👀")])
                    ack, = self.requests("sendMessage")
                    self.assertIn("Queued", ack["text"])
                    self.assertEqual(ack["reply_markup"], control.QUEUED_KEYBOARD)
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
                    self.assertEqual(edit["reply_markup"], SCREEN_KEYBOARD)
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
        self.assertEqual(edit["reply_markup"], SCREEN_KEYBOARD)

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
            self.press("screen", 11)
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
            self.press("screen", 11)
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
                self.assertEqual(edit["reply_markup"], {"inline_keyboard": []} if event == "exit" else SCREEN_KEYBOARD)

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
                                 ("Which colour?\n❯ 1. Red\n  2. Blue\nEnter to select".encode(), control.DIALOG), (b"starting", control.UNSURE)):
                capture.return_value = self.screen(), raw
                self.handle("please start")
                self.assertEqual(self.requests("sendMessage")[-1]["text"], refusal)
                self.assertIsNone(self.one.queued)
            tmux.assert_not_called()
            capture.return_value = self.screen(), CLAUDE_EDITOR
            self.show()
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
                    self.show()
                    self.assertIn("Working. Use the keys", self.assert_photo(raw, screen))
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
            self.press("screen", 11)
            tmux.assert_called_with(self.one.origin, ("capture-pane", "-p", "-e", "-N", "-t", "%7"))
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
                  mock.patch.object(control.time, "sleep"),
                  mock.patch.object(control, "render", return_value=b"png")):
                self.show()
                _, method, body = self.api.call_args.args
                self.assertEqual(method, "sendDocument" if document else "sendPhoto")
                self.assertEqual(body["document" if document else "photo"], b"png")
                self.assertEqual(body["chat_id"], -101)
                self.assert_picture_keyboard(body)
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
                  mock.patch.object(control, "capture", return_value=(self.screen(**fields), CLAUDE_EDITOR))):
                self.show()
                caption = self.assert_photo(CLAUDE_EDITOR)
                self.assertEqual("Reply with text" in caption, invited, caption)

    def test_screen_failures_keep_a_readable_text_reply_target(self):
        """An unavailable renderer or upload must not leave the user without a usable screen."""
        raw = b"\x1b]8;;https://hidden\x1b\\\x1b[1m<&>\x1b[0m\x1b]8;;\x07\n" + CLAUDE_EDITOR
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
                self.show()
                methods = [call.args[1] for call in self.api.call_args_list]
                self.assertEqual(methods, ["sendMessage"] if stage == "render" else ["sendPhoto", "sendMessage"])
                body = self.api.call_args.args[2]
                self.assertTrue(body["text"].endswith("Reply with text for this session.\n<pre>&lt;&amp;&gt;\n────\n❯\n────</pre>"))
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
            self.show()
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
            self.show()
        self.assertEqual([call.args[1] for call in self.api.call_args_list], ["sendPhoto", "sendMessage"])
        text = self.api.call_args.args[2]["text"]
        self.assertIn("Tap Screen to try again", text)
        self.assertNotIn("private", text)
        self.assertEqual([(key, item.picture) for key, item in self.bot.receipts.items()], [(41, None)])

    def test_delayed_notice_cannot_rewind_a_newer_completion(self):
        """An earlier turn still identifies the screen without granting input to a later turn."""
        self.bot.selected = self.two
        self.completion()
        generation = self.one.generation
        self.advance("started")
        self.advance("finished")
        self.service.notice_receipt(self.one, "finished", generation)(13)
        with mock.patch.object(control, "capture", return_value=(self.screen(), CLAUDE_EDITOR)) as capture:
            self.press("screen", 13)
            self.assertNotIn("Reply with", self.assert_photo(CLAUDE_EDITOR))
            self.api.return_value = {"result": {"message_id": 72}}
            for message_id in (11, 12, 13, 71):
                self.handle("stale text", reply=message_id)
                self.assertIn("reply target expired", self.api.call_args.args[2]["text"])
            capture.assert_called_with(self.one)
        self.assertIs(self.bot.selected, self.two)

    def test_screen_reply_discards_capture_if_the_live_turn_changes(self):
        """A read-only request still discards a frame captured across turn turnover."""
        self.receipt(self.one, 11)
        self.one.generation += 1

        def capture(entry):
            entry.generation += 1
            return self.screen(), b"changed frame"

        with mock.patch.object(control, "capture", side_effect=capture):
            self.press("screen", 11)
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
        with (mock.patch.object(control, "capture", return_value=(screen, CLAUDE_EDITOR)),
              mock.patch.object(control, "read_screen", return_value=screen),
              mock.patch.object(control, "_tmux", side_effect=[b"", b"sent\n", b""]) as tmux):
            self.press("screen", 11)
            self.assertIn("(one line only).", self.assert_photo(CLAUDE_EDITOR))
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
                                 receipt=receipt, session_id=self.one.session_id)
        self.assertEqual(receipt.call_args_list, [mock.call(11), mock.call(12), mock.call(13)])
        self.assertEqual(request.call_args.args[1], "sendMessage")
        self.assertTrue(request.call_args.args[2]["text"].startswith(
            f"✅ <b>Turn finished · 🟠 Claude</b>\none · {self.one.session_id}\n"))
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

        self.service.deliveries.put((self.one, "claude", "finished", "report", "", generation))
        self.service.deliveries.put(None)
        with (mock.patch.object(control, "pane_fields", return_value=screen.fields),
              mock.patch.object(notify, "split_rich_markdown", return_value=["a", "b", "c"]),
              mock.patch.object(notify, "bot_request", side_effect=deliver_part)):
            self.service.send_events()

        with mock.patch.object(control, "capture", return_value=(screen, CLAUDE_EDITOR)) as capture:
            for message_id in (11, 12, 13):
                self.press("screen", message_id)
                self.assertNotIn("Reply with", self.assert_photo(CLAUDE_EDITOR))
                self.handle("stale text", reply=message_id)
                self.assertIn("reply target expired", self.api.call_args.args[2]["text"])
            self.assertTrue(all(call.args[0] is self.one for call in capture.call_args_list))
        self.assertIs(self.one.turn, notify_service.Turn.WAITING)
        self.assertIs(self.bot.selected, self.two)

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

    def test_codex_fallback_to_an_isolated_local_client_gains_terminal_control(self):
        """Only one session can hold Remote Control; the others still need their dialogs and replies."""
        route = self.event_route()
        self.one.origin = replace(self.one.origin, agent="codex", provider_remote=True)
        self.one.control_marker = ""
        inherited = notify_service.route_environment(route, inherited=True)
        notify_service.submit(inherited, "codex", notify_service.CODEX_ENDPOINT, notify_service.CODEX_LOCAL)
        self.assertNotIn(self.one, self.bot.entries())
        notify_service.submit(route, "codex", notify_service.CODEX_ENDPOINT, notify_service.CODEX_LOCAL)
        self.assertIn(self.one, self.bot.entries())
        self.assertEqual((self.one.codex_endpoint, self.one.origin.provider_remote), ("", False))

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

    def test_codex_screen_reply_uses_host_or_box_launcher_with_stdin_only(self):
        """A private turn bypasses the composer and paste limits even when the visible pane is attached."""
        value = '  $(literal) & π\nsecond line  '
        for container, attached in (("", "0"), ("box-id", "1")):
            with self.subTest(container=container):
                self.api.reset_mock()
                self.codex_session(container=container)
                self.completion()
                screen = self.screen(session_attached=attached, bracket_paste_flag="")
                draft = "› draft".encode()
                with mock.patch.object(control, "capture", return_value=(screen, draft)) as capture:
                    self.show()
                    self.assertIn("Reply with text for this session.", self.assert_photo(draft, screen))
                    with mock.patch.object(control.subprocess, "run",
                                           return_value=mock.Mock(returncode=0, stdout=b"sent\n")) as run:
                        capture.reset_mock()
                        self.handle(value, reply=71)
                    capture.assert_not_called()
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
                             control.QUEUED_KEYBOARD)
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
            self.assertEqual(edit["reply_markup"], control.QUEUED_KEYBOARD)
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
                         control.QUEUED_KEYBOARD)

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
                             control.QUEUED_KEYBOARD)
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

    def test_provider_remote_sessions_keep_screens_without_text(self):
        """A phone turn may have no terminal activity for the completion guard to detect."""
        self.one.origin = replace(self.one.origin, provider_remote=True)
        self.bot.connected = True
        screen = self.screen()
        with (mock.patch.object(control, "pane_fields", return_value=screen.fields) as fields,
              mock.patch.object(control, "capture", return_value=(screen, CLAUDE_EDITOR)),
              mock.patch.object(control, "send_text") as send):
            self.service.notice_receipt(self.one, "finished", 0)(11)
            fields.assert_not_called()
            self.assertIs(self.one.turn, notify_service.Turn.UNKNOWN)
            self.handle("/menu")
            self.press(f"select:{self.one.session_id}", 71)
            self.assertIs(self.bot.selected, self.one)
            self.press("screen", 11)
            self.assertIn(html.escape(control.PROVIDER_REMOTE), self.assert_photo(CLAUDE_EDITOR))
            for target in (11, 71):
                self.handle("text", reply=target)
                self.assertEqual(self.api.call_args.args[2]["text"], control.PROVIDER_REMOTE)
            send.assert_not_called()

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

    def send_notices(self):
        sender = Thread(target=self.service.send_events, daemon=True)
        sender.start()
        self.service.deliveries.join()
        self.service.deliveries.put(None)
        sender.join(2)
        self.assertFalse(sender.is_alive())

    def test_keys_edit_the_message_and_keep_working_in_the_editor(self):
        """Quick taps act on the updated receipt, even after a newer generation or the end of the dialog."""
        self.one.origin = replace(self.one.origin, agent="codex", provider_remote=True)
        self.one.turn = notify_service.Turn.DIALOG
        self.bot.selected = self.one
        screen = self.screen(pane_id="%7", pane_height="12", pane_width="80", bracket_paste_flag="0")
        moved = CODEX_DIALOG.replace(b"\xe2\x80\xba 1.", b"  1.").replace(b"  2.", b"\xe2\x80\xba 2.")
        frames = [CODEX_DIALOG] * 2 + [CODEX_DIALOG] + [moved] * 2 + [moved] + ["›".encode()] * 5
        with (mock.patch.object(control, "capture", side_effect=[(screen, raw) for raw in frames]),
              mock.patch.object(control.time, "sleep"),
              mock.patch.object(control, "_tmux", return_value=b"sent\n") as tmux):
            self.show()
            photo, = self.requests("sendPhoto")
            self.assert_picture_keyboard(photo)
            self.one.generation += 1
            self.press_key("Down", 71)
            self.press_key("Escape", 71)
            self.press_key("Enter", 71)
        self.assertEqual([call.args[1][-2].split(" ; ")[0] for call in tmux.call_args_list],
                         ["send-keys -t %7 Down", "send-keys -t %7 Escape", "send-keys -t %7 Enter"])
        edits = self.requests("editMessageMedia")
        self.assertEqual(len(edits), 3)
        self.assertIn("dialog closed", edits[1]["media"]["caption"])
        for edit in edits:
            self.assertEqual(edit["message_id"], 71)
            self.assertEqual(edit["media"]["media"], "attach://screen")
            self.assertIn("screen", edit)
            self.assert_picture_keyboard(edit)
        self.assertIs(self.one.turn, notify_service.Turn.UNKNOWN)

    def test_duplicate_submit_taps_refresh_but_duplicate_arrows_move(self):
        """A queued tap on an older picture cannot submit twice even if the pane redraw is identical."""
        self.one.origin = replace(self.one.origin, agent="codex")
        self.bot.selected = self.one
        screen = self.screen(pane_id="%7", pane_height="12", pane_width="80")
        with (mock.patch.object(control, "capture", return_value=(screen, CODEX_DIALOG)),
              mock.patch.object(control, "_tmux", return_value=b"sent\n") as tmux):
            self.show()
            for key in ("Enter", "Tab", "Space", "Escape", "Down"):
                with self.subTest(key=key):
                    tmux.reset_mock()
                    data = self.key_button(key)
                    self.assertLessEqual(len(data.encode()), 64)
                    self.press(data, 71)
                    self.press(data, 71)
                    self.assertEqual(tmux.call_count, 2 if key == "Down" else 1)
                    caption = self.requests("editMessageMedia")[-1]["media"]["caption"]
                    self.assertEqual(control.SCREEN_CHANGED in caption, key != "Down")

    def test_footer_mask_keeps_bottom_choices_comparable(self):
        """A changing clock or status bar is harmless, but the same row can contain an actionable choice."""
        screen = self.screen(pane_id="%7", pane_height="12", pane_width="80")
        header = b"Permission required\nEnter to confirm\n"
        with mock.patch.object(control, "capture") as capture:
            for first, second, match in (
                ("12:01\nmode │ 10% · ready", "12:02\nmode │ 20% · ready", True),
                ("Accept    Decline", "Accept    Other", False),
                ("Allow matching actions", "Deny matching actions", False),
                ("❯ Accept at 12:01", "› Decline at 12:02", False),
                ("│ 2 Deny | prompt │", "│ 2 Allow | prompt │", False),
                ("12:01", "Accept    Decline", False),
            ):
                with self.subTest(first=first, second=second):
                    capture.return_value = screen, header + first.encode()
                    picture = control.Picture.capture(self.one)
                    capture.return_value = screen, header + second.encode()
                    self.assertEqual(picture.matches(control.Picture.capture(self.one)), match)

    def test_refresh_updates_the_same_picture_and_tells_what_the_agent_does(self):
        """After an answer the owner checks progress in place; a new dialog must bring its own keys back."""
        self.one.origin = replace(self.one.origin, agent="codex")
        self.bot.selected = self.one
        screen = self.screen(pane_id="%7", pane_height="12", pane_width="80")
        with mock.patch.object(control, "capture", return_value=(screen, CODEX_DIALOG)) as capture:
            self.bot.receipts[71] = control.Receipt(self.one, self.one.generation, text=False, kind="permission",
                                                    detail="make check", picture=control.Picture.capture(self.one))
            self.press("refresh", 71)
            capture.return_value = (screen, CODEX_DIALOG.replace(b"make check", b"make install"))
            self.press("refresh", 71)
            capture.return_value = (screen, CODEX_BUSY)
            self.one.turn = notify_service.Turn.BUSY
            self.press("refresh", 71)
            self.assertIs(self.one.turn, notify_service.Turn.BUSY)
            capture.return_value = (screen, "›".encode())
            self.press("refresh", 71)
            self.assertIs(self.one.turn, notify_service.Turn.UNKNOWN)
            self.press("refresh", 999)
        self.assertEqual(self.requests("sendPhoto"), [])
        dialog, newer, busy, interrupted = self.requests("editMessageMedia")
        self.assertEqual({edit["message_id"] for edit in (dialog, newer, busy, interrupted)}, {71})
        self.assertIn("Idle", interrupted["media"]["caption"])
        self.assertIn("make check", dialog["media"]["caption"])
        # The old request does not describe a dialog that replaced it.
        self.assertNotIn("make check", newer["media"]["caption"])
        self.assertIn("Working", busy["media"]["caption"])
        self.assertEqual(self.api.call_args.args[2]["text"], control.PICTURE_GONE)

    def test_paging_reads_history_or_lets_a_full_screen_cli_scroll(self):
        """Paging must not freeze the pane in copy mode, and a key tapped on history must not answer blindly."""
        self.one.origin = replace(self.one.origin, agent="codex")
        self.bot.selected = self.one
        for alternate in ("0", "1"):
            screen = self.screen(pane_id="%7", pane_height="12", pane_width="80", history_size="15",
                                 alternate_on=alternate)
            with (self.subTest(alternate=alternate),
                  mock.patch.object(control, "capture", return_value=(screen, CODEX_DIALOG)),
                  mock.patch.object(control, "_tmux", return_value=b"earlier output") as tmux):
                self.api.reset_mock()
                self.show()
                self.press("PPage", 71)
                self.press("PPage", 71)
                if alternate == "1":
                    self.assertEqual([call.args[1][-2].split(" ; ")[0] for call in tmux.call_args_list],
                                     ["send-keys -t %7 PPage"] * 2)
                    continue
                self.assertEqual([call.args[1][-4:] for call in tmux.call_args_list],
                                 [("-S", "-10", "-E", "1"), ("-S", "-15", "-E", "-4")])
                self.assertIn("15 lines up", self.requests("editMessageMedia")[-1]["media"]["caption"])
                tmux.reset_mock()
                self.press_key("Enter", 71)
                tmux.assert_not_called()
                self.assertIn(control.SCREEN_CHANGED, self.requests("editMessageMedia")[-1]["media"]["caption"])
                self.press_key("Enter", 71)
                tmux.assert_called_once()

    def test_enter_submits_only_the_draft_on_the_picture(self):
        """A draft typed in the terminal after the picture must not go out, even among the ignored footer rows."""
        self.one.origin = replace(self.one.origin, agent="codex")
        self.bot.selected = self.one
        screen = self.screen(pane_id="%7", pane_height="4", pane_width="40", cursor_y="2")
        shown, typed = ("answer\nmore\n› deploy to {}\n? for shortcuts".format(target).encode()
                        for target in ("staging", "production"))
        with (mock.patch.object(control, "capture", return_value=(screen, shown)) as capture,
              mock.patch.object(control, "_tmux", return_value=b"sent\n") as tmux):
            self.show()
            capture.return_value = (screen, typed)
            self.press_key("Enter", 71)
            tmux.assert_not_called()
            self.press_key("Enter", 71)
            tmux.assert_called_once()

    def test_enter_refreshes_when_an_actionable_duration_changes(self):
        """An elapsed-looking duration in a command or a focused draft must still match before Enter."""
        self.one.origin = replace(self.one.origin, agent="codex")
        self.bot.selected = self.one
        for text, cursor_y in (("Wait (5s) before retrying", "0"),
                               ("Wait · 5s before retrying", "0"), ("› Wait (5s)", "2")):
            with self.subTest(text=text):
                screen = self.screen(pane_id="%7", pane_height="12", pane_width="80", cursor_y=cursor_y)
                shown = (CODEX_DIALOG.replace(b"make check", text.encode()) if cursor_y == "0"
                         else f"answer\nmore\n{text}\n? for shortcuts".encode())
                with (mock.patch.object(control, "capture", return_value=(screen, shown)) as capture,
                      mock.patch.object(control, "_tmux", return_value=b"sent\n") as tmux):
                    self.show()
                    capture.return_value = screen, shown.replace(b"5s", b"9s")
                    self.press_key("Enter", 71)
                    tmux.assert_not_called()
                    self.assertIn(control.SCREEN_CHANGED, self.requests("editMessageMedia")[-1]["media"]["caption"])

    def test_enter_refreshes_when_an_earlier_claude_draft_line_changes(self):
        """A duration in an unfocused draft line must be checked before Enter submits the whole draft."""
        self.bot.selected = self.one
        screen = self.screen(pane_id="%7", pane_height="8", pane_width="80", cursor_y="3")
        shown = "Output\n────\n❯ Wait (5s)\n  then retry\n────".encode()
        with (mock.patch.object(control, "capture", return_value=(screen, shown)) as capture,
              mock.patch.object(control, "_tmux", return_value=b"sent\n") as tmux):
            self.show()
            self.assertEqual(self.bot.receipts[71].picture.refusal, control.DRAFT)
            capture.return_value = screen, shown.replace(b"5s", b"9s")
            self.press_key("Enter", 71)
            tmux.assert_not_called()
            edit, = self.requests("editMessageMedia")
            self.assertIn(control.SCREEN_CHANGED, edit["media"]["caption"])

    def test_long_claude_draft_keeps_elapsed_looking_text_comparable(self):
        """A draft whose prompt is above the search window can contain durations the owner needs to see."""
        screen = self.screen(pane_height="12", pane_width="80", cursor_y="8")
        draft = ("────\n❯ Prepare a retry policy\n  Retry delay (5s)\n" + "  Keep going\n" * 5
                 + "  Final line\n────").encode()
        with mock.patch.object(control, "capture", return_value=(screen, draft)) as capture:
            before = control.Picture.capture(self.one)
            capture.return_value = screen, draft.replace(b"5s", b"9s")
            after = control.Picture.capture(self.one)
        self.assertEqual(before.refusal, control.UNSURE)
        self.assertEqual(after.refusal, control.UNSURE)
        self.assertFalse(before.matches(after))

    def test_edit_failure_posts_the_new_picture_and_retires_the_old_keys(self):
        """A Telegram edit failure cannot leave two actionable receipts for one tap."""
        self.one.origin = replace(self.one.origin, agent="codex")
        self.bot.selected = self.one
        screen = self.screen(pane_id="%7", pane_height="12", pane_width="80")
        moved = CODEX_DIALOG.replace(b"12:02", b"12:03")
        calls = iter(({"result": {"message_id": 71}}, None, {"result": {"message_id": 72}}))

        def request(_token, method, *_args, **_kwargs):
            return next(calls) if method in {"sendPhoto", "editMessageMedia"} else {"result": True}

        with (mock.patch.object(control, "capture", side_effect=[(screen, CODEX_DIALOG)] * 3 + [(screen, moved)] * 2),
              mock.patch.object(control.time, "sleep"),
              mock.patch.object(control, "_tmux", return_value=b"sent\n") as tmux):
            self.api.side_effect = request
            self.show()
            self.press_key("Down", 71)
            self.press_key("Enter", 71)
        tmux.assert_called_once()
        self.assertIsNone(self.bot.receipts[71].picture)
        self.assertEqual(self.bot.receipts[72].picture.raw, moved)

    def test_changed_approval_only_refreshes_its_picture(self):
        """A visually different request cannot receive a key from the original photo."""
        self.one.origin = replace(self.one.origin, agent="codex")
        self.bot.selected = self.one
        screen = self.screen(pane_id="%7", pane_height="12", pane_width="80")
        newer = CODEX_DIALOG.replace(b"make check", b"make install")
        with (mock.patch.object(control, "capture", side_effect=[(screen, CODEX_DIALOG)] * 2 + [(screen, newer)] * 2),
              mock.patch.object(control.time, "sleep"),
              mock.patch.object(control, "_tmux") as tmux):
            self.show()
            self.bot.receipts[71] = replace(self.bot.receipts[71], kind="permission", detail="Older permission detail")
            self.press_key("Enter", 71)
        tmux.assert_not_called()
        edit, = self.requests("editMessageMedia")
        self.assertIn("screen changed", edit["media"]["caption"])
        self.assertIn("Screen ·", edit["media"]["caption"])
        self.assertNotIn("Older permission detail", edit["media"]["caption"])
        self.assertEqual(self.bot.receipts[71].picture.raw, newer)

    def test_permission_replaced_after_enter_loses_its_caption(self):
        """A visible replacement without a matching signal cannot reuse the answered request's details."""
        self.one.origin = replace(self.one.origin, agent="codex")
        self.bot.selected = self.one
        screen = self.screen(pane_id="%7", pane_height="12", pane_width="80")
        newer = CODEX_DIALOG.replace(b"make check", b"make install")
        with (mock.patch.object(control, "capture", side_effect=[(screen, CODEX_DIALOG)] * 3 + [(screen, newer)] * 2),
              mock.patch.object(control, "_tmux", return_value=b"sent\n") as tmux):
            self.show()
            self.bot.receipts[71] = replace(self.bot.receipts[71], kind="permission", detail="Older permission detail")
            self.press_key("Enter", 71)
        tmux.assert_called_once()
        edit, = self.requests("editMessageMedia")
        self.assertIn("Screen ·", edit["media"]["caption"])
        self.assertNotIn("Older permission detail", edit["media"]["caption"])

    def test_a_key_withheld_after_a_local_selection_move_keeps_the_question(self):
        """The owner still has to answer the same request, so its text must survive the refresh."""
        self.bot.selected = self.one
        screen = self.screen(pane_id="%7", pane_height="12", pane_width="80")
        moved = CODEX_DIALOG.replace("› 1.".encode(), b"  1.").replace(b"  2.", "› 2.".encode())
        with (mock.patch.object(control, "capture", return_value=(screen, CODEX_DIALOG)) as capture,
              mock.patch.object(control, "_tmux") as tmux):
            self.show()
            self.bot.receipts[71] = replace(self.bot.receipts[71], kind="permission", detail="make check")
            capture.return_value = screen, moved
            self.press_key("Enter", 71)
        tmux.assert_not_called()
        self.assertIn("make check", self.requests("editMessageMedia")[-1]["media"]["caption"])

    def test_answered_dialog_resumes_follow_ups_but_escape_can_interrupt(self):
        """Enter continues a known busy turn, but a refusal or Escape can end it without a Stop hook."""
        self.bot.selected = self.one
        screen = self.screen(pane_id="%7", pane_height="12", pane_width="80")
        busy, idle = notify_service.Turn.BUSY, notify_service.Turn.UNKNOWN
        for key, frame, turn in (("Enter", CLAUDE_BUSY, busy), ("Enter", CLAUDE_EDITOR, idle),
                                 ("Escape", CLAUDE_EDITOR, idle)):
            with (self.subTest(key=key, turn=turn),
                  mock.patch.object(control, "capture", return_value=(screen, CODEX_DIALOG)) as capture,
                  mock.patch.object(control, "_tmux", return_value=b"sent\n") as tmux):
                self.advance("started")
                self.advance("permission")
                generation = self.one.generation
                self.show()

                def close(*_args):
                    capture.return_value = screen, frame
                    return b"sent\n"

                tmux.side_effect = close
                self.press_key(key, 71)
                self.assertIs(self.one.turn, turn)
                self.assertEqual(self.one.generation, generation)
                self.assertIsNone(self.one.dialog_picture)
                if turn is busy:
                    self.handle("follow-up")
                    self.assertEqual(self.one.queued.value, "follow-up")
                    tmux.assert_called_once()

    def test_a_turn_that_ends_during_the_redraw_keeps_its_picture_open_for_replies(self):
        """A quick command finishes before the picture is back, and that picture is the one the owner answers."""
        self.bot.selected = self.two
        screen = self.screen(pane_id="%7", pane_height="12", pane_width="80")
        self.advance("started")
        self.advance("permission")
        with (mock.patch.object(control, "capture", return_value=(screen, CODEX_DIALOG)) as capture,
              mock.patch.object(control, "_tmux", return_value=b"sent\n"),
              mock.patch.object(control.time, "time", return_value=100) as clock):
            self.bot.show(self.one)

            def redraw(entry, _picture=None):
                capture.return_value = screen, CLAUDE_EDITOR
                self.advance("finished")
                return control.Picture.capture(entry)

            with mock.patch.object(control, "fresh_picture", side_effect=redraw):
                self.press_key("Enter", 71)
            self.assertIn("Reply with text", self.requests("editMessageMedia")[-1]["media"]["caption"])
            clock.return_value = 101
            with mock.patch.object(control, "send_text", return_value=True) as send:
                self.handle("follow-up", reply=71)
        send.assert_called_once()

    def test_volatile_rows_allow_keys_but_a_moving_pane_needs_a_refresh(self):
        """Clock and spinner changes are ignored, while broad redraws cannot authorize input."""
        self.one.origin = replace(self.one.origin, agent="codex")
        self.bot.selected = self.one
        screen = self.screen(pane_id="%7", pane_height="15", pane_width="80")
        for count in (1, 4):
            with self.subTest(changing_rows=count):
                self.api.reset_mock()
                frames = [(screen, (f"spinner {i}\n".encode() * count) +
                           CODEX_DIALOG.replace(b"12:02", f"12:{i:02}".encode())) for i in range(5)]
                frames.extend([frames[-1]] * 4)
                with (mock.patch.object(control, "capture", side_effect=frames),
                      mock.patch.object(control.time, "sleep"),
                      mock.patch.object(control, "_tmux", return_value=b"sent\n") as tmux):
                    self.show()
                    self.press_key("Space", 71)
                self.assertEqual(tmux.call_count, int(count == 1))
                edit, = self.requests("editMessageMedia")
                self.assertEqual(control.SCREEN_CHANGED in edit["media"]["caption"], count > 3)

    def test_a_running_tool_row_keeps_the_same_dialog(self):
        """Its bullet and clock move slower than sampling; a tap would be refused and the dialog announced twice."""
        screen = self.screen(pane_id="%7", pane_height="12", pane_width="80", cursor_y="8")
        menu = "\n\n Do you want to proceed?\n ● 1. Yes\n ○ 2. No\n\nEsc to cancel\n12:02\n"
        frame = "\x1b[38;5;248m● Calling probe\x1b[38;5;248m · 9s\x1b[39m  " + menu

        def picture(text):
            with mock.patch.object(control, "capture", return_value=(screen, text.encode())):
                return control.Picture.capture(self.one)

        clock = "\x1b[38;5;248m · 9s\x1b[39m"
        for running in (frame.replace("248m●", "248m "), frame.replace("9s\x1b[39m  ", "1m 10s\x1b[39m "),
                        frame.replace(clock, "")):
            self.assertTrue(picture(frame).matches(picture(running)))
        for status in ("● Running… · 43s", "✽ Working… (\x1b[2m43s\x1b[0m)\x1b[0m  ",
                       "• Working (43s \x1b[2m•\x1b[0m esc to interrupt)"):
            with self.subTest(status=status):
                self.assertTrue(picture(status + menu).matches(picture(status.replace("43s", "44s") + menu)))
        ellipsis = frame.replace("9s\x1b[39m  ", "9s\x1b[39m…  ")
        # Claude draws this one while it calls an MCP tool.
        self.assertTrue(picture(ellipsis).matches(picture(ellipsis.replace("9s", "8s"))))
        moved = frame.replace(" ● 1", "   1")
        self.assertFalse(picture(frame).matches(picture(moved)))

    def test_local_codex_signal_without_a_dialog_is_silent(self):
        """Automatic review, inherited routes and private app-server sessions need no local notice."""
        self.one.origin = replace(self.one.origin, agent="codex")
        route = self.event_route()
        self.advance("started")
        self.assertTrue(notify_service.submit(route, "codex", notify_service.LOCAL_PERMISSION, "make check"))
        with (mock.patch.object(control, "capture", return_value=(self.screen(), "›".encode())),
              mock.patch.object(notify_service, "time", mock.Mock(monotonic=mock.Mock(side_effect=[0, 1, 6])))):
            self.send_notices()
        self.api.assert_not_called()
        self.assertIs(self.one.turn, notify_service.Turn.BUSY)
        self.one.codex_endpoint = "/private/codex.sock"
        for inherited in (False, True):
            event_route = notify_service.route_environment(route, inherited=inherited)
            self.assertFalse(notify_service.submit(event_route, "codex", notify_service.LOCAL_PERMISSION, ""))
        self.assertTrue(self.service.deliveries.empty())

    def test_uncapturable_dialog_falls_back_without_discarding_queued_text(self):
        """A missing picture leaves the dialog unconfirmed so queued text is still delivered at Stop."""
        self.one.origin = replace(self.one.origin, agent="codex")
        self.bot.selected = self.one
        route = self.event_route()
        self.advance("started")
        generation = self.one.generation
        screen = self.screen(pane_id="%7")
        with (mock.patch.object(control, "capture", return_value=(screen, CODEX_BUSY)) as capture,
              mock.patch.object(control, "_tmux", side_effect=[b"", b"sent\n", b""]) as tmux):
            self.handle("follow-up")
            queued = self.one.queued
            self.assertEqual(queued.value, "follow-up")
            self.assertTrue(notify_service.submit(route, "codex", notify_service.LOCAL_PERMISSION, "make check"))
            capture.return_value = None, b""
            with (mock.patch.object(notify_service, "time", mock.Mock(monotonic=mock.Mock(side_effect=[0, 1, 6]))),
                  mock.patch.object(notify, "bot_request", return_value={"result": {"message_id": 88}}) as fallback):
                self.send_notices()
            fallback.assert_called_once()
            self.assertIn("make check", fallback.call_args.args[2]["text"])
            self.assertEqual(fallback.call_args.args[2]["reply_markup"], SCREEN_KEYBOARD)
            self.assertFalse(self.requests("sendPhoto"))
            self.assertIs(self.one.turn, notify_service.Turn.BUSY)
            self.assertEqual(self.one.generation, generation)
            self.assertIs(self.one.queued, queued)
            tmux.assert_not_called()

            capture.return_value = screen, "›".encode()
            self.assertTrue(notify_service.submit(route, "codex", "finished", ""))
            self.drain()
        self.assertEqual([call.args[1][0] for call in tmux.call_args_list],
                         ["load-buffer", "if-shell", "delete-buffer"])
        self.assertEqual(tmux.call_args_list[0].kwargs["data"], b"follow-up")
        self.assertIn("send-keys -t %7 Enter", tmux.call_args_list[1].args[1][-2])
        self.assertIsNone(self.one.queued)
        self.assertEqual(self.reactions(), [(self.message_id, "👀"), (self.message_id, "👍")])

    def test_copy_mode_and_locked_panes_still_send_the_dialog_picture(self):
        """A visible dialog remains reportable even when its pane rejects keys."""
        route = self.event_route()
        minimax = ("│ Approval required │\n│ 1 Allow for this conversation │\n"
                   "│ 2 Always allow matching actions │\n│ 3 Deny and guide MCode │").encode()
        for agent, field, signal, frame in (
            ("codex", "pane_in_mode", notify_service.LOCAL_PERMISSION, CODEX_DIALOG),
            ("mcode", "pane_input_off", "terminal-permission", minimax),
        ):
            with (self.subTest(field=field), mock.patch.object(control, "_tmux") as tmux,
                  mock.patch.object(control, "capture", return_value=(self.screen(**{field: "1"}), frame))):
                self.api.reset_mock()
                self.one.origin = replace(self.one.origin, agent=agent)
                self.advance("started")
                self.assertTrue(notify_service.submit(route, agent, signal, "make check"))
                self.send_notices()
                self.assertIn("make check", self.assert_photo(frame))
                self.press_key("Enter", 71)
                tmux.assert_not_called()
                edit, = self.requests("editMessageMedia")
                self.assertIn(control.PANE_LOCKED, edit["media"]["caption"])

    def test_distinct_requests_wait_for_their_own_pictures(self):
        """Signals during capture and display keep their captions through replacement and a delayed prompt."""
        self.one.origin = replace(self.one.origin, agent="codex")
        route = self.event_route()
        screen = self.screen(pane_id="%7", pane_height="12", pane_width="80")
        second = CODEX_DIALOG.replace(b"make check", b"make test")
        question = b"Which plan?\nEnter to select\nEsc to cancel"

        def signal(detail, kind=notify_service.LOCAL_PERMISSION):
            self.assertTrue(notify_service.submit(route, "codex", kind, detail))

        with (mock.patch.object(control, "capture", return_value=(screen, CODEX_DIALOG)) as capture,
              mock.patch.object(control, "_tmux") as tmux):
            self.advance("started")
            signal("make check")
            signal("make test")
            self.send_notices()
            signal("Which plan?", notify_service.LOCAL_QUESTION)
            signal("Which plan?", notify_service.LOCAL_QUESTION)
            signal("make check")
            self.send_notices()
            photo, = self.requests("sendPhoto")
            self.assertIn("make check", photo["caption"])
            self.assertEqual([notice.detail for notice in self.one.dialog_queue], ["make test", "Which plan?"])

            def redraw(*_args):
                snapshot = second if tmux.call_count == 1 else CODEX_BUSY
                capture.return_value = screen, snapshot
                return b"sent\n"

            tmux.side_effect = redraw
            self.press_key("Enter", 71)
            edit, = self.requests("editMessageMedia")
            self.assertIn("make test", edit["media"]["caption"])
            self.assertNotIn("make check", edit["media"]["caption"])
            self.press_key("Enter", 71)
            self.assertIs(self.one.turn, notify_service.Turn.BUSY)
            self.assertTrue(self.one.dialog_notice.possible)
            capture.return_value = screen, question
            capture.side_effect = [(screen, "›".encode()), (screen, question), (screen, question)]
            self.send_notices()
            _, later = self.requests("sendPhoto")
            self.assertIn("Question in the terminal", later["caption"])
            self.assertIn("Which plan?", later["caption"])
            self.assertNotIn("make test", later["caption"])
            self.assertEqual(self.one.dialog_queue, [])

            for i in range(notify_service.MAX_DIALOG_QUEUE + 1):
                signal(f"later request {i}")
            self.assertEqual(len(self.one.dialog_queue), notify_service.MAX_DIALOG_QUEUE)
            self.advance("finished")
            self.assertEqual(self.one.dialog_queue, [])

    def test_dialog_watch_leaves_the_telegram_answer_to_update_its_picture(self):
        """A watcher tick during a key's redraw must leave the next caption for the existing message edit."""
        self.one.origin = replace(self.one.origin, agent="codex")
        screen = self.screen(pane_id="%7", pane_height="12", pane_width="80")
        second = CODEX_DIALOG.replace(b"make check", b"make test")
        tick, waiting = Event(), Event()
        wait = self.service.stopped.wait

        def wait_for_tick(interval):
            if interval != notify_service.DIALOG_WATCH_INTERVAL:
                return wait(interval)
            waiting.set()
            if not tick.wait(2):
                return True
            tick.clear()
            return self.service.stopped.is_set()

        with (mock.patch.object(self.service.stopped, "wait", side_effect=wait_for_tick),
              mock.patch.object(control, "capture", return_value=(screen, CODEX_DIALOG)) as capture,
              mock.patch.object(control, "_tmux", return_value=b"sent\n") as tmux):
            with self.service.lock:
                for detail in ("make check", "make test"):
                    self.service.queue_dialog_locked(self.one, "codex", "terminal-permission", detail)
            self.send_notices()
            watcher = self.one.dialog_watcher
            try:
                self.assertTrue(waiting.wait(2))

                def redraw(entry, _picture=None):
                    tmux.assert_called_once()
                    capture.return_value = screen, second
                    waiting.clear()
                    tick.set()
                    self.assertTrue(waiting.wait(2))
                    self.assertTrue(self.service.deliveries.empty())
                    return control.Picture.capture(entry)

                with mock.patch.object(control, "fresh_picture", side_effect=redraw):
                    self.press_key("Enter", 71)
                edit, = self.requests("editMessageMedia")
                self.assertIn("make test", edit["media"]["caption"])
                self.assertEqual(len(self.requests("sendPhoto")), 1)
            finally:
                self.service.stopped.set()
                tick.set()
                if watcher:
                    watcher.join(2)

    def test_text_after_an_interrupted_turn_does_not_wait_for_a_stop_that_never_comes(self):
        """Claude reports neither a refusal nor Esc, so only the still, idle pane shows that nothing will flush a queue."""
        self.bot.selected = self.one
        for event in ("started", "permission"):
            for frames, queued in (([CLAUDE_EDITOR] * 3, False), ([CLAUDE_BUSY] * 3, True),
                                   ([b"* 1\n" * 4 + CLAUDE_EDITOR, b"* 2\n" * 4 + CLAUDE_EDITOR] * 3, True)):
                screen = self.screen(pane_height="7")
                with (self.subTest(event=event, queued=queued),
                      mock.patch.object(control.Bot, "idle_picture", staticmethod(self.idle_picture)),
                      mock.patch.object(control, "capture", side_effect=[(screen, frame) for frame in frames]),
                      mock.patch.object(control, "send_text", return_value=True) as send):
                    self.api.reset_mock()
                    self.one.queued = None
                    self.advance("started")
                    if event == "permission":
                        self.advance(event)
                    self.handle("follow-up")
                    self.assertEqual(bool(self.one.queued), queued)
                    self.assertEqual(send.called, not queued)

    def test_escape_releases_the_text_queued_behind_the_interrupted_turn(self):
        """Interrupting a turn from the phone is how the owner lets the queued text go first."""
        self.bot.selected = self.one
        self.advance("started")
        screen = self.screen(pane_id="%7", pane_height="4", pane_width="80")
        with (mock.patch.object(control, "capture", return_value=(screen, CLAUDE_BUSY)) as capture,
              mock.patch.object(control, "_tmux", return_value=b"sent\n") as tmux,
              mock.patch.object(control, "send_text", return_value=True) as send):
            self.handle("follow-up")
            ack, = self.requests("sendMessage")
            self.assertEqual(ack["reply_markup"], control.QUEUED_KEYBOARD)
            self.api.return_value = {"result": {"message_id": 72}}
            self.press("screen", 71)

            def interrupt(*_args):
                capture.return_value = screen, CLAUDE_EDITOR
                return b"sent\n"

            tmux.side_effect = interrupt
            self.press_key("Escape", 72)
            self.drain()
        send.assert_called_once()
        self.assertEqual(send.call_args.args[2], "follow-up")

    def test_escape_interrupts_a_working_pane_that_never_holds_still(self):
        """New output between the picture and the tap must not block it, but a new dialog still needs a look."""
        self.bot.selected = self.one
        screen = self.screen(pane_id="%7", pane_height="12", pane_width="80")
        for key, frame, sent in (("Escape", b"new\noutput\n" + CLAUDE_BUSY, True),
                                 ("Enter", b"new\noutput\n" + CLAUDE_BUSY, False),
                                 ("Escape", CODEX_DIALOG, False)):
            with (self.subTest(key=key, sent=sent),
                  mock.patch.object(control, "capture", return_value=(screen, CLAUDE_BUSY)) as capture,
                  mock.patch.object(control, "_tmux", return_value=b"sent\n") as tmux):
                self.advance("started")
                self.show()
                capture.return_value = screen, frame
                self.press_key(key, 71)
                self.assertEqual(tmux.called, sent)

    def test_escape_on_a_moving_pane_refreshes_after_a_new_turn(self):
        """A busy picture may interrupt its own turn, but must show the next turn before that bypass applies."""
        self.bot.selected = self.one
        screen = self.screen(pane_id="%7", pane_height="12", pane_width="80")
        with (mock.patch.object(control, "capture", return_value=(screen, CLAUDE_BUSY)) as capture,
              mock.patch.object(control, "_tmux", return_value=b"sent\n") as tmux):
            self.advance("started")
            self.show()
            self.advance("started")
            capture.return_value = screen, b"new turn\n" + CLAUDE_BUSY
            self.press_key("Escape", 71)
            tmux.assert_not_called()
            edit, = self.requests("editMessageMedia")
            self.assertIn(control.SCREEN_CHANGED, edit["media"]["caption"])
            capture.return_value = screen, b"new output\n" + CLAUDE_BUSY
            self.press_key("Escape", 71)
            tmux.assert_called_once()

    def test_escape_interrupts_the_turn_shown_by_screen_on_an_old_notice(self):
        """Screen on an expired notice can interrupt the pictured turn while its text target stays expired."""
        screen = self.screen(pane_id="%7", pane_height="12", pane_width="80")
        self.receipt(self.one, 11)
        self.advance("started")
        with (mock.patch.object(control, "capture", return_value=(screen, CLAUDE_BUSY)) as capture,
              mock.patch.object(control, "_tmux", return_value=b"sent\n") as tmux):
            self.press("screen", 11)
            self.assertEqual(self.bot.receipts[71].generation, self.bot.receipts[11].generation)
            self.assertFalse(self.bot.receipts[71].accepts)
            capture.return_value = screen, b"new output\n" + CLAUDE_BUSY
            self.press_key("Escape", 71)
            tmux.assert_called_once_with(self.one.origin, control._guarded_input(screen, "send-keys -t %7 Escape"))

    def test_a_request_that_arrives_while_the_answer_is_redrawn_keeps_its_notice(self):
        """Its hook can beat the picture of the closed dialog, and the CLI will not report it again."""
        route = self.event_route()
        screen = self.screen(pane_id="%7", pane_height="12", pane_width="80")
        self.one.origin = replace(self.one.origin, agent="codex")
        self.advance("started")
        with (mock.patch.object(control, "capture", return_value=(screen, CODEX_DIALOG)) as capture,
              mock.patch.object(control, "_tmux", return_value=b"sent\n")):
            notify_service.submit(route, "codex", notify_service.LOCAL_PERMISSION, "make check")
            self.send_notices()

            def redraw(entry, _picture=None):
                capture.return_value = screen, CODEX_BUSY
                notify_service.submit(route, "codex", notify_service.LOCAL_PERMISSION, "make test")
                return control.Picture.capture(entry)

            with mock.patch.object(control, "fresh_picture", side_effect=redraw):
                self.press_key("Enter", 71)
            capture.return_value = screen, CODEX_DIALOG.replace(b"make check", b"make test")
            self.send_notices()
        self.assertIn("make test", self.requests("sendPhoto")[-1]["caption"])
        self.assertEqual(len(self.requests("sendPhoto")), 2)

    def test_a_request_after_a_local_answer_gets_its_own_notice(self):
        """Claude reports no local answer, so the next request of the turn must not wait behind the closed dialog."""
        route = self.event_route()
        screen = self.screen(pane_id="%7", pane_height="12", pane_width="80")
        self.one.origin = replace(self.one.origin, agent="codex")
        self.advance("started")
        with mock.patch.object(control, "capture", return_value=(screen, CODEX_DIALOG)) as capture:
            for detail in ("make check", "make test"):
                capture.return_value = (screen, CODEX_DIALOG.replace(b"make check", detail.encode()))
                self.assertTrue(notify_service.submit(route, "codex", notify_service.LOCAL_PERMISSION, detail))
                self.send_notices()
        self.assertIn("make test", self.requests("sendPhoto")[-1]["caption"])
        self.assertEqual(len(self.requests("sendPhoto")), 2)

    def test_dialog_notice_offers_one_picture_and_a_text_fallback(self):
        """Claude's companion keeps one receipt with the original request, including on upload failure."""
        self.bot.connected = True
        route = self.event_route()
        screen = self.screen(pane_id="%7", pane_height="12", pane_width="80")
        menu = ("Bash command\n  make <check>\nDo you want to proceed?\n"
                "❯ 1. Yes\n  2. No\nEnter to select\nEsc to cancel\n").encode()
        for upload in (True, False):
            with (self.subTest(upload=upload),
                  mock.patch.object(control, "capture", return_value=(screen, menu)),
                  mock.patch.object(control.time, "sleep"),
                  mock.patch.object(notify, "bot_request", return_value={"result": {"message_id": 88}}) as fallback):
                self.api.reset_mock()
                self.api.return_value = {"result": {"message_id": 71}} if upload else None
                self.advance("started")
                self.assertTrue(notify_service.submit(route, "claude", notify_service.CLAUDE_PERMISSION, "make <check>"))
                self.assertTrue(notify_service.submit(route, "claude", "permission", ""))
                self.send_notices()
                self.assertTrue(notify_service.submit(route, "claude", "permission", ""))
                self.send_notices()
                photo, = self.requests("sendPhoto")
                self.assertIn("make &lt;check&gt;", photo["caption"])
                self.assert_picture_keyboard(photo)
                if upload:
                    fallback.assert_not_called()
                    self.assertIs(self.bot.receipts[71].entry, self.one)
                else:
                    fallback.assert_called_once()
                    self.assertIn("make &lt;check&gt;", fallback.call_args.args[2]["text"])
                    self.assertEqual(fallback.call_args.args[2]["reply_markup"],
                                     notify.inline_keyboard(notify.SCREEN_BUTTON))

    def test_screen_and_menu_keep_the_matching_questions_caption(self):
        """Screen and session selection keep the question after a local selection move and drop a replaced question."""
        self.one.origin = replace(self.one.origin, agent="codex")
        screen = self.screen(pane_id="%7", pane_height="12", pane_width="80")
        question = "Choose a plan\n› Test\n  Build\nEnter to select\nEsc to cancel".encode()
        detail = "Which plan?\n1. Test"
        with (mock.patch.object(control, "capture", return_value=(screen, question)) as capture,
              mock.patch.object(control, "pane_fields", return_value=screen.fields),
              mock.patch.object(notify, "bot_request", return_value={"result": {"message_id": 88}})):
            self.advance("started")
            self.api.return_value = None
            with self.service.lock:
                self.service.queue_dialog_locked(self.one, "codex", notify_service.LOCAL_QUESTION,
                                                 detail, "displayed project")
            self.send_notices()
            self.api.return_value = {"result": {"message_id": 71}}
            moved = question.replace("› Test\n  Build".encode(), "  Test\n› Build".encode())
            capture.return_value = screen, moved
            for button in ("screen", f"select:{self.one.session_id}"):
                self.press(button, 88)
                caption = self.assert_photo(moved, screen)
                self.assertIn("Question in the terminal", caption)
                self.assertIn(detail, caption)
                self.assertIn("displayed project", caption)

            capture.return_value = screen, CODEX_DIALOG
            self.press("screen", 88)
            caption = self.assert_photo(CODEX_DIALOG, screen)
            self.assertNotIn(detail, caption)
            self.assertNotIn("displayed project", caption)

    def test_dialog_reply_pastes_then_updates_the_same_picture(self):
        """A question or native form keeps the answer in its field until Enter is tapped."""
        self.bot.selected = self.two
        route = self.event_route()
        screen = self.screen(pane_id="%7", pane_height="12", pane_width="80")
        empty = b"Preference\nType an answer here\n\nEnter to select\nEsc to cancel"
        filled = empty.replace(b"Type an answer here", b"hello world")
        for agent, signal in (("claude", notify_service.CLAUDE_QUESTION),
                              ("codex", notify_service.LOCAL_QUESTION),
                              ("claude", "terminal-input")):
            with (self.subTest(agent=agent, signal=signal),
                  mock.patch.object(control.time, "sleep"),
                  mock.patch.object(control, "capture", return_value=(screen, empty)) as capture,
                  mock.patch.object(control, "_tmux", side_effect=[b"", b"sent\n", b"", b"sent\n"]) as tmux):
                self.api.reset_mock()
                self.one.origin = replace(self.one.origin, agent=agent)
                self.advance("started")
                detail = "Plan\nWhich plan?\n• First"
                self.assertTrue(notify_service.submit(route, agent, signal, detail))
                if signal == "terminal-input":
                    self.assertTrue(notify_service.submit(route, agent, "input", ""))
                self.send_notices()
                photo, = self.requests("sendPhoto")
                self.assertIn(detail, photo["caption"])
                self.assertIn(f"one · {self.one.session_id}", photo["caption"])
                capture.side_effect = [(screen, empty)] * 2 + [(screen, filled)] * 4
                self.handle("hello world", reply=71)
                load, commit, delete = tmux.call_args_list
                self.assertEqual(load.kwargs["data"], b"hello world")
                self.assertIn("paste-buffer -dpr", commit.args[1][-2])
                self.assertNotIn("send-keys", commit.args[1][-2])
                self.assertEqual(delete.args[1][0], "delete-buffer")
                edit, = self.requests("editMessageMedia")
                self.assertEqual(edit["message_id"], 71)
                self.assertIn(detail, edit["media"]["caption"])
                self.assertEqual(edit["screen"], screen_image.render(filled, 80, 12))
                self.assert_picture_keyboard(edit)
                self.assertIs(self.bot.selected, self.two)
                capture.side_effect = None
                capture.return_value = screen, filled
                self.press_key("Enter", 71)
                self.assertIn("send-keys -t %7 Enter", tmux.call_args.args[1][-2])
                self.assertIn(detail, self.requests("editMessageMedia")[-1]["media"]["caption"])

    def test_dialog_reply_refreshes_a_changed_frame_and_reports_ignored_paste(self):
        """A stale reply never enters the pane, and a menu that ignores paste shows why."""
        self.one.origin = replace(self.one.origin, agent="codex")
        self.bot.selected = self.one
        screen = self.screen(pane_id="%7", pane_height="12", pane_width="80")
        newer = CODEX_DIALOG.replace(b"make check", b"make test")
        with (mock.patch.object(control.time, "sleep"),
              mock.patch.object(control, "capture", return_value=(screen, CODEX_DIALOG)) as capture,
              mock.patch.object(control, "_tmux", side_effect=[b"", b"", b"", b"sent\n", b""]) as tmux):
            self.show()
            self.assertIn(f"🖥️ <b>Screen · 🟢 Codex</b>\none · {self.one.session_id}",
                          self.requests("sendPhoto")[0]["caption"])
            capture.side_effect = [(screen, CODEX_DIALOG)] + [(screen, newer)] * 2
            self.handle("my answer", reply=71)
            self.assertEqual([call.args[1][0] for call in tmux.call_args_list], ["load-buffer", "delete-buffer"])
            first, = self.requests("editMessageMedia")
            self.assertEqual(first["message_id"], 71)
            self.assertIn("resend your reply", first["media"]["caption"])
            capture.side_effect = None
            capture.return_value = screen, newer
            self.handle("my answer", reply=71)
            _, second = self.requests("editMessageMedia")
            self.assertEqual(second["message_id"], 71)
            self.assertIn("The dialog took no text.", second["media"]["caption"])

    def test_replies_sent_during_a_dialog_edit_do_not_start_an_editor_turn(self):
        """Only later replies to the editor may start a turn, so a closed dialog must explain what was withheld."""
        self.bot.selected = self.one
        screen = self.screen(pane_id="%7", pane_height="12", pane_width="80", cursor_y="1")

        for action in ("key", "reply", "scrolled reply", "refresh"):
            with (self.subTest(action=action),
                  mock.patch.object(control.time, "time", return_value=100.5) as clock,
                  mock.patch.object(control, "capture", return_value=(screen, CODEX_DIALOG)) as capture,
                  mock.patch.object(control, "_tmux") as tmux,
                  mock.patch.object(self.bot, "accept_text") as accept):
                self.api.reset_mock()

                def request(_token, method, _body, **_kwargs):
                    if method == "editMessageMedia":
                        clock.return_value = max(103.5, clock.return_value)
                    return {"result": {"message_id": 72 if method == "sendMessage" else 71}}

                self.api.side_effect = request
                self.show()
                if action == "key":
                    def close_dialog(*_args):
                        capture.return_value = screen, CLAUDE_EDITOR
                        return b"sent\n"

                    tmux.side_effect = close_dialog
                    self.press_key("Enter", 71)
                else:
                    capture.return_value = screen, CLAUDE_EDITOR
                    if action in ("reply", "scrolled reply"):
                        if action == "scrolled reply":
                            self.bot.receipts[71] = replace(self.bot.receipts[71], scroll=3)
                        self.handle("answer", reply=71)
                    else:
                        self.press("refresh", 71)

                edit, = self.requests("editMessageMedia")
                self.assertEqual(edit["message_id"], 71)
                self.assertFalse(self.bot.receipts[71].picture.dialog)
                if action in ("reply", "scrolled reply"):
                    tmux.assert_not_called()
                    self.assertIn("The dialog closed. Nothing was sent. 💤 Idle. Reply with text for this session.",
                                  edit["media"]["caption"])
                    self.assertNotIn("resend your reply", edit["media"]["caption"])
                clock.return_value = 105.5
                self.press("refresh", 71)
                for date in (102, 103):
                    self.handle("answer", reply=71, date=date)
                accept.assert_not_called()
                refusals = self.requests("sendMessage")
                self.assertEqual(len(refusals), 2)
                for refusal in refusals:
                    self.assertEqual(refusal["text"], "The dialog closed before your reply arrived. Nothing was sent. "
                                     "Reply again to send it as a new message.")
                    self.assertEqual(refusal["reply_markup"], SCREEN_KEYBOARD)
                self.handle("new request", reply=71, date=104)
                accept.assert_called_once_with(self.one, "new request", self.message_id,
                                               generation=self.one.generation)

    def test_dialog_replies_refuse_unsafe_paste_and_unanchored_text(self):
        """Menu shortcuts and unverified replies must stay out of the pane."""
        self.one.origin = replace(self.one.origin, agent="codex")
        self.bot.selected = self.one
        self.advance("terminal-permission")
        for flag, value, reason in (("0", "text", "bracketed paste disabled"),
                                    ("", "one\ntwo", "only one line"),
                                    ("1", " !run", "reserved"),
                                    ("1", " /screen extra", "reserved"),
                                    ("1", "\x1btext", "control characters"),
                                    ("1", "x" * 4097, "too long")):
            with (self.subTest(flag=flag, reason=reason),
                  mock.patch.object(control.time, "sleep"),
                  mock.patch.object(control, "capture", return_value=(self.screen(bracket_paste_flag=flag), CODEX_DIALOG)),
                  mock.patch.object(control, "_tmux") as tmux):
                self.show()
                self.handle(value, reply=71)
                self.assertIn(reason, self.requests("sendMessage")[-1]["text"])
                tmux.assert_not_called()

        self.advance("terminal-input")
        self.one.origin = replace(self.one.origin, agent="claude")
        with (mock.patch.object(control, "capture", return_value=(self.screen(), b"Form field")),
              mock.patch.object(control, "send_text") as send):
            self.handle("answer without a reply")
        self.assertIn("reply to the picture", self.requests("sendMessage")[-1]["text"])
        self.assertIs(self.one.turn, notify_service.Turn.DIALOG)
        send.assert_not_called()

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
                        self.press("screen", 12)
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
                        self.press("screen", 12)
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
