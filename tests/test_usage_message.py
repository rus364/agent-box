import re
import unittest
from unittest import mock

from agent_box import usage_message
from agent_box.usage_config import Layout

NOW = 1_800_000_000


def window(seconds, remaining, reset=3600, models=(), **extra):
    return {"seconds": seconds, "remaining": remaining, "reset_at": NOW + reset, "models": list(models), **extra}


def snapshot(provider, *windows, fresh=True, age=0):
    return {"provider": provider, "fresh": fresh, "observed_at": NOW - age, "windows": list(windows)}


class UsageMessageTests(unittest.TestCase):
    def lines(self, text):
        return re.sub(r"<[^>]+>", "", text).splitlines()

    def test_rows_align_and_fit_a_narrow_phone(self):
        """A wrapped or shifted row is unreadable on a phone, so the longest values must stay short and aligned."""
        text = usage_message.render([
            snapshot("claude", window(604800, 7, 6 * 86400 + 23 * 3600), window(18000, 100, 4 * 3600 + 59 * 60),
                     window(604800, 50, 86400, ["opus_extended"])),
            snapshot("agy", window(18000, 3), window(604800, 0, models=["3p"])),
        ], [("Script", "95/98/19 · 3h29m/5d14h/4d0h")], NOW)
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
        text = "\n".join(self.lines(usage_message.render([
            snapshot("codex"),
            snapshot("claude", window(18000, 40, -1), fresh=False, age=60),
            snapshot("mcode", window(18000, 40), window(604800, 9, unlimited=True), fresh=False, age=7200),
        ], [("<Script>", "")], NOW)))
        self.assertIn(f"Codex\n{usage_message.UNAVAILABLE}", text)
        self.assertIn(f"Claude\n{usage_message.UNAVAILABLE}", text)
        self.assertIn("MiniMax · 2h0m old\n5h     40%", text)
        self.assertIn("∞", text)
        self.assertIn("&lt;Script&gt;", text)

    def test_one_failing_provider_or_script_keeps_the_rest(self):
        """The message collects independent sources, so one crash must not cost the user every limit."""
        layout = Layout({"enabled": ["claude", "codex", "agy"]})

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
            text = "\n".join(self.lines(usage_message.message()))
        self.assertIn("Claude\n5h", text)
        self.assertIn(f"Codex\n{usage_message.UNAVAILABLE}", text)
        self.assertIn("Antigravity Gemini", text)
        self.assertNotIn("MiniMax", text)
        self.assertNotIn("third-party", text)

    def test_script_text_is_shown_literally_unless_it_uses_the_shared_shape(self):
        """A balance or a ratio is not a percentage and must not get a bar."""
        for text in ("73.06", "120/98 · 1h/2h", "5/6", "80 · 1h/2h"):
            self.assertEqual(usage_message._script_rows(text), [text])
        self.assertEqual(len(usage_message._script_rows("80/— · 1h2m/—")), 1)


if __name__ == "__main__":
    unittest.main()
