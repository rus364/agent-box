import unittest
from unittest import mock
from xml.etree import ElementTree

from agent_box import notify, usage_message
from agent_box.usage_config import LABELS, Layout

NOW = 1_800_000_000


def window(seconds, remaining, reset=3600, models=(), **extra):
    return {"seconds": seconds, "remaining": remaining, "reset_at": NOW + reset, "models": list(models), **extra}


def snapshot(provider, *windows, fresh=True, age=0):
    return {"provider": provider, "fresh": fresh, "observed_at": NOW - age, "windows": list(windows)}


def render(snapshots, commands):
    return usage_message.render([(LABELS[item["provider"]], item) for item in snapshots] + commands, NOW)


class UsageMessageTests(unittest.TestCase):
    def lines(self, text):
        root = ElementTree.fromstring(f"<message>{text}</message>")
        visible = "".join(root.itertext())
        self.assertLessEqual(len(visible), notify.TELEGRAM_TEXT_LIMIT)
        return visible.splitlines()

    def test_rows_align_and_fit_a_narrow_phone(self):
        """A wrapped or shifted row is unreadable on a phone, so the longest values must stay short and aligned."""
        text, = render([
            snapshot("claude", window(604800, 7, 6 * 86400 + 23 * 3600), window(18000, 100, 4 * 3600 + 59 * 60),
                     window(604800, 50, 86400, ["opus_extended"])),
            snapshot("agy", window(18000, 3), window(604800, 0)),
        ], [("Script", "95/98/19 · 3h29m/5d14h/4d0h")])
        rows = [line for line in self.lines(text) if "%" in line]
        self.assertEqual(len(rows), 8)
        self.assertLessEqual(max(map(len, rows)), 28)
        self.assertEqual({row.index("%") for row in rows}, {9})
        self.assertEqual({sum(row.count(cell) for cell in "█░") for row in rows}, {usage_message.BAR_CELLS})
        self.assertTrue(rows[0].startswith("5h"))

    def test_bar_is_full_or_empty_only_at_the_exact_limit(self):
        """A full bar at 99% or an empty one at 1% would misstate what can still be used."""
        bars = {percent: usage_message._line("5h", percent, "").count("█") for percent in (0, 1, 50, 99, 100)}
        cells = usage_message.BAR_CELLS
        self.assertEqual(bars, {0: 0, 1: 1, 50: cells // 2, 99: cells - 1, 100: cells})

    def test_missing_expired_and_retained_limits_are_told_apart(self):
        """A provider without data must stay visible, and limits kept after a failure must not look current."""
        part, = render([
            snapshot("codex"),
            snapshot("claude", window(18000, 40, -1), fresh=False, age=60),
            snapshot("mcode", window(18000, 40), window(604800, 9, unlimited=True), fresh=False, age=7200),
        ], [("<Script>", "")])
        text = "\n".join(self.lines(part))
        self.assertIn(f"Codex\n{usage_message.UNAVAILABLE}", text)
        self.assertIn(f"Claude\n{usage_message.UNAVAILABLE}", text)
        self.assertIn("MiniMax · 2h0m old\n5h     40%", text)
        self.assertIn("∞", text)
        self.assertIn("<Script>", text)

    def test_one_failing_provider_or_script_keeps_the_rest(self):
        """The message collects independent sources, so one crash must not cost the user every limit."""
        layout = Layout({"enabled": ["claude", "codex", "agy", "command:x"], "commands": {
            "command:x": {"name": "Balance", "command": "fixture", "enabled": True},
        }})

        def read(provider, **_):
            if provider == "codex":
                raise RuntimeError("broken")
            return snapshot(provider, window(18000, 80), window(18000, 70, models=["3p"]))

        with (
            mock.patch.object(usage_message.usage, "configured_usage_layout", return_value=layout),
            mock.patch.object(usage_message.usage, "usage_snapshot", side_effect=read),
            mock.patch.object(usage_message.usage, "_command_blocks", side_effect=RuntimeError("broken")),
            mock.patch.object(usage_message.time, "time", return_value=NOW),
        ):
            part, = usage_message.messages()
        text = "\n".join(self.lines(part))
        self.assertIn("Claude\n5h", text)
        self.assertIn(f"Codex\n{usage_message.UNAVAILABLE}", text)
        self.assertIn("Antigravity Gemini", text)
        self.assertNotIn("MiniMax", text)
        self.assertNotIn("third-party", text)
        self.assertIn(f"Balance\n{usage_message.UNAVAILABLE}", text)

    def test_configured_indicators_decide_the_content_and_order(self):
        """A second list of providers would miss a new one and ignore the order chosen for the other displays."""
        commands = {f"command:{name}": {"name": name, "command": "fixture", "enabled": name != "off"}
                    for name in ("first", "grouped", "off")}
        layout = Layout({
            "enabled": ["agy-third-party", "codex", "future", "agy"], "commands": commands,
            "groups": {"Team": ["codex", "command:grouped"]},
            "order": ["command:first", "agy-third-party", "group:Team", "command:off", "future", "agy"],
        })
        layout.builtins = ["agy-third-party", "codex", "future", "agy"]
        with (
            mock.patch.object(usage_message.usage, "configured_usage_layout", return_value=layout),
            mock.patch.object(layout, "rows", return_value=[
                "command:first", "agy-third-party", "group:Team", "command:off", "future", "agy"]),
            mock.patch.object(usage_message.usage, "usage_snapshot", side_effect=lambda provider, **_: snapshot(
                provider, window(18000, 80), window(18000, 70, models=["3p"]))) as read,
            mock.patch.object(usage_message.usage, "_command_usage", return_value=("5", False)),
            mock.patch.object(usage_message.time, "time", return_value=NOW),
        ):
            part, = usage_message.messages()
        titles = [block.splitlines()[0] for block in "\n".join(self.lines(part)).split("\n\n")[1:]]
        self.assertEqual(titles, ["first", "Antigravity third-party", "Codex", "grouped", "future",
                                  "Antigravity Gemini"])
        self.assertCountEqual([call.args[0] for call in read.call_args_list], ["agy", "codex", "future"])

    def test_failed_multi_value_script_keeps_its_name(self):
        """An empty rotating block must still tell the user which lookup failed."""
        layout = Layout({"commands": {
            "command:balance": {"name": "Balance", "command": "fixture", "enabled": True, "output": "multi"},
        }})
        with (
            mock.patch.object(usage_message.usage, "configured_usage_layout", return_value=layout),
            mock.patch.object(usage_message.usage, "_command_usage", return_value=(None, False)),
        ):
            part, = usage_message.messages()
        self.assertEqual(self.lines(part)[-2:], ["Balance", usage_message.UNAVAILABLE])

    def test_script_text_is_shown_literally_unless_it_uses_the_shared_shape(self):
        """A balance or a ratio is not a percentage and must not get a bar."""
        for text in ("73.06", "120/98 · 1h/2h", "5/6", "80 · 1h/2h"):
            self.assertEqual(usage_message._script_rows(text), [text])

    def test_script_bars_preserve_window_positions_and_age(self):
        """Skipped windows must not shift later bars or make a retained reading look current."""
        for value, labels in (
            ("83/— · 3h24m/—", ["5h"]),
            ("—/83 · —/3h24m", ["week"]),
            ("~95/98 · 3h29m/5d14h", ["~5h", "~week"]),
            ("∞/72 · —/5d0h", ["5h", "week"]),
            ("95/—/19 · 3h29m/—/4d0h", ["#1", "#3"]),
            ("~80 · 2h", ["~#1"]),
        ):
            with self.subTest(value=value):
                rows = usage_message._script_rows(value)
                self.assertEqual([row.split()[0] for row in rows], labels)
                self.assertTrue(all((row.endswith("∞") or row.index("%") == 9) and len(row) <= 28 for row in rows))

    def test_wide_script_headings_and_values_wrap_without_losing_text(self):
        """A wide glyph needs two cells and an accent must stay with the last base character."""
        title = "界" * 13 + "&e\u0301"
        value = "<" * 27
        part, = render([], [(title + "終", value + "終>")])
        self.assertEqual(self.lines(part)[2:], [title, "終", value, "終>"])

    def test_many_scripts_split_only_between_complete_sections(self):
        """Each Telegram message must parse independently and keep every script with its value."""
        commands = [(f"script-{i:02d}" + "x" * 19, "<&>" * 13) for i in range(81)]
        parts = render([], commands)
        self.assertGreater(len(parts), 1)
        sections = []
        for part in parts:
            header, *blocks = "\n".join(self.lines(part)).split("\n\n")
            self.assertEqual(header, usage_message.HEADER)
            self.assertTrue(blocks)
            for block in blocks:
                label, *rows = block.splitlines()
                sections.append((label, "".join(rows)))
        self.assertEqual(sections, commands)

    def test_oversized_provider_repeats_its_heading_and_keeps_whole_rows(self):
        """A large set of model limits must keep every row identifiable across message boundaries."""
        models = [f"M&{i:03d}" for i in range(200)]
        windows = [window(604800, 43, models=[model]) for model in models]
        parts = render([snapshot("claude", *windows)], [])
        self.assertGreater(len(parts), 1)
        rows = []
        for part in parts:
            header, blank, provider, *limits = self.lines(part)
            self.assertEqual((header, blank, provider), (usage_message.HEADER, "", "Claude"))
            self.assertTrue(limits)
            rows.extend(limits)
        self.assertEqual([row.split()[0] for row in rows], models)
        self.assertTrue(all("43%" in row and row.endswith("1h0m") for row in rows))


if __name__ == "__main__":
    unittest.main()
