"""Exercise panel collection, rotation and the shared quota display."""
import contextlib
import fcntl
import html
import io
import json
import os
import shlex
import sys
import tempfile
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest import mock

from agent_box import cli, paths, runtime, statusline, usage, usage_display, usage_panel, usage_refresh
from agent_box.usage_config import Layout


class UsagePanelTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        runtime = root / "login"
        runtime.mkdir(mode=0o700)
        self.enterContext(mock.patch.dict(os.environ, {"XDG_RUNTIME_DIR": str(root / "unused")}, clear=True))
        self.enterContext(mock.patch.object(paths, "HOST_RUNTIME_DIR", runtime))
        self.enterContext(mock.patch.object(paths, "XDG_CACHE_HOME", root / "cache"))
        self.layout = Layout({})
        self.cache = paths.named_usage_cache("command:custom")
        self.project_config = self.enterContext(mock.patch("agent_box.project_config.load", return_value={}))
        self.enterContext(mock.patch.object(usage, "configured_usage_layout", side_effect=lambda: self.layout))
        self.enterContext(mock.patch.object(statusline, "format_prompt", return_value="prompt"))
        self.collectors = {
            provider: self.enterContext(mock.patch.object(usage, f"{provider}_usage", return_value=f"{provider} quota"))
            for provider in ("claude", "codex", "mcode")
        }
        self.snapshot = self.enterContext(mock.patch.object(usage, "usage_snapshot"))
        format_snapshot = usage.format_snapshot
        self.enterContext(mock.patch.object(usage, "format_snapshot", side_effect=lambda snapshot:
                          snapshot if isinstance(snapshot, str) else format_snapshot(snapshot)))
        self.enterContext(mock.patch.object(usage, "_statusline_snapshot", side_effect=lambda provider:
                          self.snapshot(provider, allow_refresh=False, _cache_only=True) if provider == "agy"
                          else self.collectors[provider].return_value))
        self.refresh = self.enterContext(mock.patch.object(usage_refresh, "start"))
        self.command = self.enterContext(mock.patch.object(usage, "run_usage_command", wraps=usage.run_usage_command))

    def custom(self, *rows):
        command = f"printf '%s\\n' {usage.CUSTOM_HEADER} {shlex.quote(json.dumps(rows))}"
        self.layout.commands["command:custom"] = {
            "name": "Custom", "command": command, "enabled": True, "output": "multi",
        }

    def cli(self, *args):
        with (mock.patch.object(sys, "argv", ["agent-box", "usage", *args]),
              contextlib.redirect_stdout(io.StringIO()) as out, contextlib.redirect_stderr(io.StringIO()) as err):
            cli.main()
        return out.getvalue().rstrip("\n"), err.getvalue()

    @staticmethod
    def ansi(value, color):
        return f"\x1b[{usage_display.ansi_color(color)}m{value}\x1b[22;39m"

    def test_timer_and_two_clicks_rotate_cached_values_with_builtins(self):
        """Terminal and status-line reads show both values without advancing the widget."""
        self.layout.builtins = ["codex"]
        self.custom({"id": "builds", "text": "A", "color": "green"}, {"id": "reports", "text": "B"})
        green, magenta = (usage_display.CUSTOM[name] for name in ("green", "magenta"))
        builtin = '<font color="#008875">codex quota</font>'

        self.assertEqual(self.cli("--panel"), (f'{builtin} │ <font color="{green}">A</font>', ""))
        self.project_config.assert_called_once_with()
        cursor = paths.usage_panel_state()
        self.assertEqual(cursor.parent, paths.HOST_RUNTIME_DIR)
        first = cursor.read_bytes()
        terminal, errors = self.cli("all")
        self.assertEqual(errors, "")
        expected = (self.ansi("codex quota", "#008875"), self.ansi("A", green), self.ansi("B", magenta))
        self.assertEqual(terminal, " │ ".join(expected))
        self.assertEqual(statusline.render("{}"), f"prompt │ {terminal}")
        self.assertEqual(cursor.read_bytes(), first)
        self.assertEqual(self.cli("--panel"), (f'{builtin} │ <font color="{magenta}">B</font>', ""))
        self.assertEqual(self.cli("--panel"), (f'{builtin} │ <font color="{green}">A</font>', ""))
        self.command.assert_called_once_with(self.layout.commands["command:custom"]["command"])

    def test_rotation_tracks_available_ids_across_cache_refreshes(self):
        """Surviving pending IDs keep their turns as other IDs arrive or disappear."""
        fixture = Path(self.enterContext(tempfile.TemporaryDirectory())) / "usage.txt"
        self.custom({"id": "fixture", "text": "fixture"})
        self.layout.commands["command:custom"]["command"] = f"/bin/cat {shlex.quote(str(fixture))}"
        self.layout.builtins = ["codex"]
        refreshes = (
            ("AC", "A"),
            ("ABC", "C"),  # C was already waiting when B arrived.
            ("AC", "A"),
            ("ABC", "C"),
            ("DAE", "A"),  # C and B disappeared while A was waiting.
            ("EDA", "D"),  # D keeps its turn ahead of E after the reorder.
            ("FG", "F"),  # No IDs overlap.
        )
        with mock.patch.dict(os.environ, {"NO_COLOR": "1"}):
            for available, expected in refreshes:
                with self.subTest(available=available, expected=expected):
                    rows = [{"id": value.lower(), "text": value} for value in available]
                    fixture.write_text(f"{usage.CUSTOM_HEADER}\n{json.dumps(rows)}\n", encoding="utf-8")
                    if self.cache.exists():
                        os.utime(self.cache, (0, 0))
                    self.assertEqual(self.cli("--panel"), (f"codex quota │ {expected.lower()} {expected}", ""))
        self.assertEqual(self.command.call_args_list, [mock.call(self.layout.commands["command:custom"]["command"])] * len(refreshes))

    def test_status_line_expands_each_script_without_claiming_a_turn(self):
        """Cold and warm status reads leave both rotating displays on their own turns."""
        self.custom({"id": "a", "text": "First A"}, {"id": "b", "text": "First B"})
        rows = [{"id": "a", "text": "Second A"}, {"id": "b", "text": "Second B"}]
        script = f"printf '%s\\n' {usage.CUSTOM_HEADER} {shlex.quote(json.dumps(rows))}"
        self.layout.commands["command:other"] = {
            "name": "Other", "command": script, "enabled": True, "output": "multi",
        }
        terminal, panel = paths.usage_terminal_state(), paths.usage_panel_state()
        status = "prompt │ a First A │ b First B │ a Second A │ b Second B"
        with mock.patch.dict(os.environ, {"NO_COLOR": "1"}):
            self.assertEqual(statusline.render("{}"), "prompt │ Custom — │ Other —")
            self.command.assert_not_called()
            self.assertFalse(terminal.exists())
            self.assertFalse(panel.exists())
            self.assertEqual(self.cli("all"), (status.removeprefix("prompt │ "), ""))
            self.assertEqual(self.command.call_count, 2)
            self.assertFalse(terminal.exists())
            self.assertFalse(panel.exists())
            self.assertEqual(self.cli("--panel"), ("a First A │ a Second A", ""))
            self.assertEqual(self.cli(), ("a First A │ a Second A", ""))
            terminal_turn, panel_turn = terminal.read_bytes(), panel.read_bytes()
            self.assertEqual(statusline.render("{}"), status)
            self.assertEqual(terminal.read_bytes(), terminal_turn)
            self.assertEqual(panel.read_bytes(), panel_turn)
            self.assertEqual(self.cli("--panel"), ("b First B │ b Second B", ""))
            self.assertEqual(self.cli(), ("b First B │ b Second B", ""))
            self.assertEqual(self.command.call_count, 2)

    def test_alternating_permutations_give_every_id_a_turn(self):
        """Changing row order on every invocation cannot starve a continuously available ID."""
        segments = {value: usage_display.Segment(value, "") for value in "ABC"}
        turns, waiting = [], []
        for order in ("ABC", "ACB") * 3:
            segment, waiting = usage_panel._take_turn({key: segments[key] for key in order}, waiting)
            turns.append(segment.text)
        self.assertEqual(turns, list("ABCABC"))

    def test_duplicate_cursor_entries_do_not_consume_extra_turns(self):
        """A duplicate cursor digest cannot repeat the last display or a waiting turn."""
        self.custom(*({"id": value.lower(), "text": value} for value in "ABC"))
        with mock.patch.dict(os.environ, {"NO_COLOR": "1"}):
            self.assertEqual(self.cli("--panel"), ("a A", ""))
            cursor = paths.usage_panel_state()
            record = json.loads(cursor.read_bytes())
            group, = record
            a, b, c = record[group]
            cursor.write_text(json.dumps({group: [a, a, c, c, b]}))
            self.assertEqual(self.cli("--panel"), ("c C", ""))
            self.assertEqual(json.loads(cursor.read_bytes()), {group: [c, b, a]})

    def test_missing_login_directory_uses_private_ephemeral_state(self):
        """Non-PAM sessions can rotate without trusting XDG_RUNTIME_DIR."""
        self.custom({"id": "a", "text": "A"}, {"id": "b", "text": "B"})
        paths.HOST_RUNTIME_DIR.rmdir()
        fallback = paths.HOST_RUNTIME_DIR.with_name("shm")
        with (mock.patch.object(paths, "HOST_LOCK_ROOT", fallback),
              mock.patch.dict(os.environ, {"NO_COLOR": "1"})):
            self.assertEqual(self.cli(), ("a A", ""))
            self.assertEqual(self.cli("--panel"), ("a A", ""))
            self.assertEqual(self.cli(), ("b B", ""))
            self.assertEqual(fallback.stat().st_mode & 0o077, 0)
            self.assertEqual((fallback / paths.usage_panel_state().name).stat().st_mode & 0o077, 0)

    def test_changed_command_restarts_rotation_with_the_same_ids(self):
        """A different command starts at its first ID even when the old cache is warm."""
        self.custom({"id": "builds", "text": "A"}, {"id": "reports", "text": "B"})
        original = self.layout.commands["command:custom"]["command"]
        with mock.patch.dict(os.environ, {"NO_COLOR": "1"}):
            self.assertEqual(self.cli("--panel"), ("builds A", ""))
            self.layout.commands["command:custom"]["command"] += " # different command"
            self.assertEqual(self.cli("--panel"), ("builds A", ""))
            self.assertEqual(self.cli("--panel"), ("reports B", ""))
        self.assertEqual(self.command.call_args_list, [mock.call(original), mock.call(self.layout.commands["command:custom"]["command"])])

    def test_concurrent_calls_each_advance_the_warm_cursor(self):
        """A simultaneous redraw and click must each claim a different turn."""
        self.custom({"id": "builds", "text": "A"}, {"id": "reports", "text": "B"})
        with mock.patch.dict(os.environ, {"NO_COLOR": "1"}):
            self.assertEqual(self.cli("--panel"), ("builds A", ""))
            ready = threading.Barrier(2, timeout=5)

            def invoke():
                ready.wait()
                return usage_panel.render()

            with ThreadPoolExecutor(max_workers=2) as pool:
                calls = [pool.submit(invoke) for _ in range(2)]
                self.assertCountEqual([call.result(timeout=30) for call in calls], [("reports B", []), ("builds A", [])])
            self.assertEqual(self.cli("--panel"), ("reports B", ""))
        self.command.assert_called_once()

    def test_concurrent_cold_and_expired_calls_share_one_refresh(self):
        """A throttled duplicate must not replace a successful refresh or consume a panel turn."""
        self.layout.builtins = ["codex"]
        self.custom({"id": "builds", "text": "A"}, {"id": "reports", "text": "B"})
        rows = self.command(self.layout.commands["command:custom"]["command"])
        flock = fcntl.flock
        with mock.patch.dict(os.environ, {"NO_COLOR": "1"}):
            for state, warm_turn in (("cold", "builds A"), ("expired", "reports B")):
                with self.subTest(cache=state):
                    if state == "expired":
                        os.utime(self.cache, (0, 0))
                    refreshing, contending, release = (threading.Event() for _ in range(3))

                    def refresh(command):
                        if refreshing.is_set():
                            contending.set()
                            return None  # The second provider request would be throttled.
                        refreshing.set()
                        if not release.wait(5):
                            raise AssertionError("No concurrent panel invocation")
                        return rows

                    def observe_lock(fd, mode):
                        try:
                            return flock(fd, mode)
                        except BlockingIOError:
                            contending.set()
                            raise

                    self.command.reset_mock()
                    self.command.side_effect = refresh
                    with (mock.patch.object(fcntl, "flock", side_effect=observe_lock),
                          ThreadPoolExecutor(max_workers=2) as pool):
                        first = pool.submit(usage_panel.render)
                        try:
                            self.assertTrue(refreshing.wait(5))
                            second = pool.submit(usage_panel.render)
                            self.assertTrue(contending.wait(5))
                        finally:
                            release.set()
                        self.assertCountEqual([first.result(timeout=30), second.result(timeout=30)],
                                              [("codex quota │ builds A", []), ("codex quota │ reports B", [])])
                    self.command.assert_called_once_with(self.layout.commands["command:custom"]["command"])
                    with mock.patch.object(runtime, "host_coordination_lock",
                                           side_effect=AssertionError("Warm read took the refresh lock")):
                        self.assertEqual(self.cli("--panel"), (f"codex quota │ {warm_turn}", ""))
                    self.command.assert_called_once_with(self.layout.commands["command:custom"]["command"])

    def test_opt_outs_and_minimax_dedup_precede_rotation(self):
        """Only enabled sources run, and the custom MiniMax row enters rotation only on its own."""
        self.custom({"id": "minimax", "text": "external"}, {"id": "reports", "text": "B"})
        self.layout.commands["command:custom"]["enabled"] = False
        with mock.patch.dict(os.environ, {"NO_COLOR": "1"}):
            self.assertEqual(self.cli("--panel"), ("", ""))
            self.assertFalse(paths.usage_panel_state().exists())
            self.command.assert_not_called()
            for collect in self.collectors.values():
                collect.assert_not_called()
            self.snapshot.assert_not_called()

            self.layout.commands["command:custom"]["enabled"] = True
            self.layout.builtins = ["mcode"]
            self.assertEqual(self.cli("--panel"), ("mcode quota │ reports B", ""))
            self.assertEqual(self.cli("--panel"), ("mcode quota │ reports B", ""))
            self.assertEqual(self.cli("all"), ("mcode quota │ reports B", ""))
            self.layout.builtins = []
            self.assertEqual(self.cli("--panel"), ("minimax external", ""))
            self.assertEqual(self.cli("--panel"), ("reports B", ""))
        self.command.assert_called_once()
        self.assertEqual(self.collectors["mcode"].call_count, 3)
        self.collectors["claude"].assert_not_called()
        self.collectors["codex"].assert_not_called()
        self.snapshot.assert_not_called()

    def test_missing_data_and_failed_provider_leave_neighbors_visible(self):
        """One failure must leave other quotas usable and keep raw errors out of the panel."""
        self.layout.builtins = ["claude", "codex"]
        self.collectors["claude"].side_effect = RuntimeError("private fixture detail")
        self.custom({"id": "empty", "text": " "}, {"id": "reports", "text": "B"},
                    {"id": "reports", "text": "duplicate"})
        with mock.patch.dict(os.environ, {"NO_COLOR": "1"}):
            expected = f"{usage.PLACEHOLDER_USAGE} │ codex quota │ reports B"
            for _ in range(2):
                line, errors = self.cli("--panel")
                self.assertEqual(line, expected)
                self.assertIn("agent-box usage claude --json", errors)
                self.assertNotIn("private fixture detail", errors)

            cursor = paths.usage_panel_state()
            previous = cursor.read_bytes()
            self.custom({"id": "empty", "text": " "})
            line, errors = self.cli("--panel")
            self.assertEqual(line, f"{usage.PLACEHOLDER_USAGE} │ codex quota │ Custom —")
            self.assertIn("Custom: Usage unavailable", errors)
            self.assertEqual(cursor.read_bytes(), previous)

    def test_widget_and_terminal_treat_custom_markup_as_text(self):
        """Tags, entities and terminal escapes cannot style neighboring values."""
        self.layout.builtins = ["codex"]
        self.custom({"id": "reports", "text": '<b>&" \x1b[31mA</b>'}, {"id": "builds", "text": "B"})
        magenta = usage_display.CUSTOM["magenta"]
        line, errors = self.cli("--panel")
        self.assertEqual(errors, "")
        self.assertEqual(line, '<font color="#008875">codex quota</font> │ '
                               f'<font color="{magenta}">&lt;b&gt;&amp;&quot; [31mA&lt;/b&gt;</font>')
        terminal, _ = self.cli("all")
        expected = (self.ansi("codex quota", "#008875"), self.ansi('<b>&" [31mA</b>', magenta),
                    self.ansi("B", usage_display.CUSTOM["green"]))
        self.assertEqual(terminal, " │ ".join(expected))
        with mock.patch.dict(os.environ, {"NO_COLOR": "1"}):
            self.assertEqual(self.cli("--panel"), ("codex quota │ builds B", ""))
            self.assertEqual(self.cli("--panel"), ('codex quota │ reports ‹b›＆" [31mA‹/b›', ""))
            self.assertEqual(self.cli("all"), ('codex quota │ reports <b>&" [31mA</b> │ builds B', ""))

    def test_one_line_command_keeps_its_single_value(self):
        """A first-line command works without an ID or a session cursor."""
        self.layout.commands["command:custom"] = {
            "name": "Balance", "command": r"printf '12 left\nignored\n'", "enabled": True,
        }
        with mock.patch.dict(os.environ, {"NO_COLOR": "1"}):
            self.assertEqual(self.cli("--panel"), ("Balance 12 left", ""))
            self.assertEqual(self.cli("--panel"), ("Balance 12 left", ""))
        self.command.assert_called_once()
        self.assertFalse(paths.usage_panel_state().exists())

    def test_two_mixed_width_groups_run_all_six_combinations_on_independent_cursors(self):
        """Full reads leave both cursors untouched and missing pools retain their assigned color."""
        self.layout = Layout({
            "enabled": ["claude", "codex", "mcode", "agy", "agy-third-party"],
            "commands": {
                "command:reports": {"name": "Reports", "command": "printf '<8&>'", "enabled": True},
                "command:disabled": {"name": "Disabled", "command": "exit 99"},
            },
            "groups": {
                "Providers": ["claude", "codex"],
                "Mixed": ["agy-third-party", "command:reports", "agy"],
            },
            "order": ["mcode", "group:Providers", "group:Mixed", "command:custom"],
            "colors": {
                "mcode": "olive", "claude": "#123456", "codex": "cyan",
                "agy": "#446688", "agy-third-party": "#AA5511", "command:reports": "green",
            },
        })
        self.custom({"id": "one", "text": "One"}, {"id": "two", "text": "Two"})
        now = time.time()
        payload = {"quota": {"gemini-5h": {"remaining_fraction": 0.71, "reset_in_seconds": 3600}}}
        self.snapshot.return_value = {"provider": "agy", "windows": usage.agy_usage_windows(payload, now)}
        fixed = ("mcode quota", "#777c19")
        pair = [("claude quota", "#123456"), ("codex quota", "#008d90")]
        mixed = [(usage.PLACEHOLDER_USAGE, "#aa5511"), ("<8&>", "#518433"), ("71/— · 1h0m/—", "#446688")]
        custom = [("One", "#aa4a9c"), ("Two", "#518433")]

        def terminal(rows):
            return " │ ".join(self.ansi(value, color) for value, color in rows)

        def panel(rows):
            return " │ ".join(f'<font color="{color}">{html.escape(value)}</font>' for value, color in rows)

        def cursor(path):
            return path.read_bytes() if path.exists() else None

        terminal_state, panel_state = paths.usage_terminal_state(), paths.usage_panel_state()
        all_values = terminal([fixed, *pair, *mixed, *custom])
        with mock.patch.object(usage.time, "time", return_value=now):
            for index in range(6):
                with self.subTest(turn=index):
                    rows = [fixed, pair[index % 2], mixed[index % 3], custom[index % 2]]
                    previous_panel = cursor(panel_state)
                    self.assertEqual(self.cli(), (terminal(rows), ""))
                    previous_terminal = cursor(terminal_state)
                    self.assertEqual(self.cli("all"), (all_values, ""))
                    self.assertEqual(statusline.render(json.dumps(payload)), f"prompt │ {all_values}")
                    self.assertEqual(cursor(panel_state), previous_panel)
                    self.assertEqual(cursor(terminal_state), previous_terminal)
                    self.assertEqual(self.cli("--panel"), (panel(rows), ""))
                    self.assertEqual(cursor(terminal_state), previous_terminal)
            with mock.patch.dict(os.environ, {"NO_COLOR": "1"}):
                self.assertEqual(self.cli()[0], f"mcode quota │ claude quota │ Third-party {usage.PLACEHOLDER_USAGE} │ one One")
                self.assertIn(f"Third-party {usage.PLACEHOLDER_USAGE}", self.cli("--panel")[0])
                self.assertIn("Reports ‹8＆›", self.cli("--panel")[0])
        self.assertCountEqual(self.command.call_args_list, [
            mock.call(self.layout.commands["command:custom"]["command"]), mock.call("printf '<8&>'", structured=False),
        ])

    def test_configured_groups_keep_their_place_when_slots_are_disabled_or_reordered(self):
        """Rotating configured slots keeps each display's last position through layout changes."""
        layout = {
            "commands": {"command:reports": {"name": "Reports", "command": "printf D", "enabled": True}},
            "groups": {
                "Configured": ["claude", "codex", "mcode", "command:reports"],
                "Pools": ["agy", "agy-third-party"],
            },
        }
        self.layout = Layout(layout)
        self.layout.builtins = ["agy", "agy-third-party"]
        pools = {"agy": usage_display.Segment("X", ""), "agy-third-party": usage_display.Segment("Y", "")}
        turns = (
            ("ABCD", "claude quota", "Gemini X"),
            ("ABD", "codex quota", "Third-party Y"),
            ("ABCD", "mcode quota", "Gemini X"),  # C returns to its configured slot.
            ("ABD", "Reports D", "Third-party Y"),  # The last slot, C, is now disabled.
            ("", "", "Gemini X"),  # Only the pool group advances.
            ("ABCD", "claude quota", "Third-party Y"),
            ("ABCD", "codex quota", "Gemini X"),
        )
        with (mock.patch.object(usage, "_agy_display", return_value=pools),
              mock.patch.dict(os.environ, {"NO_COLOR": "1"})):
            for enabled, configured, pool in turns:
                with self.subTest(enabled=enabled, configured=configured):
                    self.layout.builtins = ["agy", "agy-third-party",
                                            *(key for letter, key in zip("ABC", ("claude", "codex", "mcode"))
                                              if letter in enabled)]
                    layout["commands"]["command:reports"]["enabled"] = "D" in enabled
                    expected = usage.join_segments(configured, pool)
                    self.assertEqual(self.cli(), (expected, ""))
                    self.assertEqual(self.cli("--panel"), (expected, ""))
                    if not enabled:
                        self.layout.builtins = []
                        self.assertEqual(self.cli(), ("", ""))
                        self.assertEqual(self.cli("--panel"), ("", ""))
                        self.layout.builtins = ["agy", "agy-third-party"]

            layout["groups"]["Configured"] = ["claude", "mcode", "codex", "command:reports"]
            for configured, pool in (("Reports D", "Third-party Y"), ("claude quota", "Gemini X"),
                                     ("mcode quota", "Third-party Y"), ("codex quota", "Gemini X")):
                with self.subTest(reordered=configured):
                    expected = usage.join_segments(configured, pool)
                    self.assertEqual(self.cli(), (expected, ""))
                    self.assertEqual(self.cli("--panel"), (expected, ""))

    def test_named_cache_follows_its_command_id_across_layout_changes(self):
        """Only changing a command's text makes its warm result unusable."""
        command = {"name": "Z", "command": "printf A", "enabled": True}
        commands = {"command:z": command}
        self.layout = Layout({"commands": commands})
        with mock.patch.dict(os.environ, {"NO_COLOR": "1"}):
            self.assertEqual(statusline.render("{}"), "prompt │ Z —")
            self.command.assert_not_called()
            self.assertEqual(self.cli(), ("Z A", ""))
            self.command.assert_called_once_with("printf A", structured=False)
            self.command.reset_mock()

            commands["command:a"] = {"name": "Other", "command": "printf other", "enabled": False}
            self.assertEqual(statusline.render("{}"), "prompt │ Z A")
            self.assertEqual(self.cli(), ("Z A", ""))

            del commands["command:a"]
            self.assertEqual(statusline.render("{}"), "prompt │ Z A")
            self.assertEqual(self.cli("--panel"), ("Z A", ""))

            command["enabled"] = False
            self.assertEqual(statusline.render("{}"), "prompt")
            self.assertEqual(self.cli(), ("", ""))
            command["enabled"] = True
            self.assertEqual(statusline.render("{}"), "prompt │ Z A")
            self.assertEqual(self.cli("all"), ("Z A", ""))
            self.command.assert_not_called()

            command["command"] = "printf B"
            self.assertEqual(statusline.render("{}"), "prompt │ Z —")
            self.command.assert_not_called()
            self.assertEqual(self.cli(), ("Z B", ""))
            self.assertEqual(statusline.render("{}"), "prompt │ Z B")
            self.assertEqual(self.cli("--panel"), ("Z B", ""))
            self.command.assert_called_once_with("printf B", structured=False)

    def test_output_mode_changes_invalidate_a_warm_script_cache(self):
        """The same command can switch from a plain first line to rotating structured rows."""
        self.custom({"id": "builds", "text": "A"}, {"id": "reports", "text": "B"})
        script = self.layout.commands["command:custom"]
        del script["output"]
        with mock.patch.dict(os.environ, {"NO_COLOR": "1"}):
            self.assertEqual(self.cli(), (f"Custom {usage.CUSTOM_HEADER}", ""))
            script["output"] = "multi"
            self.assertEqual(statusline.render("{}"), "prompt │ Custom —")
            self.assertEqual(self.command.call_count, 1)
            self.assertEqual(self.cli(), ("builds A", ""))
            self.assertEqual(statusline.render("{}"), "prompt │ builds A │ reports B")
            self.assertEqual(self.cli(), ("reports B", ""))
        self.assertEqual(self.command.call_args_list, [
            mock.call(script["command"], structured=False), mock.call(script["command"]),
        ])

    def test_named_cold_and_expired_refreshes_are_parallel_and_deduplicated(self):
        """Slow scripts share their refreshes without hiding another command's successful value."""
        self.layout.builtins = ["codex"]
        self.layout.commands = {
            "command:failed": {"name": "Failed", "command": "fail fixture", "enabled": True},
            "command:healthy": {"name": "Healthy", "command": "healthy fixture", "enabled": True},
            "command:off": {"name": "Off", "command": "off fixture"},
        }
        plain = "codex quota │ Failed — │ Healthy 12"
        with mock.patch.dict(os.environ, {"NO_COLOR": "1"}):
            for expired in (False, True):
                with self.subTest(expired=expired):
                    if expired:
                        for key in ("command:failed", "command:healthy"):
                            os.utime(paths.named_usage_cache(key), (0, 0))
                    scripts = threading.Barrier(2, timeout=5)

                    def run(command, *, structured):
                        self.assertFalse(structured)
                        scripts.wait()
                        return None if command == "fail fixture" else "12"

                    self.command.reset_mock()
                    self.command.side_effect = run
                    with ThreadPoolExecutor(max_workers=2) as pool:
                        calls = [pool.submit(usage_panel.render) for _ in range(2)]
                        for call in calls:
                            line, diagnostics = call.result(timeout=8)
                            self.assertEqual(line, plain)
                            self.assertEqual(len(diagnostics), 1)
                            self.assertIn("Failed: Usage unavailable", diagnostics[0])
                    self.assertEqual(statusline.render("{}"), f"prompt │ {plain}")
                    self.assertCountEqual(self.command.call_args_list, [
                        mock.call("fail fixture", structured=False), mock.call("healthy fixture", structured=False),
                    ])
            for key in ("command:failed", "command:healthy"):
                cache = paths.named_usage_cache(key)
                self.assertEqual(cache.stat().st_mode & 0o077, 0)
                self.assertNotIn("fixture", cache.read_text())
            self.assertFalse(paths.named_usage_cache("command:off").exists())

    def test_status_line_queues_expired_scripts_in_both_modes(self):
        """Without usable output, redraws show placeholders and leave the shell to the refresh worker."""
        self.layout.commands = {
            "command:line": {"name": "Line", "command": "printf 12", "enabled": True},
            "command:multi": {"name": "Multi", "command": "multi fixture", "enabled": True, "output": "multi"},
            "command:off": {"name": "Off", "command": "off fixture", "enabled": False},
        }

        def run(command, *, structured=True):
            return [{"id": "quota", "text": "8"}] if structured else "12"

        self.command.side_effect = run
        active = ("command:line", "command:multi")
        expected = [mock.call(key, paths.named_usage_cache(key)) for key in active]
        with mock.patch.dict(os.environ, {"NO_COLOR": "1"}):
            for expired in (False, True):
                with self.subTest(expired=expired):
                    if expired:
                        for key in active:
                            os.utime(paths.named_usage_cache(key), (0, 0))
                    self.command.reset_mock()
                    self.refresh.reset_mock()
                    self.assertEqual(statusline.render("{}"), "prompt │ Line — │ Multi —")
                    self.command.assert_not_called()
                    self.assertEqual(self.refresh.call_args_list, expected)

                    self.assertEqual(self.cli("all"), ("Line 12 │ quota 8", ""))
                    self.refresh.reset_mock()
                    self.assertEqual(statusline.render("{}"), "prompt │ Line 12 │ quota 8")
                    self.refresh.assert_not_called()
        self.assertFalse(paths.named_usage_cache("command:off").exists())

    def test_failed_scripts_keep_the_original_observation_through_retries(self):
        """Neither a failed refresh nor its cooldown may hide recent output or extend its lifetime."""
        self.layout.commands["command:balance"] = {"name": "Balance", "command": "printf 12", "enabled": True}
        self.custom({"id": "builds", "text": "8"}, {"id": "reports", "text": "4"})
        caches = [paths.named_usage_cache(key) for key in self.layout.commands]
        original = "Balance 12 │ builds 8 │ reports 4"
        marked = "Balance ~12 │ builds ~8 │ reports ~4"
        observed = 1_800_000_000

        def stamp_caches(when):
            # The filesystem clock is independent of the simulated redraw time.
            for cache in caches:
                os.utime(cache, (when, when))

        with (mock.patch.dict(os.environ, {"NO_COLOR": "1"}),
              mock.patch.object(usage.time, "time", return_value=observed) as clock):
            self.assertEqual(self.cli("all"), (original, ""))
            stamp_caches(observed)
            self.command.return_value = None
            queued = [mock.call(key, paths.named_usage_cache(key)) for key in self.layout.commands]
            for age, expected, turn in ((60, original, "Balance 12 │ builds 8"),
                                        (120, original, "Balance 12 │ reports 4"),
                                        (600, marked, "Balance ~12 │ builds ~8")):
                with self.subTest(age=age):
                    clock.return_value = observed + age
                    self.command.reset_mock()
                    self.refresh.reset_mock()
                    self.assertEqual(statusline.render("{}"), f"prompt │ {expected}")
                    self.command.assert_not_called()
                    self.assertCountEqual(self.refresh.call_args_list, queued)

                    line, errors = self.cli("--panel")
                    stamp_caches(clock.return_value)
                    self.assertEqual(line, turn)
                    self.assertIn("Balance: Usage unavailable", errors)
                    self.assertIn("Custom: Usage unavailable", errors)

                    clock.return_value += 59
                    self.refresh.reset_mock()
                    self.assertEqual(statusline.render("{}"), f"prompt │ {expected}")
                    self.refresh.assert_not_called()
                    self.assertEqual(self.cli(), (turn, errors))
                    self.assertEqual(self.command.call_count, 2)

            clock.return_value = observed + 3599
            self.assertEqual(statusline.render("{}"), f"prompt │ {marked}")
            clock.return_value = observed + 3600
            self.assertEqual(statusline.render("{}"), "prompt │ Balance — │ Custom —")
            self.assertEqual(self.cli("--panel")[0], "Balance — │ Custom —")

    def test_changed_script_cannot_inherit_output_from_a_failed_refresh(self):
        """A replacement command must start empty even if the previous command has retained values."""
        self.layout.commands["command:balance"] = {"name": "Balance", "command": "printf 12", "enabled": True}
        self.custom({"id": "builds", "text": "8"})
        with mock.patch.dict(os.environ, {"NO_COLOR": "1"}):
            self.assertEqual(self.cli("all"), ("Balance 12 │ builds 8", ""))
            expired = time.time() - 900
            for key in self.layout.commands:
                os.utime(paths.named_usage_cache(key), (expired, expired))
            self.command.return_value = None
            self.assertEqual(self.cli("--panel")[0], "Balance ~12 │ builds ~8")
            for command in self.layout.commands.values():
                command["command"] += " # changed"
            self.assertEqual(statusline.render("{}"), "prompt │ Balance — │ Custom —")
            self.assertEqual(self.cli("--panel")[0], "Balance — │ Custom —")
            self.assertEqual(statusline.render("{}"), "prompt │ Balance — │ Custom —")

    def test_provider_machine_modes_skip_command_collection_and_leave_cursors(self):
        """Disabling both pools suppresses aggregate requests while explicit queries remain available."""
        self.layout = Layout({
            "enabled": ["codex"],
            "commands": {"command:reports": {"name": "Reports", "command": "exit 1", "enabled": True}},
            "groups": {"Team": ["codex", "command:reports"]},
        })
        self.snapshot.side_effect = lambda provider, **kwargs: {
            "provider": provider, "fresh": True, "windows": [],
        }
        aggregate, _ = self.cli("--json", "--no-cache")
        self.assertEqual([row["provider"] for row in json.loads(aggregate)], ["codex"])
        self.snapshot.assert_called_once_with("codex", no_cache=True, allow_refresh=True)
        self.snapshot.reset_mock()
        self.assertEqual(json.loads(self.cli("agy", "--json")[0])["provider"], "agy")
        self.snapshot.assert_called_once_with("agy", no_cache=False, allow_refresh=True)
        self.command.assert_not_called()
        self.assertFalse(paths.usage_terminal_state().exists())
        self.assertFalse(paths.usage_panel_state().exists())

    def test_terminal_and_panel_render_each_builtin_in_its_default_color(self):
        """Compact displays distinguish all providers and both Antigravity pools by color."""
        self.layout.builtins = ["claude", "codex", "mcode", "agy", "agy-third-party"]
        quota = {"gemini-5h": {"remaining_fraction": 1}, "3p-weekly": {"remaining_fraction": 1}}
        self.snapshot.return_value = {"windows": usage.agy_usage_windows({"quota": quota}, time.time())}
        rows = (
            ("claude quota", "#b35b30"),
            ("codex quota", "#008875"),
            ("mcode quota", "#da2a65"),
            ("100/— · —/—", "#9060ce"),
            ("—/100 · —/—", "#d97757"),
        )

        terminal = " │ ".join(self.ansi(value, color) for value, color in rows)
        panel = " │ ".join(f'<font color="{color}">{value}</font>' for value, color in rows)
        self.assertEqual(self.cli(), (terminal, ""))
        self.assertEqual(self.cli("--panel"), (panel, ""))

    def test_aggregate_renders_each_antigravity_pool_in_its_own_segment(self):
        """A missing pool must never shift its neighbor's color, order or identity."""
        self.layout.builtins = ["codex", "agy", "agy-third-party"]
        self.custom({"id": "reports", "text": "A"})
        pools = (
            ("gemini-5h", {"remaining_fraction": 0.71, "reset_in_seconds": 3600},
             "Gemini", "#9060ce", "71/— · 1h0m/—", []),
            ("3p-5h", {"remaining_fraction": 0.42, "reset_in_seconds": 600},
             "Third-party", "#d97757", "42/— · 10m/—", ["3p"]),
        )

        now = time.time()
        with mock.patch.object(usage.time, "time", return_value=now):
            for indexes in ((0, 1), (0,), (1,), ()):
                with self.subTest(pools=indexes):
                    selected = [pools[i] for i in indexes]
                    payload = {"quota": {key: bucket for key, bucket, *_ in selected}}
                    windows = usage.agy_usage_windows(payload, now)
                    agy = {"provider": "agy", "windows": windows}

                    def snapshot(provider, **kwargs):
                        if provider == "codex":
                            return {"provider": "codex", "windows": []}
                        self.assertEqual(provider, "agy")
                        return agy

                    self.snapshot.side_effect = snapshot
                    self.snapshot.reset_mock()
                    actual, errors = self.cli("all")
                    segments = [self.ansi("codex quota", "#008875")]
                    compact = [(label, color, value if index in indexes else usage.PLACEHOLDER_USAGE)
                               for index, (_, _, label, color, value, _) in enumerate(pools)]
                    segments.extend(self.ansi(value, color) for _, color, value in compact)
                    segments.append(self.ansi("A", usage_display.CUSTOM["magenta"]))
                    self.assertEqual((actual, errors), (" │ ".join(segments), ""))
                    self.snapshot.assert_called_once_with("agy", allow_refresh=True)
                    self.snapshot.reset_mock()
                    self.assertEqual(statusline.render(json.dumps(payload)), f"prompt │ {actual}")
                    if selected:
                        self.snapshot.assert_not_called()
                    else:
                        self.snapshot.assert_called_once_with("agy", allow_refresh=False, _cache_only=True)

                    plain_pools = [f"{label} {value}" for _, _, label, _, value, _ in selected]
                    plain = " │ ".join(("codex quota", *(f"{label} {value}" for label, _, value in compact), "reports A"))
                    with mock.patch.dict(os.environ, {"NO_COLOR": "1"}):
                        self.assertEqual(self.cli("all"), (plain, ""))
                        self.assertEqual(statusline.render(json.dumps(payload)), f"prompt │ {plain}")
                    self.assertEqual(self.cli("agy"), (" / ".join(plain_pools) or usage.PLACEHOLDER_USAGE, ""))
                    aggregate, err = self.cli("all", "--json")
                    self.assertEqual(err, "")
                    self.assertNotIn("\x1b", aggregate)
                    self.assertNotIn("reports", aggregate)
                    codex, antigravity = json.loads(aggregate)
                    self.assertEqual(codex["provider"], "codex")
                    self.assertEqual(antigravity["provider"], "agy")
                    self.assertEqual([w["models"] for w in antigravity["windows"]],
                                     [models for *_, models in selected])
                    self.assertEqual(json.loads(self.cli("agy", "--json")[0]), antigravity)

    def test_compact_antigravity_keeps_empty_slots_after_refresh_failure(self):
        """A reset clears the text but preserves each enabled pool’s slot and color."""
        self.layout.builtins = ["agy", "agy-third-party"]
        now = 10_000
        expired = {
            "gemini-5h": {"remaining_fraction": 0, "reset_time": now},
            "3p-5h": {"remaining_fraction": 0, "reset_time": now - 1},
        }
        live = (
            ("gemini-weekly", {"remaining_fraction": 1}, "Gemini", "#9060ce", "—/100 · —/—"),
            ("3p-weekly", {"remaining_fraction": 0.42, "reset_in_seconds": 600}, "Third-party", "#d97757", "—/42 · —/10m"),
        )
        error = "agy: Antigravity usage command failed"
        with mock.patch.object(usage.time, "time", return_value=now):
            for indexes in ((0, 1), (0,), (1,), ()):
                with self.subTest(current_pools=indexes):
                    active = [live[i] for i in indexes]
                    payload = {"quota": {**expired, **{key: bucket for key, bucket, *_ in active}}}
                    windows = usage.agy_usage_windows(payload, now)
                    snapshot = {"provider": "agy", "fresh": False, "source": "cache", "observed_at": now - 60,
                                "windows": windows, "error": error}
                    self.snapshot.return_value = snapshot
                    compact = [(color, value if index in indexes else usage.PLACEHOLDER_USAGE)
                               for index, (_, _, _, color, value) in enumerate(live)]
                    terminal = " │ ".join(self.ansi(value, color) for color, value in compact)
                    panel = " │ ".join(f'<font color="{color}">{value}</font>' for color, value in compact)

                    self.assertEqual(self.cli("all"), (terminal, ""))
                    self.assertEqual(self.cli("--panel"), (panel, f"{error}\n"))
                    self.snapshot.reset_mock()
                    self.assertEqual(statusline.render(json.dumps(payload)), f"prompt │ {terminal}")
                    self.snapshot.assert_not_called()

                    labeled = {label: value for _, _, label, _, value in active}
                    diagnostic = " / ".join(f"{label} {labeled.get(label, usage.PLACEHOLDER_USAGE)}"
                                            for _, _, label, _, _ in live)
                    self.assertEqual(self.cli("agy"), (diagnostic, f"{error}\n"))
                    self.assertEqual(json.loads(self.cli("agy", "--json")[0]), snapshot)
