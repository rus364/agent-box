import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from agent_box import statusline
from agent_box import usage, usage_refresh
from run_suite import isolated_environment


def strip_color(text: str) -> str:
    result: list[str] = []
    index = 0
    while index < len(text):
        if text.startswith("\x1b[", index):
            end = text.find("m", index)
            index = len(text) if end < 0 else end + 1
            continue
        result.append(text[index])
        index += 1
    return "".join(result)


class PromptSegmentTests(unittest.TestCase):
    def setUp(self) -> None:
        self.no_color = mock.patch.dict(os.environ, {"NO_COLOR": "1"}, clear=True)
        self.no_color.start()
        self.addCleanup(self.no_color.stop)

    def test_home_directory_is_shown_as_a_tilde(self):
        with mock.patch.object(statusline, "git_branch", return_value=""):
            self.assertEqual(
                statusline.format_prompt(statusline.HOST_HOME, now="09:41"),
                "➜ [09:41] ~",
            )

    def test_directory_is_the_trailing_component(self):
        with mock.patch.object(statusline, "git_branch", return_value=""):
            self.assertEqual(
                statusline.format_prompt(Path("/srv/work/project"), now="09:41"),
                "➜ [09:41] project",
            )

    def test_virtual_env_is_named_before_the_directory(self):
        with mock.patch.object(statusline, "git_branch", return_value=""):
            self.assertEqual(
                statusline.format_prompt(
                    Path("/srv/work/project"), now="09:41",
                    virtual_env="/srv/work/project/.venv",
                ),
                "➜ [09:41] (.venv) project",
            )

    def test_clean_and_dirty_git_segments(self):
        for dirty, expected in ((False, "git:(main)"), (True, "git:(main) ✗")):
            with self.subTest(dirty=dirty), (
                mock.patch.object(statusline, "git_branch", return_value="main")
            ), mock.patch.object(statusline, "worktree_dirty", return_value=dirty):
                self.assertEqual(
                    statusline.format_prompt(Path("/srv/work/project"), now="09:41"),
                    f"➜ [09:41] project {expected}",
                )

    def test_uncommitted_diff_follows_the_dirty_marker(self):
        with mock.patch.object(statusline, "git_branch", return_value="main"), \
                mock.patch.object(statusline, "worktree_dirty", return_value=True), \
                mock.patch.object(statusline, "worktree_diff", return_value="+42/−7"):
            self.assertEqual(
                statusline.format_prompt(Path("/srv/work/project"), now="09:41"),
                "➜ [09:41] project git:(main) ✗ +42/−7",
            )

    def test_no_git_segment_outside_a_repository(self):
        with mock.patch.object(statusline, "git_branch", return_value=""):
            self.assertNotIn(
                "git:", statusline.format_prompt(Path("/srv/work/project"), now="09:41"))


class GitProbeTests(unittest.TestCase):
    """The real git calls, against a real repository."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.repo = Path(self.tmp.name)
        self.env = {**os.environ, "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_CONFIG_SYSTEM": "/dev/null"}
        subprocess.run(
            ["git", "init", "-q", "-b", "main", str(self.repo)],
            check=True, capture_output=True, env=self.env)

    def test_branch_of_a_fresh_repository(self):
        self.assertEqual(statusline.git_branch(self.repo), "main")
        self.assertFalse(statusline.worktree_dirty(self.repo))

    def test_untracked_file_makes_the_worktree_dirty(self):
        (self.repo / "new.txt").write_text("x")
        self.assertTrue(statusline.worktree_dirty(self.repo))

    def _git(self, *args: str) -> None:
        subprocess.run(
            ["git", "-C", str(self.repo), "-c", "user.name=t", "-c", "user.email=t@t", *args],
            check=True, capture_output=True, env=self.env)

    def test_diff_counts_uncommitted_tracked_lines_against_head(self):
        """The repository's own diff, which a commit clears; untracked files are left to ✗."""
        (self.repo / "a.txt").write_text("one\ntwo\nthree\n")
        self.assertEqual(statusline.worktree_diff(self.repo), "")  # no HEAD yet
        self._git("add", "a.txt")
        self._git("commit", "-q", "-m", "init")
        self.assertEqual(statusline.worktree_diff(self.repo), "")
        (self.repo / "a.txt").write_text("one\nTWO\nthree\nfour\n")
        (self.repo / "untracked.txt").write_text("x\n")
        self.assertEqual(statusline.worktree_diff(self.repo), "+2/−1")
        (self.repo / "a.txt").write_text("one\n")
        self.assertEqual(statusline.worktree_diff(self.repo), "+0/−2")

    def test_changes_without_line_counts_show_no_count(self):
        """A binary or empty change is left to ✗; a "+0/−0" count would read as a defect."""
        (self.repo / "a.bin").write_bytes(b"\x00\x01")
        (self.repo / "empty.txt").write_text("")
        self._git("add", ".")
        self._git("commit", "-q", "-m", "init")
        (self.repo / "a.bin").write_bytes(b"\x00\x02")
        self._git("rm", "-q", "empty.txt")
        self.assertTrue(statusline.worktree_dirty(self.repo))
        self.assertEqual(statusline.worktree_diff(self.repo), "")

    def test_diff_count_does_not_depend_on_the_callers_locale(self):
        """Host sessions keep the caller's locale, and git translates its --shortstat summary."""
        (self.repo / "a.txt").write_text("one\n")
        self._git("add", "a.txt")
        self._git("commit", "-q", "-m", "init")
        (self.repo / "a.txt").write_text("one\ntwo\n")
        with mock.patch.dict(os.environ, {"LANGUAGE": "de", "LC_ALL": "de_DE.UTF-8", "LANG": "de_DE.UTF-8"}):
            if "insertion" in statusline.git_output(self.repo, "diff", "--shortstat", "HEAD"):
                self.skipTest("git has no German translation installed here")
            self.assertEqual(statusline.worktree_diff(self.repo), "+1/−0")

    def test_outside_a_repository_there_is_no_branch(self):
        with tempfile.TemporaryDirectory() as plain:
            self.assertEqual(statusline.git_branch(Path(plain)), "")

    def test_a_git_failure_is_never_fatal(self):
        with mock.patch.object(
            statusline.subprocess, "run", side_effect=OSError("no git")
        ):
            self.assertEqual(statusline.git_output(self.repo, "status"), "")
            self.assertEqual(statusline.git_branch(self.repo), "")
            self.assertEqual(statusline.worktree_diff(self.repo), "")

    def test_a_slow_repository_loses_its_segment_instead_of_stalling(self):
        with mock.patch.object(
            statusline.subprocess, "run",
            side_effect=subprocess.TimeoutExpired("git", statusline.GIT_TIMEOUT),
        ):
            self.assertEqual(statusline.git_branch(self.repo), "")

    def test_git_probes_share_one_prompt_budget(self):
        """Several slow reads must leave room for quota caches and CLI startup."""
        elapsed = 0.0

        def git(argv, *, timeout, **options):
            nonlocal elapsed
            elapsed += min(0.6, timeout)
            if timeout < 0.6:
                raise subprocess.TimeoutExpired(argv, timeout)
            output = "true" if "--is-inside-work-tree" in argv else "main"
            return subprocess.CompletedProcess(argv, 0, stdout=output)

        with (mock.patch.object(statusline.time, "monotonic", side_effect=lambda: elapsed),
              mock.patch.object(statusline.subprocess, "run", side_effect=git) as run):
            line = statusline.format_prompt(self.repo, now="09:41")

        self.assertIn("git:", line)
        self.assertNotIn(statusline.DIRTY_MARKER, line)
        self.assertEqual(run.call_count, 3)
        self.assertEqual(elapsed, statusline.GIT_BUDGET)


class StatuslineCliTests(unittest.TestCase):
    def test_statusline_returns_prompt_and_context_when_git_stalls(self):
        """Native callbacks have five seconds even when Git cannot discover the worktree."""
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            git = root / "bin/git"
            git.parent.mkdir()
            git.write_text("#!/bin/sh\nprintf '%s\\n' \"$*\" > git.args\nexec sleep 7\n")
            git.chmod(0o700)
            env = {**isolated_environment(root), "NO_COLOR": "1"}
            payload = {
                "workspace": {"current_dir": str(root / "payload-project")},
                "context_window": {"used_percentage": 31, "total_input_tokens": 62_385,
                                   "context_window_size": 200_000},
            }
            result = subprocess.run(
                [sys.executable, "-B", "-m", "agent_box", "statusline"], cwd=root, env=env,
                input=json.dumps(payload), capture_output=True, text=True, timeout=5, check=True,
            )
            self.assertEqual(result.stderr, "")
            self.assertRegex(result.stdout, r"^➜ \[\d{2}:\d{2}\] payload-project │ ctx 31% · 62k/200k\n$")
            probes = (root / "git.args").read_text().split()
            self.assertIn("--is-inside-work-tree", probes)
            self.assertNotIn("--show-toplevel", probes)


class PayloadTests(unittest.TestCase):
    def test_workspace_directory_wins_over_cwd(self):
        self.assertEqual(
            statusline.payload_cwd({"workspace": {"current_dir": "/a"}, "cwd": "/b"}),
            Path("/a"),
        )

    def test_cwd_is_the_fallback_claude_code_sometimes_sends(self):
        self.assertEqual(statusline.payload_cwd({"cwd": "/b"}), Path("/b"))

    def test_an_empty_payload_still_resolves_a_directory(self):
        self.assertEqual(statusline.payload_cwd({}), Path.cwd())


class RenderTests(unittest.TestCase):
    def setUp(self):
        from agent_box.usage_config import Layout
        self.layout = Layout({"enabled": ["claude", "codex"]})
        patcher = mock.patch.object(usage, "configured_usage_layout", return_value=self.layout)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.start_refresh = self.enterContext(mock.patch.object(usage_refresh, "start"))

    PAYLOAD = json.dumps({
        "workspace": {"current_dir": "/srv/work/project"},
        "context_window": {
            "total_input_tokens": 62_385, "context_window_size": 200_000,
            "used_percentage": 31,
        },
        # 2100-01-01 00:00 UTC: always in the future, rendered in UTC.
        "prompt_cache": {"caching_observed": True, "warm": True, "expires_at": 4_102_444_800},
        "cost": {"total_lines_added": 156, "total_lines_removed": 23},
    })
    CONTEXT = "ctx 31% · 62k/200k · cache →00:00 · +156/−23"

    def _render(self, payload: str, env: dict[str, str], custom: str = "") -> str:
        self.layout.commands = ({"command:balance": {"name": "Balance", "command": "echo fixture", "enabled": True}}
                                if custom else {})
        with (
            mock.patch.dict(os.environ, env, clear=True),
            mock.patch.object(usage.time, "localtime", time.gmtime),
            mock.patch.object(statusline, "git_branch", return_value="main"),
            mock.patch.object(statusline, "worktree_dirty", return_value=True),
            mock.patch.object(statusline, "worktree_diff", return_value="+42/−7"),
            mock.patch.object(usage, "_statusline_snapshot", side_effect={"claude": "88/59 · 2h29m/4d15h",
                                                                          "codex": "91/17 · 2h11m/4d9h"}.__getitem__),
            mock.patch.object(usage, "format_snapshot", side_effect=lambda snapshot: snapshot),
            mock.patch.object(usage, "_cached_command_usage", return_value=(custom, {})),
        ):
            return statusline.render(payload, now="09:41")

    def test_configured_command_segment_ends_the_line(self):
        self.assertEqual(
            self._render(self.PAYLOAD, {"NO_COLOR": "1"}, custom="$4.20"),
            f"➜ [09:41] project git:(main) ✗ +42/−7 │ {self.CONTEXT}"
            " │ 88/59 · 2h29m/4d15h │ 91/17 · 2h11m/4d9h │ Balance $4.20",
        )

    def test_complete_line(self):
        self.assertEqual(
            self._render(self.PAYLOAD, {"NO_COLOR": "1"}),
            f"➜ [09:41] project git:(main) ✗ +42/−7 │ {self.CONTEXT}"
            " │ 88/59 · 2h29m/4d15h │ 91/17 · 2h11m/4d9h",
        )

    def test_render_disables_credential_refresh(self):
        """Repeated status-line callbacks must not rotate account tokens."""
        self.layout.builtins.append("agy")
        def cached(provider, **options):
            result = {"windows": []}
            if provider != "agy":
                result["refresh_cache"] = f"/fixture/{provider}/usage.json"
            return result

        with (mock.patch.dict(os.environ, {}, clear=True),
              mock.patch.object(usage, "usage_snapshot", side_effect=cached) as snapshot):
            self._render_without_usage_stubs()
        self.assertEqual(snapshot.call_args_list, [
            mock.call(provider, allow_refresh=False, _cache_only=True)
            for provider in ("claude", "codex", "agy")
        ])
        self.assertEqual([call.args[0] for call in self.start_refresh.call_args_list], ["claude", "codex"])

    def _render_without_usage_stubs(self):
        with mock.patch.object(statusline, "git_branch", return_value="main"), \
                mock.patch.object(statusline, "worktree_dirty", return_value=False):
            return statusline.render(self.PAYLOAD, now="09:41")

    def test_colored_line_carries_the_same_text(self):
        colored = self._render(self.PAYLOAD, {})
        self.assertIn("\x1b[", colored)
        self.assertEqual(strip_color(colored), self._render(self.PAYLOAD, {"NO_COLOR": "1"}))

    def test_console_and_status_line_share_distinct_colors_for_all_usage_blocks(self):
        """Both renderers use the same colors and NO_COLOR preserves the quota values."""
        self.layout.builtins = ["claude", "codex", "mcode", "agy", "agy-third-party"]
        quotas = {"claude": "Claude quota", "codex": "Codex quota", "mcode": "MiniMax quota"}
        self.layout.commands = {"command:balance": {"name": "Balance", "command": "echo fixture", "enabled": True}}
        with (
              mock.patch.object(usage, "claude_usage", return_value="Claude quota"),
              mock.patch.object(usage, "codex_usage", return_value="Codex quota"),
              mock.patch.object(usage, "mcode_usage", return_value="MiniMax quota"),
              mock.patch.object(usage, "usage_snapshot", return_value={"windows": []}),
              mock.patch.object(usage, "_statusline_snapshot", side_effect=lambda provider:
                                {"windows": []} if provider == "agy" else {"fixture": quotas[provider]}),
              mock.patch.object(usage, "format_snapshot", side_effect=lambda snapshot: snapshot["fixture"]),
              mock.patch.object(usage, "_command_usage", return_value=("custom balance", False)),
              mock.patch.object(usage, "_cached_command_usage", return_value=("custom balance", {})),
              mock.patch.dict(os.environ, {}, clear=True)):
            console = usage.join_segments(*usage.usage_segments())
            line = self._render_without_usage_stubs()
            self.assertTrue(line.endswith(console))
            third_party = usage.usage_display.ansi_color(usage.usage_display.AGY_THIRD_PARTY)
            colors = (*usage.PROVIDER_COLORS.values(), usage.CUSTOM_COLOR, third_party, usage.CONTEXT_COLOR)
            self.assertEqual(len(set(colors)), 7)
            for color in colors:
                self.assertIn(f"\x1b[{color}m", line)
            with mock.patch.dict(os.environ, {"NO_COLOR": "1"}):
                plain = self._render_without_usage_stubs()
            expected = strip_color(line).replace(
                f"{usage.PLACEHOLDER_USAGE} │ {usage.PLACEHOLDER_USAGE}",
                f"Gemini {usage.PLACEHOLDER_USAGE} │ Third-party {usage.PLACEHOLDER_USAGE}")
            self.assertEqual(plain, expected.replace("custom balance", "Balance custom balance"))

    def test_color_never_clears_the_dim_claude_code_applies(self):
        self.assertNotIn("\x1b[0m", self._render(self.PAYLOAD, {}))

    def test_context_segment_is_absent_before_the_first_assistant_message(self):
        line = self._render(json.dumps(
            {"workspace": {"current_dir": "/srv/work/project"}}), {"NO_COLOR": "1"})
        self.assertNotIn("ctx", line)
        self.assertIn("88/59", line)

    def test_unusable_usage_degrades_to_placeholders(self):
        with (
            mock.patch.dict(os.environ, {"NO_COLOR": "1"}, clear=True),
            mock.patch.object(usage.time, "localtime", time.gmtime),
            mock.patch.object(statusline, "git_branch", return_value=""),
            mock.patch.object(usage, "_statusline_snapshot", side_effect=OSError("cache unavailable")),
        ):
            line = statusline.render(self.PAYLOAD, now="09:41")
        self.assertEqual(
            line,
            f"➜ [09:41] project │ {self.CONTEXT}"
            f" │ {usage.PLACEHOLDER_USAGE} │ {usage.PLACEHOLDER_USAGE}",
        )

    def test_session_rate_limits_are_preferred_over_the_cached_usage(self):
        """Native quota belongs to the current session and is published with its observation time."""
        now = 1_800_000_000
        payload = json.dumps({
            "workspace": {"current_dir": "/srv/work/project"},
            "rate_limits": {
                "five_hour": {"used_percentage": 12, "resets_at": now + 3600},
                "seven_day": {"used_percentage": 34, "resets_at": now + 86_400},
            },
        })
        with (
            mock.patch.dict(os.environ, {"NO_COLOR": "1"}, clear=True),
            mock.patch.object(statusline, "git_branch", return_value=""),
            mock.patch.object(usage.time, "time", return_value=now),
            mock.patch.object(usage, "_read_usage_cache", return_value=({}, 0)),
            mock.patch.object(usage, "_statusline_snapshot", return_value={"windows": []}) as cached,
        ):
            line = statusline.render(payload, now="09:41")
        self.assertIn("88/66 · ", line)
        cached.assert_called_once_with("codex")
        self.start_refresh.assert_called_once_with(
            "claude-payload", usage.CLAUDE_USAGE_CACHE,
            payload={"data": {"rate_limits": json.loads(payload)["rate_limits"]}, "observed_at": now},
        )

    def test_unusable_claude_payload_falls_back_to_passive_quota(self):
        """Empty or unusable native limits must leave a warm observation visible and a cold refresh eligible."""
        self.layout.builtins = ["claude"]
        now = 1_800_000_000
        active = {"used_percentage": 25, "resets_at": now + 3600}
        payloads = {
            "absent": {},
            "empty": {"rate_limits": {}},
            "invalid": {"rate_limits": {"five_hour": {**active, "used_percentage": "unknown"}}},
            "expired": {"rate_limits": {"five_hour": {**active, "resets_at": now}}},
        }
        warm = {"rate_limits": {"five_hour": active}}
        for case, payload in payloads.items():
            for cache, expected in ((warm, "75/— · 1h0m/—"), ({}, usage.PLACEHOLDER_USAGE)):
                self.start_refresh.reset_mock()
                with (
                    self.subTest(case=case, warm=bool(cache)),
                    mock.patch.dict(os.environ, {"NO_COLOR": "1"}, clear=True),
                    mock.patch.object(statusline, "git_branch", return_value=""),
                    mock.patch.object(usage.time, "time", return_value=now),
                    mock.patch.object(usage, "_read_usage_cache", return_value=(cache, now)),
                    mock.patch.object(usage, "http_json") as http,
                ):
                    line = statusline.render(json.dumps(payload), now="09:41")
                    self.assertTrue(line.endswith(f" │ {expected}"), line)
                    http.assert_not_called()
                    if cache:
                        self.start_refresh.assert_not_called()
                    else:
                        self.start_refresh.assert_called_once_with(
                            "claude", usage.CLAUDE_USAGE_CACHE.absolute(), environment=None,
                        )

    def test_model_only_claude_payload_is_published_and_uses_passive_quota(self):
        """Cache native model limits for JSON consumers and keep the redraw's general quota fallback."""
        self.layout.builtins = ["claude"]
        now = 1_800_000_000
        active = {"used_percentage": 25, "resets_at": now + 3600}
        native = {"rate_limits": {"seven_day_sonnet": active}}
        warm = {"rate_limits": {"five_hour": active}}
        publication = mock.call(
            "claude-payload", usage.CLAUDE_USAGE_CACHE,
            payload={"data": native, "observed_at": now},
        )
        refresh = mock.call("claude", usage.CLAUDE_USAGE_CACHE.absolute(), environment=None)
        for cache, expected, calls in (
            (warm, "75/— · 1h0m/—", [publication]),
            ({}, usage.PLACEHOLDER_USAGE, [publication, refresh]),
        ):
            self.start_refresh.reset_mock()
            with (
                self.subTest(warm=bool(cache)),
                mock.patch.dict(os.environ, {"NO_COLOR": "1"}, clear=True),
                mock.patch.object(statusline, "git_branch", return_value=""),
                mock.patch.object(usage.time, "time", return_value=now),
                mock.patch.object(usage, "_read_usage_cache", return_value=(cache, now)),
                mock.patch.object(usage, "http_json") as http,
            ):
                line = statusline.render(json.dumps(native), now="09:41")
                self.assertTrue(line.endswith(f" │ {expected}"), line)
                self.assertEqual(self.start_refresh.call_args_list, calls)
                http.assert_not_called()

    def test_partial_claude_payload_leaves_a_placeholder_without_http_refresh(self):
        """Missing native windows stay empty even when a cached sibling is fresh."""
        self.layout.builtins = ["claude"]
        now = 1_800_000_000
        short = {"used_percentage": 25, "resets_at": now + 3600}
        weekly = {"used_percentage": 40, "resets_at": now + 172800}
        cached = {"rate_limits": {"five_hour": short, "seven_day": weekly}}
        for active, value, missing, expected in (
            ("five_hour", short, "seven_day", "75/— · 1h0m/—"),
            ("seven_day", weekly, "five_hour", "—/60 · —/2d0h"),
        ):
            native = {"rate_limits": {active: value}}
            for case, gap in (
                ("omitted", {}),
                ("invalid", {missing: {**value, "used_percentage": "unknown"}}),
                ("expired", {missing: {**value, "resets_at": now}}),
            ):
                payload = json.dumps({"rate_limits": {**native["rate_limits"], **gap}})
                self.start_refresh.reset_mock()
                with (
                    self.subTest(missing=missing, case=case),
                    mock.patch.dict(os.environ, {"NO_COLOR": "1"}, clear=True),
                    mock.patch.object(statusline, "git_branch", return_value=""),
                    mock.patch.object(usage.time, "time", return_value=now),
                    mock.patch.object(usage, "_read_usage_cache", return_value=(cached, now - 1)),
                    mock.patch.object(usage, "_statusline_snapshot") as fallback,
                ):
                    line = statusline.render(payload, now="09:41")
                    self.assertTrue(line.endswith(f" │ {expected}"), line)
                    fallback.assert_not_called()
                    self.start_refresh.assert_called_once_with(
                        "claude-payload", usage.CLAUDE_USAGE_CACHE,
                        payload={"data": native, "observed_at": now},
                    )

    def test_identical_claude_payload_renews_at_the_publication_age(self):
        """Native publication honors a short cache lifetime and caps renewal at 30 seconds."""
        now = 1_800_000_000
        native = {"rate_limits": {"five_hour": {"used_percentage": 25, "resets_at": now + 3600}}}
        for ttl, age in (("20", 20), ("60", 30), ("invalid", 30)):
            self.start_refresh.reset_mock()
            with (
                self.subTest(ttl=ttl),
                mock.patch.dict(os.environ, {"CLAUDE_USAGE_CACHE_TTL": ttl}, clear=True),
                mock.patch.object(usage.time, "time", return_value=now),
                mock.patch.object(usage, "_read_usage_cache", return_value=(native, now - age + 1)) as read,
            ):
                usage.claude_usage_from_payload(native)
                self.start_refresh.assert_not_called()
                read.return_value = (native, now - age)
                usage.claude_usage_from_payload(native)
                self.start_refresh.assert_called_once_with(
                    "claude-payload", usage.CLAUDE_USAGE_CACHE,
                    payload={"data": native, "observed_at": now},
                )

    def test_unparseable_payload_still_renders_a_line(self):
        with (
            mock.patch.dict(os.environ, {"NO_COLOR": "1"}, clear=True),
            mock.patch.object(statusline, "git_branch", return_value=""),
            mock.patch.object(usage, "_statusline_snapshot", side_effect=["a", "b"]),
            mock.patch.object(usage, "format_snapshot", side_effect=lambda snapshot: snapshot),
        ):
            self.assertIn(" │ a │ b", statusline.render("not json", now="09:41"))


if __name__ == "__main__":
    unittest.main()
