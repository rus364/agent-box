from email.parser import BytesParser
import io
import json
import os
import signal
import tempfile
import unittest
import urllib.error
from pathlib import Path
from unittest import mock

from agent_box import cli, notify, notify_service, runtime
from agent_box.config import Config


class NotifyLogicTests(unittest.TestCase):
    def _codex_rollout(self, **metadata) -> Path:
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        path = root / "rollout.jsonl"
        path.write_text(json.dumps({"type": "session_meta", "payload": metadata}) + "\n")
        return path

    def _codex_requests(
        self, detail: str, *, responses: list[object] | None = None,
        project: str = "example", transcript: Path | None = None,
    ) -> list[tuple[str, dict]]:
        """Run the real Codex notifier and capture serialized Telegram requests."""
        sent: list[tuple[str, dict]] = []
        outcomes = iter(responses or [b'{"ok": true}'])

        class Response(io.BytesIO):
            def __enter__(self):
                return self

            def __exit__(self, *args):
                self.close()

        def send_response(request, **_kwargs):
            sent.append((request.full_url.rsplit("/", 1)[-1], json.loads(request.data.decode())))
            outcome = next(outcomes, b'{"ok": true}')
            if isinstance(outcome, BaseException):
                raise outcome
            return Response(outcome)

        with (
            mock.patch.object(notify, "load_credentials", return_value=("secret-token", "chat")),
            mock.patch.object(notify.urllib.request, "urlopen", side_effect=send_response),
        ):
            notify.notify_codex(json.dumps({
                "hook_event_name": "Stop",
                "cwd": f"/work/{project}",
                "transcript_path": str(transcript or self._codex_rollout(source="cli")),
                "last_assistant_message": detail,
            }))
        return sent

    def _codex_oversized_notice(self, project: str = "example") -> str:
        return (
            f"✅ <b>Turn finished · 🟢 Codex</b>\n{project}\n"
            "Full report was too large for bounded Telegram delivery."
        )

    def _claude_notices(self, payload, *, off=False):
        return [body["text"] for _method, body in self._claude_requests(payload, off=off)]

    def _claude_requests(self, payload, *, off=False):
        """Run the real Claude hook with a local Telegram sink."""
        sent = []

        class Response(io.BytesIO):
            def __enter__(self):
                return self

            def __exit__(self, *args):
                self.close()

        def send_response(request, **_kwargs):
            sent.append((
                request.full_url.rsplit("/", 1)[-1],
                json.loads(request.data.decode()),
            ))
            return Response(b'{"ok": true}')

        env = {notify.NOTIFY_OFF_ENV: "1"} if off else {}
        with (
            mock.patch.dict(os.environ, env, clear=True),
            mock.patch.object(notify, "load_credentials", return_value=("token", "chat")),
            mock.patch.object(notify.urllib.request, "urlopen", side_effect=send_response),
            mock.patch.object(notify.sys, "stdin", io.StringIO(json.dumps(payload))),
        ):
            notify.notify_claude()
        return sent

    def test_html_escaping(self):
        text = notify.telegram_notice("💬", "Claude", "a<b>&", "Waiting & ready")
        self.assertEqual(text, "💬 <b>Waiting &amp; ready · 🟠 Claude</b>\na&lt;b&gt;&amp;")

    def test_notice_header_keeps_kind_and_cli_visible_and_bounds_the_caption(self):
        """The header identifies each CLI and keeps the session and action hint under the caption limit."""
        for agent, circle in (("Claude", "🟠"), ("Codex", "🟢"), ("Antigravity", "🟣"), ("MiniMax", "🔴"), ("Freehand", "🔵")):
            with self.subTest(agent=agent):
                caption = notify.event_notice(agent, "project<", "terminal-question", "&" * 1024,
                                              session_id="a1b2c3d4e5f6", caption=True, note="Tap Enter.")
                heading, project, detail, note = notify.html.unescape(caption).splitlines()
                self.assertEqual(heading, f"❓ <b>Question in the terminal · {circle} {agent}</b>")
                self.assertEqual(project, "project< · a1b2c3d4e5f6")
                self.assertTrue(detail.endswith("…"))
                self.assertEqual(note, "Tap Enter.")
                self.assertEqual(len(notify.html.unescape(caption.replace("<b>", "").replace("</b>", ""))), 1024)

    def test_project_from_cwd(self):
        self.assertEqual(notify.notify_project("/tmp/my-project"), "my-project")
        self.assertEqual(notify.notify_project("/"), "unknown")
        self.assertEqual(notify.notify_project(""), "unknown")

    def test_parse_payload_bad_json(self):
        self.assertEqual(notify.parse_payload("not json"), {})
        self.assertEqual(notify.parse_payload("[]"), {})
        self.assertEqual(notify.parse_payload('{"a": 1}'), {"a": 1})

    def test_hook_install_and_remove_roundtrip(self):
        """Turn boundaries must share Claude's user-owned hook lists without taking them over."""
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "settings.json"
            user = {"hooks": [{"type": "command", "command": "user-start"}]}
            original = {"hooks": {"UserPromptSubmit": [user]}}
            path.write_text(json.dumps(original))
            notify.install_claude_notify_hooks(path)
            notify.install_claude_notify_hooks(path)
            hooks = json.loads(path.read_text())["hooks"]
            self.assertEqual(hooks["UserPromptSubmit"], [user, notify.hook_entry()])
            self.assertIn("Stop", hooks)
            notify.remove_claude_notify_hooks(path)
            self.assertEqual(json.loads(path.read_text()), original)

    def test_turn_starts_forward_no_prompt_or_standalone_notice(self):
        """Only a foreground launch can invalidate queued input. Prompts never leave the CLI."""
        route = {notify_service.ROUTE_ENV: "a" * 64, notify_service.SOCKET_ENV: "/fixture/events.sock"}
        payload = {"hook_event_name": "UserPromptSubmit", "prompt": "private"}
        with (mock.patch.dict(os.environ, route, clear=True),
              mock.patch.object(notify_service, "submit") as submit,
              mock.patch.object(notify, "_render_event") as render):
            def invoke(data):
                with mock.patch.object(notify.sys, "stdin", io.StringIO(json.dumps(data))):
                    notify.notify_claude()
                notify.notify_codex(json.dumps(data))

            invoke(payload)
            invoke(payload | {"agent_id": "child"})
            background = str(self._codex_rollout(source="background"))
            notify.notify_codex(json.dumps(payload | {"transcript_path": background}))
            os.environ[notify.NOTIFY_OFF_ENV] = "1"
            invoke(payload)
            os.environ.clear()
            invoke(payload)
        self.assertEqual(submit.call_args_list, [mock.call(route, "claude", "started", ""),
                                                 mock.call(route, "codex", "started", "")])
        render.assert_not_called()

    def test_hook_install_preserves_unrelated_settings(self):
        import json
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "settings.json"
            path.write_text(json.dumps({"model": "opus", "hooks": {"PreToolUse": [{"matcher": "Bash", "hooks": []}]}}))
            notify.install_claude_notify_hooks(path)
            settings = json.loads(path.read_text())
            self.assertEqual(settings["model"], "opus")
            self.assertIn("PreToolUse", settings["hooks"])

    def test_dialog_hooks_submit_signals_without_waiting_or_answering(self):
        """A foreground hook reports its question or command and lets the TUI open the dialog."""
        route = {notify_service.ROUTE_ENV: "a" * 64, notify_service.SOCKET_ENV: "/fixture/events"}
        question = {"tool_input": {"questions": [{"header": "Plan", "question": "Which?",
                                                   "options": [{"label": "First"}, {"label": "Second"}]}]}}
        caption = "Plan\nWhich?\n• First\n• Second"
        for agent, event, kind, args, detail in (
            ("claude", "PreToolUse", notify_service.CLAUDE_QUESTION, {"tool_name": "AskUserQuestion", **question}, caption),
            ("claude", "PermissionRequest", notify_service.CLAUDE_PERMISSION,
             {"tool_name": "Bash", "tool_input": {"command": "make check"}}, 'Bash\n{"command": "make check"}'),
            ("claude", "Elicitation", "terminal-input",
             {"message": "Preferences?", "requested_schema": {"type": "object", "properties": {
                 "count": {"type": "integer"}, "language": {"enum": ["English", "Spanish"]},
             }}}, "Preferences?"),
            ("codex", "PreToolUse", notify_service.LOCAL_QUESTION, {"tool_name": "request_user_input", **question}, caption),
            ("codex", "PermissionRequest", notify_service.LOCAL_PERMISSION, {"tool_input": {"command": "make check"}}, "make check"),
        ):
            with self.subTest(agent=agent, event=event):
                payload = json.dumps({"hook_event_name": event, **args})
                invoke = notify.notify_claude if agent == "claude" else notify.notify_codex
                for env in ({}, notify_service.route_environment(route, inherited=True),
                            {**route, notify.NOTIFY_OFF_ENV: "1"}, route):
                    with (mock.patch.dict(os.environ, env, clear=True),
                          mock.patch.object(notify.sys, "stdin", io.StringIO(payload)),
                          mock.patch.object(notify.sys, "stdout", io.StringIO()) as output,
                          mock.patch.object(notify_service, "submit") as submit):
                        invoke()
                    self.assertEqual(output.getvalue(), "")
                    if env == route:
                        submit.assert_called_once_with(route, agent, kind, detail)
                    else:
                        submit.assert_not_called()

    def test_apply_replaces_waiting_dialog_hooks_and_preserves_custom_handlers(self):
        """Only the formerly owned Claude handlers are replaced with signals."""
        from agent_box.claude_settings import reconcile_hook_entries
        from agent_box.codex_settings import DIALOG_HOOKS

        with tempfile.TemporaryDirectory() as tmp:
            claude, codex = (Path(tmp) / name for name in ("settings.json", "hooks.json"))
            custom = {"type": "command", "command": "user-permission"}
            waiting = notify.hook_entry()
            waiting["hooks"][0]["timeout"] = 37
            waiting["hooks"].append(custom)
            claude.write_text(json.dumps({"hooks": {"PermissionRequest": [waiting], "Elicitation": [waiting]}}))
            reconcile_hook_entries(claude, {}, [], claude_notify=True, telegram_control=True)
            hooks = json.loads(claude.read_text())["hooks"]
            self.assertEqual(hooks["PermissionRequest"], [{"hooks": [custom]}, notify.hook_entry()])
            self.assertEqual(hooks["PreToolUse"], [notify.hook_entry("AskUserQuestion")])
            self.assertEqual(hooks["Elicitation"], [{"hooks": [custom]}, notify.hook_entry()])

            reconcile_hook_entries(codex, {}, [], codex_notify=True, telegram_control=True)
            hooks = json.loads(codex.read_text())["hooks"]
            self.assertEqual({event: hooks[event] for event in DIALOG_HOOKS},
                             {event: [hook] for event, hook in DIALOG_HOOKS.items()})
            reconcile_hook_entries(codex, {}, [], codex_notify=True, telegram_control=False)
            self.assertEqual(set(json.loads(codex.read_text())["hooks"]), {"UserPromptSubmit", "Stop"})

    def test_claude_sends_only_foreground_actionable_notifications(self):
        """Print-mode permission checks, idle redraws and child prompts must stay quiet."""
        base = {"cwd": "/work/project", "message": "private tool input"}
        for payload in (
            {"hook_event_name": "PermissionRequest"},
            {"hook_event_name": "Notification", "notification_type": "idle_prompt"},
            {"hook_event_name": "Notification", "notification_type": "auth_success"},
            {"hook_event_name": "Notification", "notification_type": "permission_prompt", "agent_id": "child"},
        ):
            with self.subTest(payload=payload):
                self.assertEqual(self._claude_notices(base | payload), [])
        for kind, expected in (("permission_prompt", "Permission required"), ("elicitation_dialog", "Waiting for input")):
            payload = base | {"hook_event_name": "Notification", "notification_type": kind}
            with self.subTest(kind=kind):
                notice, = self._claude_notices(payload)
                self.assertIn(expected, notice)
                self.assertNotIn("private tool input", notice)
                self.assertEqual(self._claude_notices(payload, off=True), [])

    def test_claude_root_can_have_agent_type_but_children_cannot_send_results(self):
        """A named root can finish or fail while its native subagents remain silent."""
        for event, expected in (("Stop", "Turn finished"), ("StopFailure", "API unavailable")):
            payload = {"hook_event_name": event, "agent_type": "custom-root", "error": "API unavailable"}
            with self.subTest(event=event):
                notice, = self._claude_notices(payload)
                self.assertIn(expected, notice)
                self.assertEqual(self._claude_notices(payload | {"agent_id": "child"}), [])

    def test_claude_stop_sends_the_assistant_message_as_rich_markdown(self):
        sent = self._claude_requests({
            "hook_event_name": "Stop", "cwd": "/work/project", "background_tasks": [],
            "last_assistant_message": "## Done\n\n- Fixed `notify.py`\n- Ran the tests\n",
        })
        self.assertEqual(sent, [("sendRichMessage", {
            "chat_id": "chat",
            "rich_message": {"markdown": (
                "✅ **Turn finished · 🟠 Claude**\nproject\n\n"
                "## Done\n\n- Fixed `notify.py`\n- Ran the tests"
            )},
        })])

    def test_claude_stop_without_a_message_still_reports_completion(self):
        for message in ("", "   \n  ", None):
            with self.subTest(message=message):
                self.assertEqual(self._claude_notices({
                    "hook_event_name": "Stop", "cwd": "/work/project",
                    "background_tasks": [], "last_assistant_message": message,
                }), ["✅ <b>Turn finished · 🟠 Claude</b>\nproject"])

    def test_claude_stop_message_is_sanitized_like_any_model_output(self):
        sent = self._claude_requests({
            "hook_event_name": "Stop", "cwd": "/work/project", "background_tasks": [],
            "last_assistant_message": "<b>bold</b> and tg://resolve",
        })
        markdown = sent[0][1]["rich_message"]["markdown"]
        self.assertNotIn("<b>", markdown)
        self.assertNotIn("tg://", markdown)

    def test_codex_stops_without_a_rollout_are_silent(self):
        """A null or omitted transcript path silences background turns regardless of their output."""
        for detail in ('{"suggestions":[]}', "Finished"):
            payload = {"hook_event_name": "Stop", "last_assistant_message": detail}
            with self.subTest(detail=detail), mock.patch.object(notify, "emit") as emit:
                notify.notify_codex(json.dumps(payload))
                notify.notify_codex(json.dumps(payload | {"transcript_path": None}))
                emit.assert_not_called()

    def test_codex_background_sources_are_silent_even_with_a_rollout(self):
        """Feature turns stay silent even when they run under an interactive client."""
        for metadata in (
            {"source": "vscode", "thread_source": {"feature": "ambient_suggestions"}},
            {"thread_source": {"feature": "another_feature"}},
            {"thread_source": {"type": "feature", "name": "ambient_suggestions"}},
            {"source": "background"},
            {"source": {"subagent": "review"}},
        ):
            with self.subTest(metadata=metadata):
                path = self._codex_rollout(**metadata)
                with path.open("a") as stream:
                    stream.write('{"type":"response_item"}\n')
                self.assertEqual(self._codex_requests("Finished", transcript=path), [])

    def test_codex_user_replies_can_contain_suggestion_json(self):
        """Only the rollout header identifies the turn, even when a reply resembles internal output."""
        detail = '{"suggestions":[]}'
        for metadata in (
            {"source": "cli", "thread_source": "user"},
            {"source": "vscode"},
            {"source": "exec"},
            {"source": "unrecognized", "thread_source": {"unknown": "ambient_suggestions"}},
        ):
            with self.subTest(metadata=metadata):
                path = self._codex_rollout(**metadata)
                with path.open("a") as stream:
                    stream.write('{"type":"session_meta","payload":{"source":"background"}}\n')
                (method, body), = self._codex_requests(detail, transcript=path)
                self.assertEqual(method, "sendRichMessage")
                self.assertEqual(body["rich_message"]["markdown"], "✅ **Turn finished · 🟢 Codex**\nexample\n\n" + detail)

    def test_codex_inaccessible_or_invalid_rollouts_keep_the_notice(self):
        """A missing file, a link or an incomplete header cannot establish a background turn."""
        path = self._codex_rollout(thread_source={"feature": "ambient_suggestions"})
        link = path.with_name("link.jsonl")
        link.symlink_to(path)
        directory = path.with_name("linked")
        directory.symlink_to(path.parent, target_is_directory=True)
        for candidate in (path.with_name("missing"), link, directory / path.name):
            with self.subTest(candidate=candidate):
                self.assertEqual(len(self._codex_requests("Finished", transcript=candidate)), 1)
        header = path.read_text().rstrip()
        for first in ("{", header + " " * (1024 * 1024),
                      '{"type":"event_msg","payload":{"source":"background"}}'):
            with self.subTest(size=len(first)):
                path.write_text(first + "\n")
                self.assertEqual(len(self._codex_requests("Finished", transcript=path)), 1)

    def test_codex_ignores_subagents_and_the_old_turn_callback(self):
        """A child or automatic title callback must never race the root Stop hook."""
        base = {"transcript_path": str(self._codex_rollout(source="cli")), "last_assistant_message": "unused"}
        with (mock.patch.object(notify, "telegram_send_rich_report") as report,
              mock.patch.object(notify, "telegram_send") as send):
            for payload in (
                {"hook_event_name": "SubagentStop", "agent_id": "child"},
                {"hook_event_name": "Stop", "agent_id": "child"},
                {"type": "agent-turn-complete", "client": "codex-tui"},
            ):
                notify.notify_codex(json.dumps(base | payload))
            with mock.patch.dict(os.environ, {notify.NOTIFY_OFF_ENV: "1"}):
                notify.notify_codex(json.dumps(base | {"hook_event_name": "Stop"}))
        report.assert_not_called()
        send.assert_not_called()

    def test_codex_hook_reads_stdin_independently_of_project_configuration(self):
        """The native Stop contract needs neither the old callback argv nor a valid project binding."""
        payload = {"hook_event_name": "Stop", "cwd": "/fixture/project", "last_assistant_message": "Finished",
                   "transcript_path": str(self._codex_rollout(source="cli"))}
        with (mock.patch.object(cli.sys, "argv", ["agent-box", "notify", "codex"]),
              mock.patch.object(cli.sys, "stdin", io.StringIO(json.dumps(payload))),
              mock.patch.dict(os.environ, {}, clear=True),
              mock.patch("agent_box.project_config.load", side_effect=AssertionError("read project")),
              mock.patch.object(notify, "telegram_send_rich_report") as report):
            cli.main()
        report.assert_called_once_with("Codex", "project", "Turn finished", "Finished", session_id="")

    def test_only_notification_capable_invocations_select_a_host_destination(self):
        """Management commands and shell launches have no provider notification grant."""
        config = Config()
        settings = config.host.notifications
        settings.enabled = True
        settings.telegram_token = "fixture"
        settings.telegram_chat_id = "42"
        with (mock.patch.dict(os.environ, {}, clear=True), mock.patch.object(runtime, "inside_box", return_value=False)):
            for agent, args, expected in (("claude", [], True), ("codex", ["exec", "test"], True),
                                          ("claude", ["plugin", "list"], False), ("shell", [], False)):
                with self.subTest(agent=agent, args=args):
                    credentials, proxy = runtime.session_notifications(config, agent, args)
                    self.assertEqual(credentials, ("fixture", "42") if expected else None)
                    self.assertEqual(proxy, "")

    def test_a_reviewer_markdown_report_is_delivered_whole_and_sanitized(self):
        """The reviewer already answers in Markdown: its verdict line and every finding arrive as written."""
        report = ("Verdict: NEEDS_WORK\n\n- [HIGH] agent_box/notify.py:1 — <b>Issue</b> tg://resolve\n"
                  "- [LOW] tests/test_notify.py:12 — Second issue.")
        sent = self._codex_requests(report, responses=[b'{"ok": false}'])
        rich = sent[0][1]["rich_message"]["markdown"]
        self.assertEqual(rich, "✅ **Turn finished · 🟢 Codex**\nexample\n\n" + notify.sanitize_rich_markdown(report))
        self.assertIn("Verdict: NEEDS_WORK", rich)
        self.assertNotIn("<b>Issue</b>", rich)
        self.assertNotIn("tg://", rich)
        plain = notify.html.unescape(sent[1][1]["text"])
        self.assertIn("[LOW] tests/test_notify.py:12", plain)

    def test_long_review_report_preserves_all_findings_within_delivery_limits(self):
        """A complete report that needs chunks keeps its tail."""
        evidence = "x" * notify.TELEGRAM_RICH_TEXT_LIMIT
        report = f"Verdict: NEEDS_WORK\n\n- [LOW] a.py:1 — First. {evidence}\n\n- [LOW] a.py:2 — Final proof.\n"
        sent = self._codex_requests(report)
        self.assertEqual([method for method, _body in sent], ["sendRichMessage"] * 2)
        markdown = "".join(body["rich_message"]["markdown"] for _method, body in sent)
        self.assertIn(evidence, markdown)
        self.assertIn("Final proof.", markdown)
        oversized = "Verdict: NEEDS_WORK\n\n" + evidence * notify.MAX_TELEGRAM_REPORT_MESSAGES
        self.assertEqual(self._codex_requests(oversized)[0][1]["text"], self._codex_oversized_notice())

    def test_codex_sends_github_style_markdown_as_a_rich_message(self):
        detail = (
            "## Quality Audit — Standards axis\n\n"
            "### Summary\n\n"
            "- **Ship:** ✅ Ship\n"
            "- `tests/unit/test_images.py` uses a < b & c > d\n\n"
            "1. Keep _underscores_ and *emphasis*.\n"
            "2. Visit [docs](https://example.test/a_(b)?x=1&y=2).\n\n"
            "> quoted [text]\n\n"
            "| File | Result |\n| --- | --- |\n| `a.py` | pass |\n\n"
            "```python\nprint(\"<safe> & intact\")\n```"
        )

        sent = self._codex_requests(detail)

        self.assertEqual(sent, [("sendRichMessage", {
            "chat_id": "chat",
            "rich_message": {
                "markdown": (
                    "✅ **Turn finished · 🟢 Codex**\nexample\n\n"
                    "## Quality Audit — Standards axis\n\n"
                    "### Summary\n\n"
                    "- **Ship:** ✅ Ship\n"
                    "- `tests/unit/test_images.py` uses a &lt; b &amp; c > d\n\n"
                    "1. Keep _underscores_ and *emphasis*.\n"
                    "2. Visit [docs](https://example.test/a_(b)?x=1&amp;y=2).\n\n"
                    "> quoted [text]\n\n"
                    "| File | Result |\n| --- | --- |\n| `a.py` | pass |\n\n"
                    "```python\nprint(\"<safe> & intact\")\n```"
                ),
            },
        })])

    def test_codex_neutralizes_model_html_and_telegram_specific_content(self):
        detail = (
            '<tg-button type="callback_data" data="do-it">Run</tg-button> '
            '<b>model bold</b> ![media](https://example.test/image.png) '
            '[mention](tg://user?id=123) '
            '`<b>code stays exact</b>`\n'
            '```html\n<tg-map lat="1" long="2"/>\n```'
        )

        sent = self._codex_requests(detail)
        markdown = sent[0][1]["rich_message"]["markdown"]

        self.assertIn(
            '&lt;tg-button type="callback_data" data="do-it">Run&lt;/tg-button>', markdown,
        )
        self.assertIn('&lt;b>model bold&lt;/b>', markdown)
        self.assertIn('&#33;[media](https://example.test/image.png)', markdown)
        self.assertNotIn("tg://", markdown)
        self.assertIn("t\u200bg://user?id=123", markdown)
        self.assertIn('`<b>code stays exact</b>`', markdown)
        self.assertIn('```html\n<tg-map lat="1" long="2"/>\n```', markdown)

    def test_codex_does_not_trust_mismatched_backtick_runs_as_code(self):
        sent = self._codex_requests('` <tg-button type="callback_data">Run</tg-button> ``')

        markdown = sent[0][1]["rich_message"]["markdown"]
        self.assertIn(
            '` &lt;tg-button type="callback_data">Run&lt;/tg-button> ``', markdown,
        )

    def test_codex_encodes_escaped_image_and_html_introducers_as_text(self):
        detail = (
            "\\![image](https://example.test/image.png)\n"
            "\\\\![even](https://example.test/even.png)\n"
            '\\<tg-button type="copy_text" text="secret">Copy\\</tg-button>\n'
            '\\\\<tg-button type="copy_text" text="even">Copy\\\\</tg-button>'
        )

        sent = self._codex_requests(detail)
        markdown = sent[0][1]["rich_message"]["markdown"]

        self.assertIn(r"\&#33;[image](https://example.test/image.png)", markdown)
        self.assertIn(r"\\&#33;[even](https://example.test/even.png)", markdown)
        self.assertIn(
            r'\&lt;tg-button type="copy_text" text="secret">Copy\&lt;/tg-button>',
            markdown,
        )
        self.assertIn(
            r'\\&lt;tg-button type="copy_text" text="even">Copy\\&lt;/tg-button>',
            markdown,
        )
        self.assertNotIn("![", markdown)
        self.assertNotIn("<tg-button", markdown)

    def test_codex_distinguishes_escaped_and_valid_inline_code_spans(self):
        """Unpaired ticks must render literally without stealing a later code delimiter."""
        detail = (
            '\\`<tg-button type="copy_text" text="x">Copy</tg-button>`\n'
            '`<tg-button type="copy_text" text="valid">Copy</tg-button>`\n'
            '``<tg-button type="copy_text" text="multi">Copy</tg-button>``\n'
            '``<tg-button type="copy_text" text="unmatched">Copy</tg-button>`\n'
            '\\\\`<tg-button type="copy_text" text="even">Copy</tg-button>`'
        )

        sent = self._codex_requests(detail)
        markdown = sent[0][1]["rich_message"]["markdown"]

        self.assertIn(
            r'\`&lt;tg-button type="copy_text" text="x">Copy&lt;/tg-button>&#96;',
            markdown,
        )
        self.assertIn(
            '`<tg-button type="copy_text" text="valid">Copy</tg-button>`', markdown,
        )
        self.assertIn(
            '``<tg-button type="copy_text" text="multi">Copy</tg-button>``', markdown,
        )
        self.assertIn(
            '&#96;&#96;&lt;tg-button type="copy_text" text="unmatched">Copy&lt;/tg-button>&#96;',
            markdown,
        )
        self.assertIn(
            '\\\\`<tg-button type="copy_text" text="even">Copy</tg-button>`', markdown,
        )

    def test_link_title_backtick_cannot_hide_rich_markup(self):
        """The title is literal, so markup before the next code span is still active."""
        sent = self._codex_requests('[docs](/a "Example `") <tg-button>Copy</tg-button> `curl`')
        markdown = sent[0][1]["rich_message"]["markdown"]
        self.assertIn('&lt;tg-button>Copy&lt;/tg-button> `curl`', markdown)

    def test_wrapped_link_titles_never_authorize_telegram_markup_in_prose(self):
        """The title and the markup can be in different messages after splitting."""
        payload = '<tg-button>Copy</tg-button> ![media](file) [user](tg://user?id=1)'
        for prefix, continuation in (('[docs](/a "Example', '`")'), ('[docs](/a', '"title `")'),
                                     ('[docs', 'link](/a "title `")'), ('> [docs](/a "title', '> `")'),
                                     ('[docs](/a (title', '`))')):
            for newline in ("\n", "\r\n", "\r"):
                for padding in ("", "x" * (notify.TELEGRAM_RICH_TEXT_LIMIT - 80)):
                    detail = padding + prefix + newline + continuation + " " + payload + " `curl`"
                    with self.subTest(prefix=prefix, newline=newline, padding=len(padding)):
                        sent = self._codex_requests(detail)
                        self.assertEqual([method for method, _ in sent], ["sendRichMessage"] * (2 if padding else 1))
                        text = sent[-1][1]["rich_message"]["markdown"]
                        self.assertNotIn("<tg-button", text)
                        self.assertNotIn("![", text)
                        self.assertNotIn("tg://", text)
                        self.assertIn("`curl`", text)

    def test_top_level_indented_fences_preserve_xml_and_resume_escaping_after_close(self):
        """Entity references would display literally inside fenced code delivered by either hook."""
        for marker in ("```", "~~~"):
            for indent in (" ", "  ", "   "):
                code = f"{indent}{marker}xml\n{indent}<tag>&amp;</tag>\n{indent}{marker}"
                report = "Output\n\n" + code + "\n<tg-button>Copy</tg-button>"
                self.assertIn(code, self._codex_requests(code)[0][1]["rich_message"]["markdown"])
                for sent in (self._codex_requests(report), self._claude_requests({
                        "hook_event_name": "Stop", "cwd": "/work/example",
                        "last_assistant_message": report, "background_tasks": []})):
                    with self.subTest(marker=marker, indent=len(indent)):
                        markdown = sent[0][1]["rich_message"]["markdown"]
                        self.assertIn(code + "\n&lt;tg-button>Copy&lt;/tg-button>", markdown)

    def test_a_table_boundary_or_an_ambiguous_fence_cannot_exempt_a_button(self):
        """A nested fence may close on dedent and a table cell ends at its separator."""
        for source in ("A|B\n-|-\n`left|{}right`", "- item\n  ```html\n{}\n  ```",
                       "1. item\n\n   ~~~xml\n{}\n   ~~~", "-\n  ```\n{}\n  ```",
                       "```text\n```\u00a0\n```\n{}", "text\u2028```html\n{}"):
            with self.subTest(source=source):
                sent = self._codex_requests(source.format("<tg-button>Copy</tg-button>"))
                self.assertIn("&lt;tg-button>", sent[0][1]["rich_message"]["markdown"])

    def test_a_top_level_fence_after_a_list_stays_literal_across_message_boundaries(self):
        """A split in prose cannot create a new list which would end the code block on dedent."""
        code = "  ```xml\n<tag>\n  ```"
        for prefix in ("1. ordered\n", "- item\n\nNew paragraph\n\n", "---\n"):
            self.assertEqual(notify.sanitize_rich_markdown(prefix + code), prefix + code)
        for marker in ("- ", "+ ", "* ", "1. ", "9) "):
            source = "x" * 300 + marker + "details\n" + code
            chunks = notify.split_rich_markdown(notify.sanitize_rich_markdown(source), limit=300)
            self.assertEqual("".join(chunks), source)
            self.assertEqual(len(chunks), 2)
            self.assertTrue(chunks[1].startswith("x"))

    def test_codex_preserves_backslashes_inside_an_open_code_span(self):
        detail = '`<tg-button type="copy_text">Copy</tg-button>\\` tail'

        sent = self._codex_requests(detail)

        self.assertIn(detail, sent[0][1]["rich_message"]["markdown"])

    def test_codex_neutralizes_escaped_and_entity_encoded_telegram_targets(self):
        detail = (
            "[raw](tg://user?id=1)\n"
            "[escaped](tg\\://user?id=2)\n"
            "[entity](tg&#58;//user?id=3)"
        )

        sent = self._codex_requests(detail)
        markdown = sent[0][1]["rich_message"]["markdown"]

        self.assertIn("[raw](t\u200bg://user?id=1)", markdown)
        self.assertIn("[escaped](t\u200bg\\://user?id=2)", markdown)
        self.assertIn("[entity](tg&amp;#58;//user?id=3)", markdown)
        self.assertNotIn("tg://", markdown.lower())

    def test_codex_falls_back_without_hanging_on_oversized_fence_opener(self):
        def timeout_handler(_signum, _frame):
            raise TimeoutError("splitter made no progress")

        previous_handler = signal.signal(signal.SIGALRM, timeout_handler)
        try:
            for info_length in (
                notify.TELEGRAM_RICH_TEXT_LIMIT - 7,
                notify.TELEGRAM_RICH_TEXT_LIMIT,
            ):
                with self.subTest(info_length=info_length):
                    detail = "intro\n```" + "x" * info_length + "\nbody\n```"
                    signal.setitimer(signal.ITIMER_REAL, 1)
                    try:
                        sent = self._codex_requests(detail)
                    except TimeoutError:
                        self.fail("split_rich_markdown did not terminate")
                    finally:
                        signal.setitimer(signal.ITIMER_REAL, 0)

                    self.assertTrue(sent)
                    self.assertEqual(len(sent), 1)
                    self.assertTrue(all(method == "sendMessage" for method, _body in sent))
                    self.assertEqual(sent[0][1]["text"], self._codex_oversized_notice())
        finally:
            signal.setitimer(signal.ITIMER_REAL, 0)
            signal.signal(signal.SIGALRM, previous_handler)

    def test_codex_first_line_near_limit_fence_falls_back_without_emitting_it_partially(self):
        prefix = "✅ **Turn finished · 🟢 Codex**\nexample\n\n"
        marker = "```"
        opener = marker + "x" * (notify.TELEGRAM_RICH_TEXT_LIMIT - len(marker) - 5)
        trusted_literal = '<tg-button type="copy_text" text="x">Copy</tg-button>'
        detail = f"{opener}\n{trusted_literal}\n{marker}"

        self.assertEqual(
            len(opener) + 1 + len(marker), notify.TELEGRAM_RICH_TEXT_LIMIT - 1,
        )
        self.assertGreater(
            len(prefix) + len(opener) + 1 + len(marker),
            notify.TELEGRAM_RICH_TEXT_LIMIT,
        )

        sent = self._codex_requests(detail)

        self.assertEqual(len(sent), 1)
        self.assertTrue(all(method == "sendMessage" for method, _body in sent))
        self.assertEqual(sent[0][1]["text"], self._codex_oversized_notice())
        self.assertNotIn(trusted_literal, sent[0][1]["text"])

    def test_codex_first_line_pathological_fence_falls_back_before_splitting(self):
        marker = "```"
        available_fenced_payload = 64
        opener = marker + "x" * (
            notify.TELEGRAM_RICH_TEXT_LIMIT
            - 2 * len(marker)
            - 2
            - available_fenced_payload
        )
        trusted_literal = '<tg-button type="copy_text" text="x">Copy</tg-button>'
        detail = f"{opener}\n{trusted_literal}\n{'x' * notify.TELEGRAM_RICH_TEXT_LIMIT}\n{marker}"

        self.assertEqual(
            notify.TELEGRAM_RICH_TEXT_LIMIT - len(opener) - len(marker) - 2,
            available_fenced_payload,
        )

        sent = self._codex_requests(detail)

        self.assertTrue(sent)
        self.assertEqual(len(sent), 1)
        self.assertTrue(all(method == "sendMessage" for method, _body in sent))
        self.assertEqual(sent[0][1]["text"], self._codex_oversized_notice())
        self.assertNotIn(trusted_literal, sent[0][1]["text"])

    def test_codex_fence_plan_with_256_payload_chunks_falls_back_before_sending(self):
        marker = "```"
        available_fenced_payload = 256
        opener = marker + "x" * (
            notify.TELEGRAM_RICH_TEXT_LIMIT
            - 2 * len(marker)
            - 2
            - available_fenced_payload
        )
        trusted_literal = '<tg-button type="copy_text" text="x">Copy</tg-button>'
        detail = f"{opener}\n{trusted_literal}\n{'x' * notify.TELEGRAM_RICH_TEXT_LIMIT}\n{marker}"

        self.assertEqual(
            notify.TELEGRAM_RICH_TEXT_LIMIT - len(opener) - len(marker) - 2,
            available_fenced_payload,
        )

        sent = self._codex_requests(detail)

        self.assertTrue(sent)
        self.assertEqual(len(sent), 1)
        self.assertTrue(all(method == "sendMessage" for method, _body in sent))
        self.assertEqual(sent[0][1]["text"], self._codex_oversized_notice())
        self.assertNotIn(trusted_literal, sent[0][1]["text"])

    def test_codex_allows_exactly_eight_planned_rich_chunks(self):
        rich_chunk_limit = 8
        prefix = "✅ **Turn finished · 🟢 Codex**\nexample\n\n"
        detail = "x" * (
            notify.TELEGRAM_RICH_TEXT_LIMIT - len(prefix)
            + (rich_chunk_limit - 1) * notify.TELEGRAM_RICH_TEXT_LIMIT
        )

        sent = self._codex_requests(detail)

        self.assertEqual([method for method, _body in sent], ["sendRichMessage"] * rich_chunk_limit)
        chunks = [body["rich_message"]["markdown"] for _method, body in sent]
        self.assertEqual("".join(chunks), prefix + detail)
        self.assertTrue(all(
            len(chunk) <= notify.TELEGRAM_RICH_TEXT_LIMIT for chunk in chunks
        ))

    def test_codex_ninth_planned_rich_chunk_falls_back_before_any_rich_send(self):
        rich_chunk_limit = 8
        prefix = "✅ **Turn finished · 🟢 Codex**\nexample\n\n"
        detail = "x" * (
            notify.TELEGRAM_RICH_TEXT_LIMIT - len(prefix)
            + rich_chunk_limit * notify.TELEGRAM_RICH_TEXT_LIMIT
        )

        sent = self._codex_requests(detail)

        self.assertTrue(sent)
        self.assertTrue(all(method == "sendMessage" for method, _body in sent))
        self.assertEqual(sent, [("sendMessage", {
            "chat_id": "chat",
            "text": self._codex_oversized_notice(),
            "parse_mode": "HTML",
            "disable_web_page_preview": True,
        })])

    def test_codex_allows_exactly_eight_planned_plain_messages(self):
        plain_message_limit = 8
        visible_header = "✅ Turn finished · 🟢 Codex\nexample\n"
        inline_code = "`x`"
        detail = "x" * (
            notify.TELEGRAM_TEXT_LIMIT - len(visible_header)
            + (plain_message_limit - 1) * notify.TELEGRAM_TEXT_LIMIT
            - len(inline_code)
        ) + inline_code

        sent = self._codex_requests(detail)

        self.assertEqual([method for method, _body in sent], ["sendMessage"] * plain_message_limit)
        self.assertEqual(
            "".join(body["text"] for _method, body in sent),
            "✅ <b>Turn finished · 🟢 Codex</b>\nexample\n" + notify.html.escape(detail),
        )

    def test_codex_ninth_planned_plain_message_uses_compact_notice(self):
        plain_message_limit = 8
        visible_header = "✅ Turn finished · 🟢 Codex\nexample\n"
        inline_code = "`x`"
        detail = "x" * (
            notify.TELEGRAM_TEXT_LIMIT - len(visible_header)
            + plain_message_limit * notify.TELEGRAM_TEXT_LIMIT
            - len(inline_code)
        ) + inline_code

        sent = self._codex_requests(detail)

        self.assertEqual(sent, [("sendMessage", {
            "chat_id": "chat",
            "text": self._codex_oversized_notice(),
            "parse_mode": "HTML",
            "disable_web_page_preview": True,
        })])

    def test_codex_plain_fallback_stops_after_first_transport_failure(self):
        detail = "x" * (2 * notify.TELEGRAM_TEXT_LIMIT) + "`x`"

        sent = self._codex_requests(detail, responses=[
            b'{"ok": false}', b'{"ok": false}', b'{"ok": true}',
        ])

        self.assertEqual([method for method, _body in sent], ["sendRichMessage", "sendMessage"])

    def test_codex_plain_fallback_stops_after_later_transport_failure(self):
        detail = "x" * (2 * notify.TELEGRAM_TEXT_LIMIT) + "`x`"

        sent = self._codex_requests(detail, responses=[
            b'{"ok": false}', b'{"ok": true}', b'{"ok": false}', b'{"ok": true}',
        ])

        self.assertEqual(
            [method for method, _body in sent],
            ["sendRichMessage", "sendMessage", "sendMessage"],
        )

    def test_codex_partial_rich_failure_sends_one_compact_notice_without_resend(self):
        prefix = "✅ **Turn finished · 🟢 Codex**\nexample\n\n"
        detail = "x" * (
            notify.TELEGRAM_RICH_TEXT_LIMIT - len(prefix)
            + 2 * notify.TELEGRAM_RICH_TEXT_LIMIT
        )

        sent = self._codex_requests(detail, responses=[
            b'{"ok": true}', b'{"ok": true}', b'{"ok": false}', b'{"ok": true}',
        ])

        self.assertEqual(
            [method for method, _body in sent],
            ["sendRichMessage", "sendRichMessage", "sendRichMessage", "sendMessage"],
        )
        self.assertEqual(sent[-1][1]["text"], (
            "✅ <b>Turn finished · 🟢 Codex</b>\nexample\n"
            "Some of the rich report was delivered; the remainder could not be sent."
        ))

    def test_codex_oversized_inline_code_line_falls_back_without_exposing_literal_html(self):
        prefix = "✅ **Turn finished · 🟢 Codex**\nexample\n\n"
        trusted_literal = '<tg-button type="copy_text" text="x">Copy</tg-button>'
        detail = "x" * (notify.TELEGRAM_RICH_TEXT_LIMIT - len(prefix) - 1)
        detail += f"`{trusted_literal}`"

        sent = self._codex_requests(detail)

        self.assertEqual(len(sent), 1)
        self.assertTrue(all(method == "sendMessage" for method, _body in sent))
        self.assertEqual(sent[0][1]["text"], self._codex_oversized_notice())
        self.assertNotIn(trusted_literal, sent[0][1]["text"])

    def test_codex_rich_failure_retries_complete_report_as_safe_html(self):
        detail = "## Report\n\n- **unsafe <b>tag</b> & useful**"

        sent = self._codex_requests(detail, responses=[
            b'{"ok": false, "error_code": 400, "description": "unsupported markup"}',
            b'{"ok": true}',
        ])

        self.assertEqual([method for method, _body in sent], ["sendRichMessage", "sendMessage"])
        self.assertEqual(sent[1][1], {
            "chat_id": "chat",
            "text": (
                "✅ <b>Turn finished · 🟢 Codex</b>\nexample\n"
                "## Report\n\n- **unsafe &lt;b&gt;tag&lt;/b&gt; &amp; useful**"
            ),
            "parse_mode": "HTML",
            "disable_web_page_preview": True,
        })

    def test_codex_rich_messages_split_at_documented_limit(self):
        prefix = "✅ **Turn finished · 🟢 Codex**\nexample\n\n"
        detail = "a" * (notify.TELEGRAM_RICH_TEXT_LIMIT - len(prefix) + 1)

        sent = self._codex_requests(detail)

        self.assertEqual([method for method, _body in sent], ["sendRichMessage", "sendRichMessage"])
        chunks = [body["rich_message"]["markdown"] for _method, body in sent]
        self.assertEqual(len(chunks[0]), notify.TELEGRAM_RICH_TEXT_LIMIT)
        self.assertEqual(chunks[0], prefix + detail[:-1])
        self.assertEqual(chunks[1], "a")

    def test_codex_exact_rich_limit_stays_in_one_unicode_safe_request(self):
        prefix = "✅ **Turn finished · 🟢 Codex**\nexample\n\n"
        detail = "🙂" * (notify.TELEGRAM_RICH_TEXT_LIMIT - len(prefix))

        sent = self._codex_requests(detail)

        self.assertEqual(len(sent), 1)
        markdown = sent[0][1]["rich_message"]["markdown"]
        self.assertEqual(len(markdown), notify.TELEGRAM_RICH_TEXT_LIMIT)
        self.assertEqual(markdown, prefix + detail)

    def test_codex_split_closes_and_reopens_fenced_code(self):
        prefix = "✅ **Turn finished · 🟢 Codex**\nexample\n\n"
        detail = "```text\n" + "x" * notify.TELEGRAM_RICH_TEXT_LIMIT + "\n```"

        sent = self._codex_requests(detail)
        chunks = [body["rich_message"]["markdown"] for _method, body in sent]

        self.assertGreater(len(chunks), 1)
        self.assertTrue(chunks[0].startswith(prefix + "```text\n"))
        self.assertTrue(chunks[0].endswith("\n```"))
        self.assertTrue(chunks[1].startswith("```text\n"))
        self.assertTrue(all(len(chunk) <= notify.TELEGRAM_RICH_TEXT_LIMIT for chunk in chunks))
        self.assertTrue(chunks[-1].endswith("\n```"))

    def test_split_keeps_a_trailing_marker_inside_literal_code_for_both_senders(self):
        """Moving a marker to its own line would expose the button after it."""
        for agent, circle in (("Claude", "🟠"), ("Codex", "🟢")):
            prefix = f"✅ **Turn finished · {circle} {agent}**\nexample\n\n"
            for marker, overlap in (("```", 0), ("```", 5), ("~~~", 0), ("~~~", 5)):
                with self.subTest(agent=agent, marker=marker, overlap=overlap):
                    capacity = notify.TELEGRAM_RICH_TEXT_LIMIT - len(prefix) - 2 * len(marker) - 2
                    tail = marker * 16 + "\n<tg-button>Copy</tg-button>\n" + marker
                    detail = marker + "\n" + "x" * (capacity - overlap) + tail
                    sent = (self._codex_requests(detail) if agent == "Codex" else self._claude_requests({
                        "hook_event_name": "Stop", "cwd": "/work/example", "background_tasks": [],
                        "last_assistant_message": detail,
                    }))
                    self.assertEqual([method for method, _ in sent], ["sendRichMessage"] * 2)
                    self.assertEqual(sent[1][1]["rich_message"]["markdown"], marker + "\nx" + tail)

    def test_split_cannot_open_a_fence_in_prose_or_truncate_a_closer(self):
        """A synthetic delimiter reverses the meaning of the next real one."""
        prefix = "✅ **Turn finished · 🟢 Codex**\nexample\n\n"
        capacity = notify.TELEGRAM_RICH_TEXT_LIMIT - len(prefix)
        tail = "~~~\n~~~\n<tg-button>Copy</tg-button>\n~~~"
        sent = self._codex_requests("x" * capacity + tail)
        self.assertEqual(sent[1][1]["rich_message"]["markdown"], "x" + tail)
        for suffix in ("", "still code"):
            detail = "~~~\n~~~" + " " * notify.TELEGRAM_RICH_TEXT_LIMIT + suffix + "\n<tg-button>Copy"
            self.assertEqual(self._codex_requests(detail), [("sendMessage", {
                "chat_id": "chat", "text": self._codex_oversized_notice(), "parse_mode": "HTML",
                "disable_web_page_preview": True,
            })])

    def test_full_chunk_before_a_long_line_keeps_the_entire_report(self):
        """A full message leaves no room to split the next line until it is sent."""
        prefix = "✅ **Turn finished · 🟢 Codex**\nexample\n\n"
        limit = notify.TELEGRAM_RICH_TEXT_LIMIT
        for marker in ("", "~~~"):
            with self.subTest(marker=marker):
                opening = marker + "\n" if marker else ""
                closing = "\n" + marker if marker else ""
                first = "a" * (limit - len(prefix + opening + marker) - 1) + "\n"
                second = "b" * (limit + 5)
                sent = self._codex_requests(opening + first + second + closing)
                self.assertEqual([method for method, _ in sent], ["sendRichMessage"] * 3)
                chunks = [body["rich_message"]["markdown"] for _, body in sent]
                self.assertEqual(chunks[0], prefix + opening + first + marker)
                self.assertTrue(all(len(chunk) <= limit for chunk in chunks))
                self.assertEqual("".join(
                    chunk.removeprefix(opening).removesuffix(closing) for chunk in chunks[1:]
                ), second)

    def test_inline_code_fits_the_last_rich_character_without_a_fence_reservation(self):
        """Only a reopened code block needs room for a synthetic closing line."""
        prefix = "✅ **Turn finished · 🟢 Codex**\nexample\n\n"
        detail = "`" + "x" * (notify.TELEGRAM_RICH_TEXT_LIMIT - len(prefix) - 2) + "`"
        sent = self._codex_requests(detail)
        self.assertEqual(len(sent), 1)
        self.assertEqual(sent[0][1]["rich_message"]["markdown"], prefix + detail)

    def test_plain_fallback_counts_the_newline_at_the_capacity_boundary(self):
        """A break just beyond the limit must be sent with the next message."""
        header = "✅ Turn finished · 🟢 Codex\nexample\n"
        detail = "x" * (notify.TELEGRAM_TEXT_LIMIT - len(header)) + "\ntail"
        chunks = notify.plan_plain_report("Codex", "example", "Turn finished", detail)
        self.assertEqual(chunks[1], "\ntail")

    def test_codex_plain_fallback_splits_at_regular_message_limit(self):
        visible_header = "✅ Turn finished · 🟢 Codex\nexample\n"
        detail = "🙂" * (notify.TELEGRAM_TEXT_LIMIT - len(visible_header) + 1)

        sent = self._codex_requests(detail, responses=[b'{"ok": false}'])

        fallback = [body for method, body in sent if method == "sendMessage"]
        self.assertEqual(len(fallback), 2)
        self.assertEqual(
            len(fallback[0]["text"].replace("<b>", "").replace("</b>", "")),
            notify.TELEGRAM_TEXT_LIMIT,
        )
        self.assertEqual(fallback[1]["text"], "🙂")

    def test_screen_multipart_preserves_binary_data_and_delivery_proxy(self):
        """Photos and files must reach the chosen proxy without re-encoding the PNG as text."""
        png = b"\x89PNG\r\n\x1a\n\x00\xff\r\n"
        for method, field in (("sendPhoto", "photo"), ("sendDocument", "document"), ("editMessageMedia", "screen")):
            with (self.subTest(method=method),
                  mock.patch.object(notify.urllib.request, "build_opener") as build):
                opener = build.return_value
                opener.open.return_value = io.BytesIO(b'{"ok":true,"result":{"message_id":71}}')
                input_media = {"caption": "É &amp; Ж", "parse_mode": "HTML"}
                body = {"chat_id": -101, field: png}
                if method == "editMessageMedia":
                    body.update(message_id=71, media={"type": "photo", "media": "attach://screen", **input_media},
                                reply_markup=notify.inline_keyboard(notify.SCREEN_BUTTON))
                else:
                    body.update(input_media)
                response = notify.bot_request("secret-token", method, body, proxy="http://proxy:8080", timeout=5)
                self.assertEqual(response["result"]["message_id"], 71)
                self.assertEqual(build.call_args.args[-1].proxy.hostname, "proxy")
                request = opener.open.call_args.args[0]
                self.assertEqual(opener.open.call_args.kwargs, {"timeout": 5})
                self.assertTrue(request.full_url.endswith("/" + method))
                self.assertNotIn(b"secret-token", request.data)
                header = f"Content-Type: {request.get_header('Content-type')}\r\n\r\n".encode()
                message = BytesParser().parsebytes(header + request.data)
                self.assertEqual(message.get_content_type(), "multipart/form-data")
                parts = {p.get_param("name", header="content-disposition"): p for p in message.get_payload()}
                self.assertEqual(parts[field].get_filename(), "screen.png")
                self.assertEqual(parts[field].get_content_type(), "image/png")
                for name, value in body.items():
                    part = parts[name].get_payload(decode=True)
                    if isinstance(value, dict):
                        self.assertEqual(json.loads(part), value)
                    else:
                        self.assertEqual(part, png if name == field else str(value).encode())

    def test_telegram_errors_do_not_leak_token(self):
        output = io.StringIO()
        error = urllib.error.URLError("request failed for secret-token")

        with mock.patch("sys.stdout", output), mock.patch("sys.stderr", output):
            sent = self._codex_requests("report", responses=[error, error])

        self.assertEqual([method for method, _body in sent], ["sendRichMessage", "sendMessage"])
        self.assertNotIn("secret-token", output.getvalue())

    def test_background_work_and_duplicate_idle_stay_quiet(self):
        """Only the final root Stop produces a notice, even if Claude later announces idle."""
        base = {"cwd": "/work/project", "session_id": "session-1", "prompt_id": "prompt-1"}
        notices = []
        for event in (
            {"hook_event_name": "Stop", "background_tasks": [{"task_id": "background-1"}]},
            {"hook_event_name": "Notification", "notification_type": "idle_prompt"},
            {"hook_event_name": "Stop", "background_tasks": []},
            {"hook_event_name": "Notification", "notification_type": "idle_prompt"},
        ):
            notices.extend(self._claude_notices(base | event))
        self.assertEqual(notices, ["✅ <b>Turn finished · 🟠 Claude</b>\nproject"])

    def test_stop_with_background_work_pauses_the_request_silently(self):
        """Claude can take queued text before the final Stop retires the request's reply targets."""
        payload = {"cwd": "/work/project", "hook_event_name": "Stop", "background_tasks": [{"task_id": "b"}]}
        with mock.patch.object(notify, "_turn_boundary") as boundary:
            self.assertEqual(self._claude_notices(payload), [])
        boundary.assert_called_once_with("claude", "paused")


if __name__ == "__main__":
    unittest.main()
