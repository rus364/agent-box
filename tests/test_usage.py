import os
import unittest
from unittest import mock

from agent_box import usage, usage_process
from agent_box.errors import AgentBoxError


class UsageFormattingTests(unittest.TestCase):
    def test_builtin_http_quota_uses_resolved_transport_only_on_live_reads(self):
        """All HTTP quota clients preserve account settings and leave cached reads in process."""
        import json
        import subprocess
        import tempfile
        import time
        from pathlib import Path
        from agent_box import mcode_account, runtime
        from agent_box.config import AgentProxyConfig, Config
        from agent_box.external_launch import BASELINE_ENV

        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        codex_auth, claude_auth = root / "codex.json", root / "claude.json"
        codex_auth.write_text('{"tokens":{"access_token":"codex-fixture"}}')
        claude_auth.write_text('{"claudeAiOauth":{"accessToken":"claude-fixture","expiresAt":1}}')
        config = Config()
        config.box.env.set = {"SSL_CERT_FILE": "trust/saved.pem", "https_proxy": "http://env.example",
                              "CODEX_USAGE_URL": "https://wrong.example", "FIXTURE_SECRET": "unrelated"}
        config.agents.proxy = AgentProxyConfig(True, "http://agent.example:3128", no_proxy="local.test")
        baseline = root / "baseline.json"
        baseline.write_text(json.dumps({"CODEX_USAGE_URL": "https://builtin.example/usage"}))
        now = time.time()
        responses = {
            "codex": ("https://builtin.example/usage", {"rate_limit": {"primary_window": {
                "used_percent": 50, "limit_window_seconds": 18000, "reset_at": now + 600}}}),
            "claude": ("https://api.anthropic.com/api/oauth/usage",
                       {"five_hour": {"utilization": 50, "resets_at": now + 600}}),
            "mcode": ("https://platform.minimax.io/v1/api/openplatform/coding_plan/remains?business=Agent&device_platform=mcode",
                      {"model_remains": [{"current_interval_total_count": 20, "current_interval_usage_count": 10,
                                          "end_time": (now + 600) * 1000}]}),
        }

        def child(command, *, env, input, **kwargs):
            self.assertNotIn(BASELINE_ENV, env)
            self.assertNotIn("https://wrong.example", command)
            with mock.patch.dict(os.environ, env, clear=True):
                result = usage.usage_snapshot(**json.loads(input))
            return subprocess.CompletedProcess(command, 0, json.dumps(result), "")

        for provider, (url, data) in responses.items():
            def fetch(endpoint, *, headers, **kwargs):
                self.assertEqual(endpoint, url)
                self.assertEqual(headers["Authorization"], f"Bearer {provider}-fixture")
                self.assertEqual(os.environ["https_proxy"], "http://agent.example:3128")
                self.assertEqual(os.environ["no_proxy"], "local.test")
                self.assertEqual(os.environ["SSL_CERT_FILE"], str(Path.cwd() / "trust/prefix.pem"))
                self.assertNotIn("FIXTURE_SECRET", os.environ)
                return data

            env = {"CODEX_AUTH_PATH": str(codex_auth), "CLAUDE_CREDENTIALS_PATH": str(claude_auth),
                   "AGENT_BOX_ENV_SSL_CERT_FILE": "trust/prefix.pem"}
            if provider == "codex":
                env.update({BASELINE_ENV: str(baseline), "CODEX_USAGE_URL": "https://named.example/usage"})
            with (self.subTest(provider=provider), mock.patch.dict(os.environ, env, clear=True),
                  mock.patch.object(usage, "XDG_CACHE_HOME", root / "cache"),
                  mock.patch.object(usage, "CLAUDE_USAGE_CACHE", root / "claude-cache.json"),
                  mock.patch.object(runtime, "runtime_config_base", return_value=config),
                  mock.patch.object(mcode_account, "configured_environment", return_value={}),
                  mock.patch.object(mcode_account, "profile_directory", return_value=root),
                  mock.patch.object(mcode_account, "login", return_value=mcode_account.Login(
                      "fixture-account", "en", "mcode-fixture")),
                  mock.patch.object(usage_process, "run", side_effect=child) as run,
                  mock.patch.object(usage, "http_json", side_effect=fetch) as request):
                snapshot = usage.usage_snapshot(provider, no_cache=True, allow_refresh=False)
                self.assertEqual(snapshot["source"], "live", snapshot)
                self.assertEqual(run.call_count, 2 if provider == "codex" else 1)
                self.assertTrue(json.loads(run.call_args.kwargs["input"])["_transport_ready"])
                request.assert_called_once()
                if provider != "codex":
                    self.assertEqual(usage.usage_snapshot(provider, allow_refresh=False)["source"], "cache")
                    self.assertEqual(run.call_count, 1)
                self.assertEqual(dict(os.environ), env)

    def test_plain_provider_failure_reports_the_reason_beside_cached_quota(self):
        """An explicit read must explain a failed refresh without losing usable stdout or failing the command."""
        import contextlib
        import io
        from agent_box import cli

        now = 1_800_000_000
        window = {"seconds": 18000, "remaining": 75, "reset_at": now + 600, "models": []}
        for provider in usage.PROVIDERS:
            error = f"{provider}: quota request failed"
            snapshot = {"provider": provider, "fresh": False, "source": "cache", "observed_at": now - 600,
                        "windows": [window], "error": error}
            with (self.subTest(provider=provider), mock.patch.object(usage.time, "time", return_value=now),
                  mock.patch.object(usage, "usage_snapshot", return_value=snapshot),
                  contextlib.redirect_stdout(io.StringIO()) as out, contextlib.redirect_stderr(io.StringIO()) as err):
                cli.usage_command([provider])
                label = "Gemini " if provider == "agy" else ""
                self.assertEqual(out.getvalue(), f"{label}~75/— · 10m/—\n")
                self.assertEqual(err.getvalue(), f"{error}\n")

    def test_invalid_cached_window_cannot_block_a_forced_live_lookup(self):
        """Even syntactically valid JSON can exceed the range used for quota arithmetic."""
        import contextlib
        import io
        import json
        import tempfile
        from pathlib import Path
        from agent_box import cli
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        cache = root / "codex/usage.json"
        cache.parent.mkdir()
        auth = root / "auth.json"
        auth.write_text(json.dumps({"tokens": {"access_token": "test"}}))
        huge = 10 ** 500
        good = {"used_percent": 25, "limit_window_seconds": 18000, "reset_after_seconds": 90}
        for name in good.keys() | {"reset_at"}:
            bad = {**good, name: huge}
            cache.write_text(json.dumps({"rate_limit": {"primary_window": bad}}))
            data = {"rate_limit": {"primary_window": bad, "secondary_window": good}}
            with (self.subTest(name=name), mock.patch.object(usage, "XDG_CACHE_HOME", root),
                  mock.patch.dict(os.environ, {"CODEX_AUTH_PATH": str(auth)}),
                  mock.patch.object(usage, "http_json", return_value=data),
                  contextlib.redirect_stdout(io.StringIO()) as output):
                cli.usage_command(["codex", "--json", "--no-cache"])
                result = json.loads(output.getvalue())
                self.assertEqual(result["source"], "live")
                self.assertEqual([w["remaining"] for w in result["windows"]], [75])
        data = {"five_hour": {"utilization": 5, "resets_at": huge}}
        self.assertEqual(usage.usage_windows("claude", data, 0), [])

    def test_structured_usage_preserves_model_limits(self):
        result = usage.usage_windows("claude", {
            "seven_day": {"utilization": 40, "resets_at": 2000},
            "seven_day_sonnet": {"utilization": 90, "resets_at": 3000},
        }, observed_at=1000)
        self.assertEqual(result[1]["models"], ["sonnet"])
        self.assertEqual(result[1]["remaining"], 10)

    def test_no_cache_failure_never_reports_cached_data_as_fresh(self):
        import json
        import tempfile
        from pathlib import Path
        with tempfile.TemporaryDirectory() as tmp:
            cache = Path(tmp) / "cache"
            cache.mkdir()
            auth = Path(tmp) / "auth.json"
            auth.write_text(json.dumps({"tokens": {"access_token": "secret"}}))
            (cache / "codex").mkdir()
            (cache / "codex/usage.json").write_text(json.dumps({"rate_limit": {
                "primary_window": {"used_percent": 100, "limit_window_seconds": 18000,
                                   "reset_at": 2000000000}}}))
            with mock.patch.object(usage, "XDG_CACHE_HOME", cache), \
                 mock.patch.dict(os.environ, {"CODEX_AUTH_PATH": str(auth)}), \
                 mock.patch.object(usage, "http_json", side_effect=OSError("offline")):
                result = usage.usage_snapshot("codex", no_cache=True)
            self.assertFalse(result["fresh"])
            self.assertIn("error", result)
            self.assertEqual(result["windows"][0]["remaining"], 0)

    def test_relative_codex_reset_is_measured_from_the_cached_observation(self):
        """Recomputing the reset from each read could keep a spent window fresh indefinitely."""
        import json
        import tempfile
        from pathlib import Path
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cache = root / "codex/usage.json"
            cache.parent.mkdir()
            data = {"rate_limit": {"primary_window": {"used_percent": 100, "limit_window_seconds": 18000,
                                                       "reset_after_seconds": 5}}}
            cache.write_text(json.dumps(data))
            auth = root / "auth.json"
            auth.write_text(json.dumps({"tokens": {"access_token": "test"}}))
            with (mock.patch.object(usage, "XDG_CACHE_HOME", root),
                  mock.patch.dict(os.environ, {"CODEX_AUTH_PATH": str(auth), "CODEX_USAGE_CACHE_TTL": "60"}),
                  mock.patch.object(usage.time, "time", return_value=cache.stat().st_mtime + 5),
                  mock.patch.object(usage, "http_json", return_value=data)):
                self.assertEqual(usage.usage_snapshot("codex")["source"], "live")

    def test_cache_only_keeps_current_claude_and_codex_windows_during_refreshes(self):
        """A dash for a limit observed minutes ago tells less than the limit, but its age must show."""
        now = 1_800_000_000
        claude = {"five_hour": {"utilization": 25, "resets_at": now + 3600},
                  "seven_day": {"utilization": 40, "resets_at": now}}
        codex = {"rate_limit": {
            "primary_window": {"used_percent": 25, "limit_window_seconds": 18000, "reset_at": now},
            "secondary_window": {"used_percent": 40, "limit_window_seconds": 604800, "reset_at": now + 172800},
        }}
        for provider, data, expected in (("claude", claude, "75/— · 1h0m/—"),
                                         ("codex", codex, "—/60 · —/2d0h")):
            with (
                self.subTest(provider=provider),
                mock.patch.dict(os.environ, {}, clear=True),
                mock.patch.object(usage.time, "time", return_value=now),
                mock.patch.object(usage, "_read_usage_cache", return_value=(data, now - 59)) as read,
                mock.patch.object(usage, "http_json") as http,
            ):
                partial = usage.usage_snapshot(provider, _cache_only=True)
                self.assertFalse(partial.get("fresh", False))
                self.assertEqual(len(partial["windows"]), 1)
                self.assertEqual(usage.format_snapshot(partial), expected)

                self.assertTrue(partial["refresh_cache"])
                for age, text in ((60, expected), (599, expected), (600, f"~{expected}"),
                                  (2 * 86400, f"~{expected}")):
                    with self.subTest(age=age):
                        read.return_value = (data, now - age)
                        old = usage.usage_snapshot(provider, _cache_only=True)
                        self.assertEqual(usage.format_snapshot(old), text)
                        self.assertFalse(old.get("fresh", False))
                        self.assertEqual(old["refresh_cache"], partial["refresh_cache"])
                http.assert_not_called()

    def test_compact_time(self):
        self.assertEqual(usage.compact_time(3660), "1h1m")
        self.assertEqual(usage.compact_time(176400), "2d1h")
        self.assertEqual(usage.compact_time(59), "0m")

    def test_codex_usage_windows(self):
        data = {"rate_limit": {
            "primary_window": {"used_percent": 25, "limit_window_seconds": 18000, "reset_after_seconds": 3660},
            "secondary_window": {"used_percent": 40, "limit_window_seconds": 604800, "reset_after_seconds": 176400},
        }}
        self.assertEqual(usage.format_codex_usage(data), "75/60 · 1h1m/2d1h")

    def test_codex_usage_missing_windows_raises(self):
        with self.assertRaises(AgentBoxError):
            usage.format_codex_usage({"rate_limit": {}})

    def test_claude_usage_windows(self):
        now = 1_800_000_000
        data = {"rate_limits": {
            "five_hour": {"used_percentage": 25, "resets_at": now + 3660},
            "seven_day": {"used_percentage": 40, "resets_at": now + 176400},
        }}
        self.assertEqual(usage.format_claude_usage(data, now), "75/60 · 1h1m/2d1h")

    def test_claude_usage_normalizes_legacy_shape(self):
        now = 1_800_000_000
        data = {"five_hour": {"utilization": 10, "resets_at": now + 60}, "seven_day": None}
        normalized = usage.normalize_claude_usage(data)
        self.assertIn("five_hour", normalized["rate_limits"])

    def test_claude_usage_expired_window_shows_placeholder(self):
        now = 1_800_000_000
        data = {"rate_limits": {"five_hour": {"used_percentage": 10, "resets_at": now - 5}, "seven_day": None}}
        self.assertEqual(usage.format_claude_usage(data, now), "—/— · —/—")

    def test_compact_tokens(self):
        self.assertEqual(usage.compact_tokens(842), "842")
        self.assertEqual(usage.compact_tokens(62_385), "62k")
        self.assertEqual(usage.compact_tokens(200_000), "200k")
        self.assertEqual(usage.compact_tokens(1_000_000), "1.0M")

    CONTEXT_PAYLOAD = {"context_window": {
        "total_input_tokens": 62_385, "context_window_size": 200_000,
        "used_percentage": 31, "remaining_percentage": 69,
    }}

    def test_context_window_segment_is_plain(self):
        # Colour is the caller's decision: only the combined line has segments
        # to tell apart, so the formatter never applies it.
        with mock.patch.dict(os.environ, {}, clear=True):
            self.assertEqual(
                usage.format_context_window(self.CONTEXT_PAYLOAD), "ctx 31% · 62k/200k")

    def test_color_ends_without_clearing_the_dim_status_line(self):
        # Bold and foreground are turned off individually. A full reset would
        # also drop the dim attribute Claude Code wraps the status line in,
        # brightening everything printed after this segment.
        with mock.patch.dict(os.environ, {}, clear=True):
            colored = usage.colorize("x", usage.CLAUDE_COLOR)
        self.assertEqual(colored, f"\x1b[{usage.CLAUDE_COLOR}mx{usage.COLOR_OFF}")
        self.assertNotIn("\x1b[0m", colored)
        self.assertEqual(usage.COLOR_OFF, "\x1b[22;39m")

    def test_no_color_env_disables_color_everywhere(self):
        with mock.patch.dict(os.environ, {"NO_COLOR": "1"}):
            self.assertEqual(usage.colorize("Codex 1/2", usage.CODEX_COLOR), "Codex 1/2")

    def test_context_window_absent_before_the_first_assistant_message(self):
        for payload in (
            {},
            {"context_window": None},
            {"context_window": {"context_window_size": 200_000, "used_percentage": None}},
            {"context_window": {"used_percentage": 0, "context_window_size": 0}},
            # Infinity parses from JSON but would raise in compact_tokens.
            {"context_window": {
                "used_percentage": 5, "context_window_size": float("inf"),
                "total_input_tokens": 1}},
        ):
            with self.subTest(payload=payload):
                self.assertEqual(usage.format_context_window(payload), "")

    #: 2025-02-01 17:00:00 UTC; tests render it in UTC.
    EXPIRES_AT = 1_738_429_200

    def _cache(self, **cache) -> str:
        with mock.patch.object(usage.time, "localtime", usage.time.gmtime):
            return usage.format_context_window(
                {"prompt_cache": {"caching_observed": True, **cache}},
                now=self.EXPIRES_AT - 600)

    def test_warm_cache_shows_the_clock_time_it_goes_cold(self):
        # A countdown would freeze while the session idles, because Claude
        # Code redraws only on session events; a clock time stays true.
        self.assertEqual(self._cache(warm=True, expires_at=self.EXPIRES_AT), "cache →17:00")

    def test_cold_cache_names_the_tokens_the_next_request_recaches(self):
        self.assertEqual(
            self._cache(warm=False, expires_at=None, recache_tokens_if_cold=45_000),
            "cache cold · 45k")
        self.assertEqual(self._cache(warm=False, recache_tokens_if_cold=None), "cache cold")
        # An unusable token count drops only the suffix, never the whole line.
        self.assertEqual(
            self._cache(warm=False, recache_tokens_if_cold=float("inf")), "cache cold")

    def test_a_stale_warm_payload_past_its_expiry_is_cold(self):
        self.assertEqual(
            self._cache(warm=True, expires_at=self.EXPIRES_AT - 601), "cache cold")

    def test_cache_part_absent_without_observed_caching_or_usable_fields(self):
        for cache in (
            {"caching_observed": False},
            {"warm": True},
            {"warm": "yes", "expires_at": self.EXPIRES_AT},
            # Beyond the platform's localtime range: must not abort the line.
            {"warm": True, "expires_at": float("inf")},
        ):
            with self.subTest(cache=cache):
                self.assertEqual(self._cache(**cache), "")
        self.assertEqual(usage.format_context_window({"prompt_cache": None}), "")

    def test_session_line_counts_come_from_the_payload_cost(self):
        self.assertEqual(
            usage.format_context_window(
                {"cost": {"total_lines_added": 156, "total_lines_removed": 23}}),
            "+156/−23")
        for cost in ({"total_lines_added": 0, "total_lines_removed": 0}, {}, None):
            with self.subTest(cost=cost):
                self.assertEqual(usage.format_context_window({"cost": cost}), "")

    def test_one_unusable_part_does_not_hide_the_others(self):
        payload = {
            **self.CONTEXT_PAYLOAD,
            "prompt_cache": {"caching_observed": True, "warm": True},
            "cost": {"total_lines_added": 5, "total_lines_removed": 2},
        }
        self.assertEqual(usage.format_context_window(payload), "ctx 31% · 62k/200k · +5/−2")

    def test_join_segments_drops_empty_ones(self):
        self.assertEqual(usage.join_segments("", "Claude a", "Codex b"), "Claude a │ Codex b")
        self.assertEqual(usage.join_segments("ctx 3%", "Claude a"), "ctx 3% │ Claude a")

    def test_parse_epoch_handles_z_suffix(self):
        self.assertIsNotNone(usage.parse_epoch("2024-01-01T00:00:00Z"))
        self.assertIsNone(usage.parse_epoch("not-a-date"))


class MiniMaxLoginTests(unittest.TestCase):
    def test_billing_and_login_share_one_retry_budget_and_redraws_never_wait(self):
        """A replacement billing file can select an API key between login attempts."""
        from pathlib import Path
        from agent_box import mcode_account, runtime
        from agent_box.config import Config
        from agent_box.errors import SharedFileConflict

        for cache_only in (False, True):
            reads = [SharedFileConflict("billing changed"), (None, None), (b"new source", None)]
            with (self.subTest(cache_only=cache_only), mock.patch("time.sleep") as pause,
                  mock.patch.object(runtime, "runtime_config_base", return_value=Config()),
                  mock.patch.object(mcode_account, "configured_environment", return_value={}),
                  mock.patch.object(mcode_account, "profile_directory", return_value=Path("/nonexistent")),
                  mock.patch.object(mcode_account, "read_shared_file", side_effect=reads),
                  mock.patch.object(mcode_account, "billing_key", side_effect=[None, "api-key"]),
                  mock.patch.object(mcode_account, "login", side_effect=SharedFileConflict("refreshing")) as login):
                snapshot = usage.usage_snapshot("mcode", _cache_only=cache_only)
            self.assertIn("billing changed" if cache_only else "API-key billing", snapshot["error"])
            self.assertEqual(pause.call_count, 0 if cache_only else 2)
            self.assertEqual(login.call_count, 0 if cache_only else 1)

    def test_a_renewal_in_progress_is_waited_for_except_on_a_redraw(self):
        """mcode writes its renewal in two files; a redraw keeps its cache instead of sleeping."""
        from pathlib import Path
        from agent_box import mcode_account, runtime
        from agent_box.config import Config
        from agent_box.errors import SharedFileConflict

        for cache_only, calls in ((False, 2), (True, 1)):
            outcomes = [SharedFileConflict("MiniMax login is refreshing"), AgentBoxError("signed out")]
            with (self.subTest(cache_only=cache_only), mock.patch("time.sleep"),
                  mock.patch.object(runtime, "runtime_config_base", return_value=Config()),
                  mock.patch.object(mcode_account, "configured_environment", return_value={}),
                  mock.patch.object(mcode_account, "profile_directory", return_value=Path("/nonexistent")),
                  mock.patch.object(mcode_account, "read_shared_file", return_value=(None, None)),
                  mock.patch.object(mcode_account, "login", side_effect=outcomes) as login):
                snapshot = usage.usage_snapshot("mcode", _cache_only=cache_only)
            self.assertEqual(login.call_count, calls)
            self.assertIn("signed out" if calls == 2 else "refreshing", snapshot["error"])


class UsageCommandTests(unittest.TestCase):
    """Named command refreshes must be bounded, cached and independent of layout."""

    def setUp(self):
        import tempfile
        from pathlib import Path
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.cache = self.root / "cache/usage-command.json"

    def _command(self, command, *, structured=False):
        value, _ = usage._command_usage(self.cache, command, usage._command_key(command), structured=structured)
        return value or usage.CUSTOM_PLACEHOLDER

    def test_plain_command_uses_first_nonempty_crlf_line(self):
        """Blank Windows-style lines must not hide the first custom value."""
        self.assertEqual(self._command(r"printf '\r\n \t\r\n 12 left \r\nignored\r\n'"), "12 left")

    def test_structured_json_keeps_literal_unicode_line_separators_inside_strings(self):
        """Parse valid JSON before sanitizing each segment's nonprintable characters."""
        import json
        import shlex

        rows = [{"id": "reports", "text": "a\u2028b\u2029c\u0085d"}, {"id": "builds", "text": "e"}]
        body = json.dumps(rows, ensure_ascii=False, indent=2)
        command = f"printf '\\r\\n%s\\r\\n%s\\r\\n' {usage.CUSTOM_HEADER} {shlex.quote(body)}"
        expected = [
            {"id": "reports", "text": "abcd", "color": "magenta"},
            {"id": "builds", "text": "e", "color": "green"},
        ]
        self.assertEqual(self._command(command, structured=True), expected)
        self.assertEqual(self._command(command, structured=True), expected)

    def test_failure_or_silence_shows_a_placeholder_instead_of_breaking_the_line(self):
        for command in ("echo partial; exit 3", "true", "exec /nonexistent/binary"):
            with self.subTest(command=command):
                self.assertEqual(self._command(command), usage.CUSTOM_PLACEHOLDER)

    def test_timeout_kills_children_that_keep_the_output_pipe_open(self):
        """Killing only `sh` would leave `sleep` holding stdout and the redraw waiting on it."""
        import time
        started = time.monotonic()
        with mock.patch.object(usage, "CUSTOM_TIMEOUT_SECONDS", 0.3):
            self.assertEqual(self._command("sleep 30; echo late"), usage.CUSTOM_PLACEHOLDER)
        self.assertLess(time.monotonic() - started, 5)

    def test_escape_sequences_are_removed_and_long_output_is_clipped(self):
        self.assertEqual(self._command("printf '\\033[2J\\033[31mred\\033[0m\\n'"), "[2J[31mred[0m")
        clipped = self._command(f"printf '{'x' * 100}'")
        self.assertEqual(len(clipped), usage.CUSTOM_MAX_WIDTH)
        self.assertTrue(clipped.endswith("…"))

    def test_cache_serves_the_same_command_but_never_another_one(self):
        runs = self.root / "runs"
        first = f"echo run >> {runs}; echo one"
        self.assertEqual(self._command(first), "one")
        self.assertEqual(self._command(first), "one")
        self.assertEqual(runs.read_text().count("run"), 1)
        self.assertEqual(self._command(f"echo run >> {runs}; echo two"), "two")
        self.assertNotIn("echo", self.cache.read_text(), "command text must not be cached")

    def test_unwritable_custom_cache_still_displays_the_command_result(self):
        """An unusable cache directory cannot make an otherwise good command disappear."""
        self.cache.parent.write_text("There is no directory here.")
        self.assertEqual(self._command("echo balance"), "balance")

    def test_custom_refresh_lock_timeout_never_starts_a_duplicate_command(self):
        """A caller that cannot acquire the refresh lock must leave its holder's cache alone."""
        from agent_box import runtime

        with (mock.patch.object(runtime, "host_coordination_lock", side_effect=TimeoutError),
              mock.patch.object(usage, "run_usage_command") as run):
            self.assertEqual(self._command("echo balance"), usage.CUSTOM_PLACEHOLDER)
        run.assert_not_called()
        self.assertFalse(self.cache.exists())

    def test_custom_colors_reserve_explicit_choices_and_survive_cache_reads(self):
        """The first nine usable rows keep distinct colors and later rows are ignored."""
        import json
        import shlex

        rows = [
            {"id": "one", "text": "A", "color": "green"},
            {"id": "two", "text": "B"},
            {"id": "three", "text": "C", "color": "magenta"},
            {"id": "four", "text": "D", "color": "green"},
            {"id": "five", "text": "E", "color": "unknown"},
            {"id": "six", "text": "F", "color": ["magenta"]},
            {"id": "seven", "text": "G"},
            {"id": "eight", "text": "H", "color": "cyan"},
            {"id": "nine", "text": "I"},
            {"id": "ten", "text": "J", "color": "amber"},
        ]
        command = f"printf '%s\\n' {usage.CUSTOM_HEADER} {shlex.quote(json.dumps(rows))}"
        values = self._command(command, structured=True)
        self.assertEqual([row["id"] for row in values], [row["id"] for row in rows[:9]])
        self.assertEqual([row["color"] for row in values],
                         ["green", "red", "magenta", "indigo", "orange", "olive", "slate", "cyan", "amber"])
        with mock.patch.object(usage, "run_usage_command", side_effect=AssertionError("missed warm cache")):
            self.assertEqual(self._command(command, structured=True), values)

    def test_custom_colors_survive_missing_rows_failed_refresh_and_reordering(self):
        """A missing value keeps its color across a refresh failure while there is room."""
        import json
        import shlex

        source = self.root / "values"
        command = f"cat {shlex.quote(str(source))}"
        cache = self.cache

        def refresh(*ids):
            if cache.exists():
                os.utime(cache, (0, 0))
            if not ids:
                source.unlink()
                self.assertEqual(self._command(command, structured=True), usage.CUSTOM_PLACEHOLDER)
                self.assertEqual(self._command(command, structured=True), usage.CUSTOM_PLACEHOLDER)
                return {}
            rows = [{"id": key, "text": key} for key in ids]
            source.write_text(f"{usage.CUSTOM_HEADER}\n{json.dumps(rows)}\n")
            values = self._command(command, structured=True)
            self.assertEqual([row["id"] for row in values], list(ids))
            return {row["id"]: row["color"] for row in values}

        original = refresh("builds", "reports")
        self.assertEqual(refresh("reports"), {"reports": original["reports"]})
        refresh()
        self.assertEqual(refresh("logs", "reports"), {"logs": "red", "reports": original["reports"]})
        self.assertEqual(refresh("reports", "builds", "logs"), {**original, "logs": "red"})

        full = refresh("reports", *(f"job-{index}" for index in range(8)))
        self.assertEqual(full["reports"], original["reports"])
        self.assertEqual(len(set(full.values())), 9)
        self.assertEqual(set(json.loads(cache.read_text())["colors"]), set(full))

    def test_explicit_custom_color_overrides_cached_automatic_color(self):
        """A later explicit request takes priority, and other assignments stay distinct."""
        command = "quota fixture"
        builds = {"id": "builds", "text": "builds"}
        reports = {"id": "reports", "text": "reports"}
        with mock.patch.object(usage, "run_usage_command", return_value=[builds, reports]):
            self.assertEqual([row["color"] for row in self._command(command, structured=True)], ["magenta", "green"])

        os.utime(self.cache, (0, 0))
        with mock.patch.object(usage, "run_usage_command",
                               return_value=[builds, {**reports, "color": "magenta"}]):
            expected = [{**builds, "color": "green"}, {**reports, "color": "magenta"}]
            self.assertEqual(self._command(command, structured=True), expected)
            self.assertEqual(self._command(command, structured=True), expected)

    def test_expired_cache_ignores_invalid_custom_color_hints(self):
        """Only valid, unique palette hints can reserve colors on refresh."""
        import json

        command = "quota fixture"
        cache = self.cache
        cache.parent.mkdir()
        cache.write_text(json.dumps({
            "command": usage._command_key(command),
            "values": [{"id": "reports", "text": "stale", "color": "slate"}],
            "colors": {"INVALID": "magenta", "reports": ["red"], "empty": "#123456",
                       "builds": "green", "other": "green"},
        }))
        cache.chmod(0o600)
        os.utime(cache, (0, 0))
        rows = [{"id": key, "text": key} for key in ("reports", "other")]
        with mock.patch.object(usage, "run_usage_command", return_value=rows):
            self.assertEqual(self._command(command, structured=True), [
                {**rows[0], "color": "magenta"}, {**rows[1], "color": "red"},
            ])

    def test_failures_are_cached_so_a_slow_command_does_not_stall_every_redraw(self):
        runs = self.root / "runs"
        command = f"echo run >> {runs}; exit 1"
        for _ in range(2):
            self.assertEqual(self._command(command), usage.CUSTOM_PLACEHOLDER)
        self.assertEqual(runs.read_text().count("run"), 1)

    def test_host_and_box_snapshots_carry_the_same_shared_usage_blocks(self):
        """Native activation stays host policy while both renderers use the saved usage switches."""
        from agent_box import runtime
        from agent_box.config import Config
        config = Config()
        config.agents.claude.statusline.enabled = False
        config.usage = {
            "enabled": ["mcode", "agy"],
            "commands": {"command:balance": {"name": "Balance", "command": "echo balance"}},
        }
        for container in (False, True):
            directory = self.root / str(container)
            runtime.sync_tracker_runtime(config, directory, policy=True, container=container)
            snapshot = directory / "config.json"
            with mock.patch.dict(os.environ, {"AGENT_BOX_RUNTIME_CONFIG": str(snapshot)}, clear=True):
                layout = usage.configured_usage_layout()
                self.assertEqual(layout.to_dict(), config.usage)
                self.assertTrue(layout.enabled("mcode"))
                self.assertTrue(layout.enabled("agy"))
                for disabled in ("claude", "codex", "agy-third-party", "command:balance"):
                    self.assertFalse(layout.enabled(disabled))


if __name__ == "__main__":
    unittest.main()
