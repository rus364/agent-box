"""Catalog probes never need a real client, network, or user-owned credentials."""
import io
import json
import os
from pathlib import Path
import signal
import subprocess
import tempfile
import threading
import unittest
from contextlib import redirect_stderr, redirect_stdout
from unittest.mock import MagicMock, patch

from agent_box import agy, model_catalog, paths, runtime
from agent_box.config import AGENT_PROXY_FILE, AgentProxyConfig, Config
from agent_box.external_launch import BASELINE_ENV


def claude_response(models, **response_fields):
    return json.dumps({"type": "control_response", "response": {
        "request_id": "catalog-probe", "subtype": "success",
        "response": {"models": models}, **response_fields}})


class CatalogTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name)
        self.home = self.root / "claude"
        self.home.mkdir()
        self.config = Config()
        self.enterContext(patch.object(runtime, "runtime_config_base", return_value=self.config))
        self.enterContext(patch.object(paths, "CONTAINER_AGY_ROOT", self.root / "agy-profile"))
        for target, value in (("CLAUDE_HOME", self.home), ("CODEX_HOME", self.root / "codex")):
            patcher = patch.object(model_catalog, target, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        for target, kwargs in (
            ("shutil.which", {"side_effect": lambda provider, **kwargs: str(self.root / provider)}),
            ("_probe", {"return_value": ""}),
            ("subprocess.Popen", {"side_effect": AssertionError("Real process forbidden")}),
        ):
            patcher = patch("agent_box.model_catalog." + target, **kwargs)
            setattr(self, target.rsplit(".", 1)[-1], patcher.start())
            self.addCleanup(patcher.stop)

    def test_codex_refresh_uses_visible_unique_ids_and_anchored_home(self):
        """Only selectable CLI models replace fallback, without reading a disk cache."""
        self._probe.return_value = json.dumps({"models": [
            {"slug": "gpt-6-astra", "visibility": "list"},
            {"slug": "gpt-6-astra", "visibility": "list"},
            {"slug": "hidden", "visibility": "hide"},
            {"slug": "bad model", "visibility": "list"},
            {"slug": "new-model", "visibility": "list"}, None,
        ]})
        self.assertEqual(model_catalog.load_models("codex"), ("gpt-6-astra", "new-model"))
        command = self._probe.call_args.args[0]
        self.assertEqual(command, [str(self.root / "codex"), "debug", "models"])
        self.assertEqual(self._probe.call_args.kwargs["env"]["CODEX_HOME"], str(self.root / "codex"))

    def test_claude_retains_aliases_and_concrete_ids_but_not_default_sentinel(self):
        """Concrete long-context IDs survive while duplicate/default choices disappear."""
        self._probe.return_value = claude_response([
            {"value": "default", "resolvedModel": "claude-sonnet-5"},
            {"value": "sonnet", "resolvedModel": "claude-sonnet-5"},
            {"value": "opus[1m]", "resolvedModel": "claude-opus-5[1m]"},
            {"value": "bad value", "resolvedModel": None}, None,
        ])
        self.assertEqual(model_catalog.load_models("claude"),
                         ("claude-sonnet-5", "sonnet", "opus[1m]", "claude-opus-5[1m]"))

    def test_claude_auth_copy_is_private_and_all_initialization_writes_are_removed(self):
        """Initialization may refresh copied credentials but cannot overwrite host state."""
        credentials = self.home / ".credentials.json"
        credentials.write_text('{"test-token":"credential-value"}')
        settings = self.home / "settings.json"
        settings.write_text('{"hooks":{"must-not-run":true}}')
        directories = []

        def probe(command, *, env, cwd, request):
            directory = Path(cwd)
            directories.append(directory)
            self.assertEqual(env["CLAUDE_CONFIG_DIR"], cwd)
            self.assertEqual(directory.stat().st_mode & 0o777, 0o700)
            copied = directory / ".credentials.json"
            self.assertEqual(copied.stat().st_mode & 0o777, 0o600)
            self.assertEqual(copied.read_bytes(), credentials.read_bytes())
            self.assertEqual(list(directory.iterdir()), [copied])
            self.assertEqual(env["ANTHROPIC_API_KEY"], "api-secret")
            self.assertNotIn("CLAUDECODE", env)
            self.assertNotIn("CLAUDE_CODE_SESSION_ID", env)
            self.assertNotIn("api-secret", " ".join(command))
            self.assertNotIn("credential-value", " ".join(command))
            for flag in ("--safe-mode", "--no-session-persistence", "--strict-mcp-config"):
                self.assertIn(flag, command)
            for flag in ("--tools", "--setting-sources"):
                self.assertEqual(command[command.index(flag) + 1], "")
            self.assertEqual(json.loads(command[command.index("--mcp-config") + 1]), {"mcpServers": {}})
            self.assertEqual(request.count("\n"), 1)
            self.assertEqual(json.loads(request), {"type": "control_request", "request_id": "catalog-probe",
                                                  "request": {"subtype": "initialize"}})
            copied.write_text("refreshed-secret")
            (directory / ".claude.json").write_text("initialization state")
            (directory / "backups").mkdir()
            return claude_response([{"value": "sonnet"}])

        self._probe.side_effect = probe
        with patch.dict(os.environ, {"ANTHROPIC_API_KEY": "api-secret", "CLAUDECODE": "1",
                                     "CLAUDE_CODE_SESSION_ID": "session"}):
            self.assertEqual(model_catalog.load_models("claude"), ("sonnet",))
        self.assertTrue(all(not directory.exists() for directory in directories))
        self.assertEqual(credentials.read_text(), '{"test-token":"credential-value"}')
        self.assertEqual(settings.read_text(), '{"hooks":{"must-not-run":true}}')
        self.assertEqual(set(self.home.iterdir()), {credentials, settings})

    def test_missing_clients_failures_timeouts_and_bad_outputs_use_static_fallback(self):
        """Client failures remain silent and every Claude attempt removes temporary state."""
        invalid = ["", "not json", "null", "[]", '{}', '{"models":{}}', '{"models":[]}',
                   claude_response([]), claude_response([{"value": "sonnet"}], request_id="other"),
                   claude_response([{"value": "sonnet"}], subtype="error"),
                   claude_response("sonnet"),
                   json.dumps({"type": "control_response", "response": None})]
        for provider in ("codex", "claude"):
            for failure in [FileNotFoundError("missing"), PermissionError("denied"),
                            subprocess.TimeoutExpired("client", 3),
                            subprocess.CalledProcessError(1, "client", stderr="secret"), *invalid]:
                with self.subTest(provider=provider, failure=type(failure).__name__), \
                     redirect_stdout(io.StringIO()) as stdout, redirect_stderr(io.StringIO()) as stderr:
                    self._probe.side_effect = failure if isinstance(failure, Exception) else None
                    self._probe.return_value = failure
                    self.assertEqual(model_catalog.load_models(provider), model_catalog.BUNDLED_MODELS[provider])
                    self.assertEqual(stdout.getvalue() + stderr.getvalue(), "")
                    if provider == "claude":
                        self.assertFalse(Path(self._probe.call_args.kwargs["cwd"]).exists())
        self.which.side_effect = None
        self.which.return_value = None
        self._probe.reset_mock()
        for provider in ("codex", "claude"):
            self.assertEqual(model_catalog.load_models(provider), model_catalog.BUNDLED_MODELS[provider])
        self._probe.assert_not_called()

    def test_claude_ignores_unrelated_responses_and_rejects_malformed_protocol(self):
        """Only the successful response matching our initialize request supplies models."""
        valid = claude_response([{"value": "sonnet"}])
        unrelated = claude_response([{"value": "wrong"}], request_id="other")
        self._probe.return_value = unrelated + "\n" + valid + "\n"
        self.assertEqual(model_catalog.load_models("claude"), ("sonnet",))
        self._probe.return_value = "not json\n" + valid
        self.assertEqual(model_catalog.load_models("claude"), model_catalog.BUNDLED_MODELS["claude"])

    def test_agy_probes_the_resolved_cli_and_reads_tab_delimited_ids(self):
        """Encoded levels group under their plain model while malformed rows never become suggestions."""
        executable = str(self.root / "verified-agy")
        self._probe.side_effect = [
            "1.5.30\n",
            "Gemini Models\ngemini-pro-orchestrator\tGemini Pro\n"
            "claude-sonnet-5-5-low\tClaude Sonnet 5.5 (Low)\n"
            "gemini-pro-orchestrator\tDuplicate\n--unsafe\tOption\n"
            "gpt-5.5\t\nmodel\tLabel\tExtra Field\n",
        ]
        with patch.object(model_catalog.agy, "in_managed_workspace", return_value=False), \
             patch.object(model_catalog.agy, "executable", return_value=executable) as resolve:
            self.assertEqual(model_catalog.load_models("agy"), {"gemini-pro-orchestrator": (),
                                                                "claude-sonnet-5-5": ("low",)})
        resolve.assert_called_once_with(bundled=False)
        version, catalog = self._probe.call_args_list
        self.assertEqual(version.args, ([executable, "--version"],))
        self.assertEqual(catalog.args, ([executable, "models"],))
        self.assertNotIn("timeout", version.kwargs)
        self.assertEqual(catalog.kwargs["timeout"], 12)
        self.assertEqual(catalog.kwargs["env"]["HOME"], str(model_catalog.paths.HOST_HOME))
        self.assertEqual(catalog.kwargs["env"]["AGY_CLI_DISABLE_AUTO_UPDATE"], "1")
        self.assertEqual(catalog.kwargs["cwd"], version.kwargs["cwd"])

    def test_agy_no_catalog_leaves_manual_ids_available(self):
        """Unknown versions and failed or empty lists must never offer a guessed subscription catalog."""
        with patch.object(model_catalog.agy, "in_managed_workspace", return_value=False), \
             patch.object(model_catalog.agy, "executable") as resolve:
            for executable, output in (
                (None, []), ("/fixture/agy", ["1.5.29\n"]),
                ("/fixture/agy", ["invalid version"]), ("/fixture/agy", ["1.5.30", ""]),
                ("/fixture/agy", ["1.5.30", subprocess.TimeoutExpired("agy models", 3)]),
            ):
                with self.subTest(executable=executable, output=output):
                    resolve.return_value = executable
                    self._probe.reset_mock(side_effect=True)
                    self._probe.side_effect = output
                    self.assertEqual(model_catalog.load_models("agy"), {})
                    self.assertEqual(self._probe.call_count, len(output))

    def test_builtin_catalogs_use_allowlisted_transport_after_restoring_named_api(self):
        """Every dynamic picker keeps the built-in connection and coordinator-relative trust roots."""
        baseline = self.root / "baseline.json"
        baseline.write_text(json.dumps({"ALL_PROXY": "http://builtin.example:3128"}))
        self.config.box.env.set = {"SSL_CERT_FILE": "stored.pem", "NODE_EXTRA_CA_CERTS": "trust/node.pem",
                                   "FIXTURE_SECRET": "unrelated"}
        env = {BASELINE_ENV: str(baseline), "ALL_PROXY": "http://named.example:3128",
               "AGENT_BOX_ENV_SSL_CERT_FILE": "prefixed.pem", "AGENT_BOX_ENV_NO_PROXY": "internal",
               "AGENT_BOX_ENV_PATH": "/wrong", "AGENT_BOX_ENV_ANTHROPIC_API_KEY": "unrelated"}
        with (patch.dict(os.environ, env, clear=True),
              patch.object(agy, "in_managed_workspace", return_value=False),
              patch.object(agy, "executable", return_value="/fixture/agy")):
            for provider, outputs in (
                ("agy", ["1.5.30", "model\tDisplay"]),
                ("claude", [claude_response([{"value": "model"}])]),
                ("codex", ['{"models":[{"slug":"model","visibility":"list"}]}']),
            ):
                with self.subTest(provider=provider):
                    self._probe.reset_mock()
                    self._probe.side_effect = outputs
                    expected = {"model": ()} if provider == "agy" else ("model",)
                    self.assertEqual(model_catalog.load_models(provider), expected)
                    for call in self._probe.call_args_list:
                        child = call.kwargs["env"]
                        self.assertEqual(child["ALL_PROXY"], "http://builtin.example:3128")
                        self.assertEqual(child["NO_PROXY"], "internal")
                        self.assertEqual(child["SSL_CERT_FILE"], str(Path.cwd() / "prefixed.pem"))
                        self.assertEqual(child["NODE_EXTRA_CA_CERTS"], str(Path.cwd() / "trust/node.pem"))
                        self.assertNotEqual(child["PATH"], "/wrong")
                        self.assertTrue({BASELINE_ENV, "FIXTURE_SECRET", "ANTHROPIC_API_KEY"}.isdisjoint(child))
            self.assertEqual(dict(os.environ), env)

    def test_agy_catalog_omits_exact_native_aliases(self):
        """A private managed profile cannot resolve native alias keys, even when they resemble built-in IDs."""
        settings = paths.agy_settings_path()
        settings.parent.mkdir(parents=True)
        settings.write_text(json.dumps({"modelProvider": "gemini", "customModelsConfig": {"customModels": {
            "fixture": {"modelName": "gemini-api://actor", "label": "fixture"},
            "gemini-4-neon-low": {"modelName": "gemini-api://actor", "label": "Custom Gemini"},
        }}}))
        self.config.box.env.set = {agy.API_KEY_ENV: "fixture-key"}
        self._probe.side_effect = ["1.5.30", "fixture\tfixture\ngemini-4-neon-low\tCustom Gemini\n"
                                   "gemini-4-neon\tGemini\nFixture\tSeparate ID\nactor\tfixture\n"]
        with (patch.object(agy, "in_managed_workspace", return_value=False),
              patch.object(agy, "executable", return_value="/fixture/agy")):
            self.assertEqual(model_catalog.load_models("agy"), {"gemini-4-neon": (), "Fixture": (), "actor": ()})

    def test_agy_catalog_groups_levels_by_form_for_any_model_name(self):
        """New families must group without code changes; ambiguous rows must not hide their real IDs."""
        self._probe.side_effect = [
            "1.5.30\n",
            "\n".join((
                "invented-aurora-low\tInvented Aurora (Low)",
                "gemini-pro-orchestrator-neon\tOrchestrator (Neon)",
                "mismatch-low\tMismatch (High)",
                "future-amber-max\tFuture Amber (MAX)",
                "future-amber-none\tFuture Amber (None)",
                "unknown-level-ultra\tUnknown Level (Ultra)",
                "plain-model\tPlain Model",
                "invented-aurora-xhigh\tInvented Aurora (XHigh)",
                "gemini-4-neon-high\tGemini Neon (High)",
                "gemini-4-neon\tGemini Neon",
                "gemini-4-neon-low\tGemini Neon (Low)",
                "gemini-4-neon-high\tGemini Neon (High)",
                "gemini-4-neon-none\tGemini Neon (None)",
            )) + "\n",
        ]
        with (patch.object(model_catalog.agy, "in_managed_workspace", return_value=False),
              patch.object(model_catalog.agy, "executable", return_value="/fixture/agy")):
            catalog = model_catalog.load_models("agy")
        self.assertEqual(list(catalog), ["invented-aurora", "gemini-pro-orchestrator-neon", "mismatch-low",
                                        "future-amber", "unknown-level-ultra", "plain-model", "gemini-4-neon"])
        self.assertEqual(catalog, {
            "invented-aurora": ("low", "xhigh"),
            "gemini-pro-orchestrator-neon": (),
            "mismatch-low": (),
            "future-amber": ("none", "max"),
            "unknown-level-ultra": (),
            "plain-model": (),
            "gemini-4-neon": ("none", "low", "high"),
        })

    def test_agy_catalog_does_not_group_onto_a_custom_plain_alias(self):
        """Replacing a user's custom alias key with grouped levels would launch a different model."""
        settings = paths.agy_settings_path()
        settings.parent.mkdir(parents=True, exist_ok=True)
        settings.write_text(json.dumps({"customModelsConfig": {"customModels": {
            "gemini-4-neon": {"modelName": "gemini-api://actor", "label": "Custom Neon"},
        }}}))
        self._probe.side_effect = [
            "1.5.30\n",
            "gemini-4-neon-low\tGemini Neon (Low)\n"
            "gemini-4-neon-high\tGemini Neon (High)\n"
            "gemini-4-neon\tCustom Neon\n",
        ]
        with (patch.object(model_catalog.agy, "in_managed_workspace", return_value=False),
              patch.object(model_catalog.agy, "executable", return_value="/fixture/agy")):
            self.assertEqual(model_catalog.load_models("agy"), {
                "gemini-4-neon-low": ("low",), "gemini-4-neon-high": ("high",),
            })

    def test_agy_catalog_uses_only_the_selected_native_billing(self):
        """Saved, prefixed and granted keys select Gemini without carrying a gateway into the probe."""
        settings = paths.agy_settings_path()
        settings.parent.mkdir(parents=True)
        baseline = self.root / "api-baseline.json"
        baseline.write_text(json.dumps({agy.API_KEY_ENV: "restored-key"}))
        self.config._agy_state_mounted = True
        blocked = {agy.API_URL_ENV: "https://wrong.example", "GOOGLE_API_KEY": "wrong-key",
                   "GOOGLE_GENAI_USE_VERTEXAI": "true", "AGENT_BOX_ENV_FIXTURE_SECRET": "unrelated"}
        for bundled, provider, saved, grants, extra, expected in (
            (False, "gemini", "saved-key", (), {}, "saved-key"),
            (False, "gemini", "saved-key", (), {"AGENT_BOX_ENV_GEMINI_API_KEY": "prefix-key"}, "prefix-key"),
            (False, "gemini", None, (), {BASELINE_ENV: str(baseline)}, "restored-key"),
            (False, "gemini", "saved-key", (), {"AGENT_BOX_ENV_GEMINI_API_KEY": ""}, None),
            (True, "gemini", None, (), {BASELINE_ENV: str(baseline)}, None),
            (True, "gemini", None, (agy.API_KEY_ENV,), {BASELINE_ENV: str(baseline)}, "restored-key"),
            (False, "antigravity", "saved-key", (), {BASELINE_ENV: str(baseline)}, None),
            (False, "vertex", "saved-key", (), {}, None),
        ):
            self.config.box.env.set = {
                "FIXTURE_SECRET": "unrelated", agy.API_URL_ENV: "https://saved-wrong.example",
            }
            if saved is not None:
                self.config.box.env.set[agy.API_KEY_ENV] = saved
            self.config._env_forward = grants
            settings.write_text(json.dumps({"modelProvider": provider}))
            with (self.subTest(bundled=bundled, provider=provider, saved=saved, grants=grants, extra=extra),
                  patch.dict(os.environ, {**blocked, agy.API_KEY_ENV: "ambient-key", **extra}, clear=True),
                  patch.object(agy, "in_managed_workspace", return_value=bundled),
                  patch.object(agy, "executable", return_value="/fixture/agy"),
                  patch.object(agy, "check_local_image_mounts"),
                  patch.object(agy, "state_mounted", return_value=True)):
                self._probe.reset_mock()
                self._probe.side_effect = ["1.5.30", "gemini-test\tGemini"]
                if expected is None and provider != "antigravity":
                    self.assertEqual(model_catalog.load_models("agy"), {})
                    self._probe.assert_not_called()
                    continue
                self.assertEqual(model_catalog.load_models("agy"), {"gemini-test": ()})
                version, catalog = self._probe.call_args_list
                self.assertNotIn(agy.API_KEY_ENV, version.kwargs["env"])
                self.assertEqual(catalog.kwargs["env"].get(agy.API_KEY_ENV), expected)
                self.assertTrue((blocked.keys() | {"FIXTURE_SECRET", BASELINE_ENV}).isdisjoint(catalog.kwargs["env"]))

    def test_agy_host_catalog_uses_current_proxy_in_place_of_parent_snapshot(self):
        """A saved proxy can reach the catalog and disabling it must remove stale credentials."""
        old = AgentProxyConfig(True, "http://old.example:8080").environment()
        current = Config()
        current.agents.proxy = AgentProxyConfig(True, "http://current.example:8082", "fixture", "private")
        with (patch.dict(os.environ, {**old, "AGENT_BOX_RUNTIME_CONFIG": "/fixture/host.json"}, clear=True),
              patch.object(runtime, "inside_box", return_value=False),
              patch.object(runtime, "load_config", return_value=current),
              patch.object(model_catalog.agy, "in_managed_workspace", return_value=False),
              patch.object(model_catalog.agy, "executable", return_value="/fixture/agy")):
            for enabled in (True, False):
                with self.subTest(enabled=enabled):
                    current.agents.proxy.enabled = enabled
                    self._probe.side_effect = ["1.5.30", "gemini-test\tGemini"]
                    self.assertEqual(model_catalog.load_models("agy"), {"gemini-test": ()})
                    env = self._probe.call_args.kwargs["env"]
                    expected = current.agents.proxy.environment()
                    self.assertEqual({key: env[key] for key in old if key in env}, expected)
                    self.assertEqual({key: os.environ[key] for key in old}, old)

    def test_agy_workspace_catalog_consumes_proxy_handoff(self):
        """A shell may have only the private proxy file and no credential forwarding grant."""
        proxy = AgentProxyConfig(True, "http://box.example:3128", no_proxy="localhost,.example").environment()
        handoff = self.root / "proxy.json"
        handoff.write_text(json.dumps(proxy))
        self.config._agy_state_mounted = True
        self._probe.side_effect = ["1.5.30", "gemini-test\tGemini"]
        workspace_env = {
            "AGENT_BOX_RUNTIME_CONFIG": "/fixture/workspace.json", AGENT_PROXY_FILE: str(handoff),
            "GEMINI_API_KEY": "unforwarded",
        }
        with (patch.dict(os.environ, workspace_env, clear=True),
              patch.object(runtime, "inside_box", return_value=True),
              patch.object(model_catalog.agy, "in_managed_workspace", return_value=True),
              patch.object(model_catalog.agy, "executable", return_value="/fixture/agy"),
              patch.object(model_catalog.agy, "check_local_image_mounts"),
              patch.object(model_catalog.agy, "state_mounted", return_value=True)):
            self.assertEqual(model_catalog.load_models("agy"), {"gemini-test": ()})
            env = self._probe.call_args.kwargs["env"]
        self.assertEqual({key: env[key] for key in proxy}, proxy)
        self.assertNotIn(AGENT_PROXY_FILE, env)
        self.assertNotIn("GEMINI_API_KEY", env)

    def test_live_catalogs_refresh_once_concurrently_alongside_the_bundled_minimax_list(self):
        """One unavailable provider must not spend the other provider's timeout budget."""
        barrier = threading.Barrier(2)

        def probe(command, **kwargs):
            barrier.wait(timeout=1)
            if command[1] == "debug":
                return json.dumps({"models": [{"slug": "codex-new", "visibility": "list"}]})
            return claude_response([{"value": "claude-new"}])

        self._probe.side_effect = probe
        with patch.object(model_catalog.agy, "executable", return_value=None):
            self.assertEqual(model_catalog.load_model_catalogs(), {"codex": ("codex-new",), "claude": ("claude-new",),
                                                                 "mcode": model_catalog.BUNDLED_MODELS["mcode"], "agy": {}})
        self.assertEqual(self._probe.call_count, 2)
        self.assertCountEqual([call.args[0] for call in self.which.call_args_list], ["codex", "claude"])


class ProbeTests(unittest.TestCase):
    def test_timeout_kills_wrapper_process_group_and_reaps_before_returning(self):
        """A timed-out npm wrapper must not leave its child holding pipes or credentials."""
        process = MagicMock(pid=123, returncode=-9)
        process.communicate.side_effect = [subprocess.TimeoutExpired("fixture", 3), ("", None)]
        with patch.object(model_catalog.subprocess, "Popen") as popen, \
             patch.object(model_catalog.os, "killpg") as kill:
            popen.return_value.__enter__.return_value = process
            with self.assertRaises(subprocess.TimeoutExpired):
                model_catalog._probe(["fixture"], env={}, request="request\n")
        self.assertTrue(popen.call_args.kwargs["start_new_session"])
        self.assertEqual(popen.call_args.kwargs["stderr"], subprocess.DEVNULL)
        process.communicate.assert_any_call("request\n", timeout=3)
        kill.assert_called_once_with(123, signal.SIGKILL)
        self.assertEqual(process.communicate.call_count, 2)

    def test_nonzero_process_exit_rejects_even_valid_stdout(self):
        """A failed refresh cannot lend credibility to partial catalog output."""
        process = MagicMock(returncode=1)
        process.communicate.return_value = ('{"models":[]}', None)
        with patch.object(model_catalog.subprocess, "Popen") as popen:
            popen.return_value.__enter__.return_value = process
            with self.assertRaises(subprocess.CalledProcessError):
                model_catalog._probe(["fixture"], env={})
        self.assertEqual(popen.call_args.kwargs["stdin"], subprocess.DEVNULL)
