"""Exercise Telegram control without live credentials, network or user tmux."""
from contextlib import ExitStack
from dataclasses import asdict
import json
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

from agent_box import notify, notify_service, paths, sessions, telegram_control as control
from agent_box.config import Config


class TelegramControlTests(unittest.TestCase):
    def setUp(self):
        self.service = notify_service.Service()
        self.api = mock.Mock(return_value={"ok": True, "result": {"message_id": 71}})
        self.bot = control.Bot(self.service, "fake", -101, 202, "", request=self.api)
        self.service.bots[("fake", -101, 202, "")] = self.bot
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

    def handle(self, value, **kwargs):
        self.bot.handle(self.update(value, **kwargs), started=0)

    def receipt(self, entry, message_id, *, screen=None, prompt=None):
        self.bot.remember(message_id, control.Receipt(
            entry, entry.generation, time.monotonic() + 150, screen, prompt,
        ))

    def screen(self, **overrides):
        fields = dict.fromkeys(control._FORMATS, "0")
        fields.update(session_activity="10", bracket_paste_flag="1")
        return control.Screen(fields | overrides, b"editor")

    def completion(self, fields, frames):
        with (mock.patch.object(control, "pane_fields", return_value=fields),
              mock.patch.object(control, "read_screen", side_effect=frames),
              mock.patch.object(self.service.stopped, "wait", return_value=False)):
            remember = self.service.notice_receipt(
                self.one, "finished", self.one.generation, None, (time.monotonic(), 11),
            )
        remember(11)
        remember(12)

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

    def test_poll_discards_backlog_and_duplicate_updates(self):
        """Starting or reconnecting consumes the backlog without executing commands."""
        queued = self.update("/sessions")
        valid = self.update("/help", date=int(time.time()) + 2)
        reconnect = self.update("/sessions")
        offsets = []

        def request(_token, method, body, **_kwargs):
            self.assertEqual(method, "getUpdates")
            offsets.append(body["offset"])
            if len(offsets) == 4:
                self.service.stopped.set()
            answers = [[queued], [valid, valid], None, [reconnect]]
            result = answers[len(offsets) - 1]
            return {"result": result} if result is not None else None

        self.bot.request = request
        with (mock.patch.object(self.bot, "handle", wraps=self.bot.handle) as handle,
              mock.patch.object(self.bot, "say") as say,
              mock.patch.object(self.service.stopped, "wait", return_value=False)):
            self.bot.poll()
        self.assertEqual(offsets, [-1, queued["update_id"] + 1, valid["update_id"] + 1, -1])
        handle.assert_called_once()
        say.assert_called_once_with(control.HELP)

    def test_retired_and_expired_notice_cannot_select_a_different_pane(self):
        """An expired receipt or a reused session name keeps the old launch identity."""
        self.bot.selected = self.two
        self.bot.remember(12, control.Receipt(self.one, 0, time.monotonic() - 1, object()))
        self.receipt(self.one, 13, screen=object())
        with mock.patch.object(control, "send_text") as send:
            self.handle("expired", reply=12)
            self.registration("one")
            self.handle("replaced", reply=13)
            send.assert_not_called()

    def test_reply_precedence_and_consumption_across_parts(self):
        """Every report part points to its origin, and one successful input consumes them all."""
        self.bot.selected = self.two
        screen = self.screen()
        self.completion(screen.fields, [screen, screen])
        with (mock.patch.object(control, "read_screen", return_value=screen),
              mock.patch.object(control, "_tmux", side_effect=[b"", b"sent\n", b""]) as tmux):
            self.handle("unknown reply", reply=31)
            self.handle("prompt for the first pane", reply=12)
            self.handle("again", reply=11)
        self.assertEqual([call.args[0] for call in tmux.call_args_list], [self.one.origin] * 3)
        self.assertEqual(tmux.call_args_list[0].kwargs["data"], b"prompt for the first pane")
        self.assertIsNone(self.one.turn)

    def test_unsettled_notice_requires_a_new_screen_reply(self):
        """A failed initial frame capture retains the completion, with text authorized by a later screen."""
        self.bot.selected = self.two
        initial = self.screen()
        current = control.Screen(initial.fields, b"redrawn")
        self.completion(initial.fields, [initial, current])
        self.assertIsNone(self.bot.receipts[11].screen)
        with (mock.patch.object(control, "capture", return_value=(current, b"current editor")) as capture,
              mock.patch.object(control, "pane_fields", return_value=current.fields),
              mock.patch.object(control, "read_screen", return_value=current),
              mock.patch.object(control, "_tmux", side_effect=[b"", b"sent\n", b""]) as tmux):
            self.handle("too early", reply=11)
            self.assertIn(control.REFRESH, self.api.call_args.args[2]["text"])
            self.handle("/screen", reply=11)
            capture.assert_called_once_with(self.one)
            self.assertIn("Reply with text.", self.api.call_args.args[2]["text"])
            self.handle("another stale reply", reply=12)
            tmux.assert_not_called()
            self.handle("fresh", reply=71)
            self.handle("already used", reply=71)
        self.assertEqual([call.args[1][0] for call in tmux.call_args_list],
                         ["load-buffer", "if-shell", "delete-buffer"])
        self.assertEqual(tmux.call_args_list[0].kwargs["data"], b"fresh")

    def test_screen_refresh_requires_untouched_live_editor(self):
        """A refresh cannot grant text after local input, pane changes, a prompt or expiry."""
        self.bot.selected = self.one
        for case, fields in [
            ("local input", {"session_activity": "12"}),
            ("attached", {"session_attached": "1"}),
            ("replacement", {"pane_id": "%5"}),
            ("copy mode", {"pane_in_mode": "1"}),
            ("paste disabled", {"bracket_paste_flag": "0"}),
            ("native prompt", {}),
            ("expired", {}),
        ]:
            with self.subTest(case=case):
                old = self.screen()
                self.completion(old.fields, [old, old])
                if case == "expired":
                    self.one.turn.expires = time.monotonic() - 1
                if case == "native prompt":
                    self.one.prompt = object()
                new = self.screen(**fields)
                with (mock.patch.object(control, "capture", return_value=(new, b"visible")),
                      mock.patch.object(control, "pane_fields", return_value=new.fields),
                      mock.patch.object(control, "send_text") as send):
                    self.handle("/screen")
                    self.assertIn("Input is unavailable", self.api.call_args.args[2]["text"])
                    self.handle("text", reply=71)
                    send.assert_not_called()
                self.one.prompt = None

    def test_screen_reply_stays_bound_to_its_generation(self):
        """A new turn invalidates both the earlier screen and the original notification."""
        old = self.screen()
        self.completion(old.fields, [old, old])
        with mock.patch.object(control, "capture", return_value=(self.screen(), b"ready")):
            self.handle("/screen", reply=11)
        self.one.generation += 1
        with (mock.patch.object(control, "capture") as capture,
              mock.patch.object(control, "send_text") as send):
            self.handle("/screen", reply=12)
            self.handle("previous turn", reply=71)
            capture.assert_not_called()
            send.assert_not_called()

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
        self.completion(screen.fields, [screen, screen])
        with (mock.patch.object(control, "capture", return_value=(screen, b"editor")),
              mock.patch.object(control, "read_screen", return_value=screen),
              mock.patch.object(control, "_tmux", side_effect=[b"", b"sent\n", b""]) as tmux):
            self.handle("/screen", reply=11)
            self.assertIn("Reply with text (one line only).", self.api.call_args.args[2]["text"])
            for value in ("first\nsecond", "trailing newline\n", "first\u2028second", "escape\x1b", "return\r"):
                with self.subTest(value=value):
                    self.handle(value, reply=71)
                    tmux.assert_not_called()
                    self.assertIs(self.one.turn.screen, screen)
            self.handle("$(echo literal); quoted", reply=71)
        self.assertEqual([call.args[1][0] for call in tmux.call_args_list],
                         ["load-buffer", "if-shell", "delete-buffer"])
        self.assertEqual(tmux.call_args_list[0].kwargs["data"], b"$(echo literal); quoted")
        self.assertIsNone(self.one.turn)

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
        with TemporaryDirectory() as tmp, notify_service._listener(
            Path(tmp) / "events", socket.SOCK_STREAM,
        ) as listener:
            worker = Thread(target=self.service.receive_events, args=(listener,), daemon=True)
            worker.start()
            try:
                for key, agent in [(token + notify_service.INHERITED_ROUTE_SUFFIX, "claude"), (token, "codex")]:
                    notify_service.submit({
                        notify_service.ROUTE_ENV: key, notify_service.SOCKET_ENV: listener.getsockname(),
                    }, agent, "finished", "reply")
                    job = self.service.deliveries.get(timeout=2)
                    self.assertEqual(job[0].origin.target, "")
                    self.service.deliveries.task_done()
            finally:
                self.service.stopped.set()
                worker.join(2)
        self.assertEqual(self.one.generation, 0)
        with mock.patch.object(control, "send_text") as send:
            self.handle("never use the selected pane", reply=11)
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
                with mock.patch.object(control, "pane_fields", return_value={"live": "1"}):
                    self.handle(response, reply=61)
                    self.handle(response, reply=62)
                    self.handle(response, reply=62)
                self.assertEqual(json.loads(hook.recv(1024)), expected)
                self.assertEqual(hook.recv(1), b"")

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
                entry, _, kind, _, _, generation, prompt, received = job
                self.service.deliveries.task_done()
                self.assertEqual(kind, "native-permission")

                route = {notify_service.ROUTE_ENV: token, notify_service.SOCKET_ENV: listener.getsockname()}
                notify_service.submit(route, "claude", "permission", "")
                self.assertTrue(self.service.deliveries.empty())
                self.assertIs(entry.prompt, prompt)
                self.assertEqual(entry.generation, generation)
                with mock.patch.object(control, "pane_fields", return_value={"live": "1"}):
                    self.service.notice_receipt(entry, kind, generation, prompt, received)(11)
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
        """Passive output preserves origin routing, and only a fresh frame sends literal input."""
        script = (
            "import os,sys,time,tty; tty.setraw(0); os.write(1,b'\\x1b[?2004hREADY')\n"
            "while not os.path.exists(sys.argv[1]+'.same'): time.sleep(.02)\n"
            "os.write(1,b'\\rREADY')\n"
            "while not os.path.exists(sys.argv[1]+'.redraw'): time.sleep(.02)\n"
            "os.write(1,b'\\r\\nUPDATED')\n"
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
                        completion = (time.monotonic(), int(screen.fields["session_activity"]) + 1)
                        with mock.patch.object(self.service.stopped, "wait", return_value=False):
                            remember = self.service.notice_receipt(
                                self.one, "finished", self.one.generation, None, completion,
                            )
                        remember(11)
                        remember(12)
                        self.assertEqual(self.bot.receipts[11].screen, screen)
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
                        self.wait_screen(b"UPDATED")
                        self.bot.selected = self.two
                        self.handle("stale direct reply", reply=11)
                        self.assertIn(control.REFRESH, self.api.call_args.args[2]["text"])
                        self.handle("/screen", reply=11)
                        self.assertIn("Reply with text.", self.api.call_args.args[2]["text"])
                        self.assertIn("UPDATED", self.api.call_args.args[2]["text"])
                        self.handle("stale report part", reply=12)
                        self.assertFalse(output.exists())
                        value = '$(echo literal); "quoted" \\ paths'
                        if screen.single_line_only:
                            self.handle(value + "\nsecond line", reply=71)
                            self.assertIn("with one line", self.api.call_args.args[2]["text"])
                            self.assertFalse(output.exists())
                        else:
                            value += "\nsecond line"
                        self.handle(value, reply=71)
                        self.wait_screen(b"RECEIVED")
                        self.assertEqual(output.read_bytes(), b"\x1b[200~" + value.encode() + b"\x1b[201~\r")
                        self.assertIsNone(self.one.turn)
                        self.assertIsNotNone(control._tmux(self.one.origin, (
                            "respawn-pane", "-k", "-t", screen.fields["pane_id"], sys.executable,
                            "-c", script, str(output),
                        )))
                        self.assertIsNone(control.read_screen(self.one))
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
