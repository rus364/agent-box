"""Exercise panel collection, rotation and the shared quota display."""
import contextlib
import fcntl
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

from agent_box import cli, paths, runtime, statusline, usage, usage_display, usage_panel
from agent_box.config import StatuslineConfig


class UsagePanelTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        runtime = root / "login"
        runtime.mkdir(mode=0o700)
        self.enterContext(mock.patch.dict(os.environ, {"XDG_RUNTIME_DIR": str(root / "unused")}, clear=True))
        self.enterContext(mock.patch.object(paths, "HOST_RUNTIME_DIR", runtime))
        self.enterContext(mock.patch.object(usage, "CUSTOM_USAGE_CACHE", root / "cache" / "custom.json"))
        self.blocks = StatuslineConfig()
        self.project_config = self.enterContext(mock.patch("agent_box.project_config.load", return_value={}))
        self.enterContext(mock.patch.object(usage, "configured_usage_blocks", return_value=self.blocks))
        self.enterContext(mock.patch.object(statusline, "format_prompt", return_value="prompt"))
        self.collectors = {
            provider: self.enterContext(mock.patch.object(usage, f"{provider}_usage", return_value=f"{provider} quota"))
            for provider in ("claude", "codex", "mcode")
        }
        self.snapshot = self.enterContext(mock.patch.object(usage, "usage_snapshot"))
        self.command = self.enterContext(mock.patch.object(usage, "run_custom_command", wraps=usage.run_custom_command))

    def custom(self, *rows):
        self.blocks.custom_usage = True
        self.blocks.command = f"printf '%s\\n' {usage.CUSTOM_HEADER} {shlex.quote(json.dumps(rows))}"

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
        self.blocks.codex_usage = True
        self.custom({"id": "builds", "text": "A", "color": "green"}, {"id": "reports", "text": "B"})
        green, magenta = (usage_display.CUSTOM[name] for name in ("green", "magenta"))
        builtin = '<font color="#0084b8">codex quota</font>'

        self.assertEqual(self.cli("--panel"), (f'{builtin} │ <font color="{green}">A</font>', ""))
        self.project_config.assert_called_once_with()
        cursor = paths.usage_panel_state()
        self.assertEqual(cursor.parent, paths.HOST_RUNTIME_DIR)
        first = cursor.read_bytes()
        terminal, errors = self.cli("all")
        self.assertEqual(errors, "")
        expected = (self.ansi("codex quota", "#0084b8"), self.ansi("A", green), self.ansi("B", magenta))
        self.assertEqual(terminal, " │ ".join(expected))
        self.assertEqual(statusline.render("{}"), f"prompt │ {terminal}")
        self.assertEqual(cursor.read_bytes(), first)
        self.assertEqual(self.cli("--panel"), (f'{builtin} │ <font color="{magenta}">B</font>', ""))
        self.assertEqual(self.cli("--panel"), (f'{builtin} │ <font color="{green}">A</font>', ""))
        self.command.assert_called_once_with(self.blocks.command)

    def test_rotation_tracks_available_ids_across_cache_refreshes(self):
        """Surviving pending IDs keep their turns as other IDs arrive or disappear."""
        fixture = Path(self.enterContext(tempfile.TemporaryDirectory())) / "usage.txt"
        self.blocks.custom_usage = True
        self.blocks.command = f"/bin/cat {shlex.quote(str(fixture))}"
        self.blocks.codex_usage = True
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
                    if usage.CUSTOM_USAGE_CACHE.exists():
                        os.utime(usage.CUSTOM_USAGE_CACHE, (0, 0))
                    self.assertEqual(self.cli("--panel"), (f"codex quota │ {expected.lower()} {expected}", ""))
        self.assertEqual(self.command.call_args_list, [mock.call(self.blocks.command)] * len(refreshes))

    def test_alternating_permutations_give_every_id_a_turn(self):
        """Changing row order on every invocation cannot starve a continuously available ID."""
        segments = {value: usage_display.Segment(value, "", value.lower()) for value in "ABC"}
        turns = [
            usage_panel._next_segment([segments[value] for value in order], "command").text
            for order in ("ABC", "ACB") * 3
        ]
        self.assertEqual(turns, list("ABCABC"))

    def test_duplicate_cursor_entries_do_not_consume_extra_turns(self):
        """A duplicate cursor digest cannot repeat the last display or a waiting turn."""
        self.custom(*({"id": value.lower(), "text": value} for value in "ABC"))
        with mock.patch.dict(os.environ, {"NO_COLOR": "1"}):
            self.assertEqual(self.cli("--panel"), ("a A", ""))
            cursor = paths.usage_panel_state()
            record = cursor.read_bytes()
            width = len(record) // 3
            a, b, c = (record[i:i + width] for i in range(0, len(record), width))
            cursor.write_bytes(a + a + c + c + b)
            self.assertEqual(self.cli("--panel"), ("c C", ""))
            self.assertEqual(cursor.read_bytes(), c + b + a)

    def test_changed_command_restarts_rotation_with_the_same_ids(self):
        """A different command starts at its first ID even when the old cache is warm."""
        self.custom({"id": "builds", "text": "A"}, {"id": "reports", "text": "B"})
        original = self.blocks.command
        with mock.patch.dict(os.environ, {"NO_COLOR": "1"}):
            self.assertEqual(self.cli("--panel"), ("builds A", ""))
            self.blocks.command += " # different command"
            self.assertEqual(self.cli("--panel"), ("builds A", ""))
            self.assertEqual(self.cli("--panel"), ("reports B", ""))
        self.assertEqual(self.command.call_args_list, [mock.call(original), mock.call(self.blocks.command)])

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
                self.assertCountEqual([call.result(timeout=5) for call in calls], [("reports B", []), ("builds A", [])])
            self.assertEqual(self.cli("--panel"), ("reports B", ""))
        self.command.assert_called_once()

    def test_concurrent_cold_and_expired_calls_share_one_refresh(self):
        """A throttled duplicate must not replace a successful refresh or consume a panel turn."""
        self.blocks.codex_usage = True
        self.custom({"id": "builds", "text": "A"}, {"id": "reports", "text": "B"})
        rows = self.command(self.blocks.command)
        flock = fcntl.flock
        with mock.patch.dict(os.environ, {"NO_COLOR": "1"}):
            for state, warm_turn in (("cold", "builds A"), ("expired", "reports B")):
                with self.subTest(cache=state):
                    if state == "expired":
                        os.utime(usage.CUSTOM_USAGE_CACHE, (0, 0))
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
                        self.assertCountEqual([first.result(timeout=5), second.result(timeout=5)],
                                              [("codex quota │ builds A", []), ("codex quota │ reports B", [])])
                    self.command.assert_called_once_with(self.blocks.command)
                    with mock.patch.object(runtime, "host_coordination_lock",
                                           side_effect=AssertionError("Warm read took the refresh lock")):
                        self.assertEqual(self.cli("--panel"), (f"codex quota │ {warm_turn}", ""))
                    self.command.assert_called_once_with(self.blocks.command)

    def test_opt_outs_and_minimax_dedup_precede_rotation(self):
        """Only enabled sources run, and the custom MiniMax row enters rotation only on its own."""
        self.custom({"id": "minimax", "text": "external"}, {"id": "reports", "text": "B"})
        self.blocks.custom_usage = False
        with mock.patch.dict(os.environ, {"NO_COLOR": "1"}):
            self.assertEqual(self.cli("--panel"), ("", ""))
            self.assertFalse(paths.usage_panel_state().exists())
            self.command.assert_not_called()
            for collect in self.collectors.values():
                collect.assert_not_called()
            self.snapshot.assert_not_called()

            self.blocks.custom_usage = self.blocks.mcode_usage = True
            self.assertEqual(self.cli("--panel"), ("mcode quota │ reports B", ""))
            self.assertEqual(self.cli("--panel"), ("mcode quota │ reports B", ""))
            self.assertEqual(self.cli("all"), ("mcode quota │ reports B", ""))
            self.blocks.mcode_usage = False
            self.assertEqual(self.cli("--panel"), ("minimax external", ""))
            self.assertEqual(self.cli("--panel"), ("reports B", ""))
        self.command.assert_called_once()
        self.assertEqual(self.collectors["mcode"].call_count, 3)
        self.collectors["claude"].assert_not_called()
        self.collectors["codex"].assert_not_called()
        self.snapshot.assert_not_called()

    def test_missing_data_and_failed_provider_leave_neighbors_visible(self):
        """One failure must leave other quotas usable and keep raw errors out of the panel."""
        self.blocks.claude_usage = self.blocks.codex_usage = True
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
            self.assertEqual(line, f"{usage.PLACEHOLDER_USAGE} │ codex quota │ —")
            self.assertIn("Custom usage unavailable", errors)
            self.assertEqual(cursor.read_bytes(), previous)

    def test_widget_and_terminal_treat_custom_markup_as_text(self):
        """Tags, entities and terminal escapes cannot style neighboring values."""
        self.blocks.codex_usage = True
        self.custom({"id": "reports", "text": '<b>&" \x1b[31mA</b>'}, {"id": "builds", "text": "B"})
        magenta = usage_display.CUSTOM["magenta"]
        line, errors = self.cli("--panel")
        self.assertEqual(errors, "")
        self.assertEqual(line, '<font color="#0084b8">codex quota</font> │ '
                               f'<font color="{magenta}">&lt;b&gt;&amp;&quot; [31mA&lt;/b&gt;</font>')
        terminal, _ = self.cli("all")
        expected = (self.ansi("codex quota", "#0084b8"), self.ansi('<b>&" [31mA</b>', magenta),
                    self.ansi("B", usage_display.CUSTOM["green"]))
        self.assertEqual(terminal, " │ ".join(expected))
        with mock.patch.dict(os.environ, {"NO_COLOR": "1"}):
            self.assertEqual(self.cli("--panel"), ("codex quota │ builds B", ""))
            self.assertEqual(self.cli("--panel"), ('codex quota │ reports ‹b›＆" [31mA‹/b›', ""))
            self.assertEqual(self.cli("all"), ('codex quota │ reports <b>&" [31mA</b> │ builds B', ""))

    def test_plain_custom_command_keeps_its_single_value(self):
        """A first-line command works without an ID or a session cursor."""
        self.blocks.custom_usage = True
        self.blocks.command = r"printf '12 left\nignored\n'"
        with mock.patch.dict(os.environ, {"NO_COLOR": "1"}):
            self.assertEqual(self.cli("--panel"), ("12 left", ""))
            self.assertEqual(self.cli("--panel"), ("12 left", ""))
        self.command.assert_called_once()
        self.assertFalse(paths.usage_panel_state().exists())

    def test_aggregate_renders_each_antigravity_pool_in_its_own_segment(self):
        """A missing pool must never shift its neighbor's color, order or identity."""
        self.blocks.codex_usage = self.blocks.agy_usage = True
        self.custom({"id": "reports", "text": "A"})
        pools = (
            ("gemini-5h", {"remaining_fraction": 0.71, "reset_in_seconds": 3600},
             "Gemini", "#566de0", "71/— · 1h0m/—", []),
            ("3p-5h", {"remaining_fraction": 0.42, "reset_in_seconds": 600},
             "Third-party", "#098469", "42/— · 10m/—", ["3p"]),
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
                    segments = [self.ansi("codex quota", "#0084b8")]
                    segments.extend(self.ansi(value, color) for _, _, _, color, value, _ in selected)
                    if not selected:
                        segments.append(self.ansi(usage.PLACEHOLDER_USAGE, "#566de0"))
                    segments.append(self.ansi("A", usage_display.CUSTOM["magenta"]))
                    self.assertEqual((actual, errors), (" │ ".join(segments), ""))
                    self.snapshot.assert_called_once_with("agy", allow_refresh=True)
                    self.snapshot.reset_mock()
                    self.assertEqual(statusline.render(json.dumps(payload)), f"prompt │ {actual}")
                    if selected:
                        self.snapshot.assert_not_called()
                    else:
                        self.snapshot.assert_called_once_with("agy", allow_refresh=False)

                    plain_pools = [f"{label} {value}" for _, _, label, _, value, _ in selected]
                    plain = " │ ".join(("codex quota", *(plain_pools or [usage.PLACEHOLDER_USAGE]), "reports A"))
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

    def test_compact_antigravity_hides_expired_pools_after_refresh_failure(self):
        """Reset pools must not occupy compact segments when another pool still has quota."""
        self.blocks.agy_usage = True
        now = 10_000
        expired = {
            "gemini-5h": {"remaining_fraction": 0, "reset_time": now},
            "3p-5h": {"remaining_fraction": 0, "reset_time": now - 1},
        }
        live = (
            ("gemini-weekly", {"remaining_fraction": 1}, "Gemini", "#566de0", "—/100 · —/—"),
            ("3p-weekly", {"remaining_fraction": 0.42, "reset_in_seconds": 600}, "Third-party", "#098469", "—/42 · —/10m"),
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
                    compact = [(color, value) for _, _, _, color, value in active] or [("#566de0", usage.PLACEHOLDER_USAGE)]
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
                    self.assertEqual(self.cli("agy"), (diagnostic, ""))
                    self.assertEqual(json.loads(self.cli("agy", "--json")[0]), snapshot)
