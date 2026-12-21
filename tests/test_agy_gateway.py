"""Named Antigravity connections use one account per conversation."""
import contextlib
import curses
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import io
import json
import os
from pathlib import Path
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch

from agent_box import agy, agy_launch, cli, config_menu, external_launch as ext, provider_runner, runtime
from agent_box.config import Config
from agent_box.errors import AgentBoxError
import test_config_menu as menu

KEY = "fixture-gateway-key"
ROUTER = "openrouter/free"
GO = "subq-savant-1.4-free"


def connection(url="https://example.invalid/api/v1/", **options):
    return Config.from_dict({"agents": {"external_apis": {"lab": {
        "enabled": True, "api_key": KEY, "models": {ROUTER: {}, GO: {}},
        "mcode": {"url": url}, **options,
    }}}})


def managed_command(config, route):
    ext.check_model_effort(config, route)
    with (tempfile.TemporaryDirectory() as directory,
          patch.object(agy_launch, "role_environment", return_value=("agy", {}, Path(directory))),
          patch("agent_box.role_tools.server", return_value=({"type": "stdio"}, None))):
        private = Path(directory)
        command, *_ = agy_launch.managed(route, "scout", config, private, {}, private, (), redactions=set())
    return command


class GatewayTests(unittest.TestCase):
    def test_derived_route_is_visible_without_overwriting_the_gemini_url(self):
        """The same saved connection must remain editable and selectable in project roles."""
        config = connection()
        draft = config.to_dict()
        provider = draft["agents"]["external_apis"]["lab"]
        self.assertEqual(provider["agy"], {"url": "", "default_model": "", "env": {}})
        self.assertEqual(ext.selected_model(Config.from_dict(draft), "lab", "agy", []), ROUTER)
        path = ("agents", "external_apis", "lab", "agy", "default_model")
        self.assertEqual(config_menu.value_choices(path, provider["agy"], draft), ["", ROUTER, GO])
        with patch.object(cli, "effective_config", return_value=config), contextlib.redirect_stdout(io.StringIO()) as out:
            cli.config_show()
        self.assertIn("Gateway via mcode (https://example.invalid/api/v1/chat/completions)", out.getvalue())
        self.assertNotIn(KEY, out.getvalue())
        keys = [*menu.select("workflow"), "\n", *menu.select("scout", ("workflow",)), "\n",
                *menu.select("models", ("workflow", "scout")), "\n", "\n",
                *f"[agy@lab: {ROUTER}]", "\n", "\x1b", "\x1b", "\x1b", curses.KEY_END, curses.KEY_UP, "\n"]
        result, screen = menu.ConfigMenuTests().edit(config, keys)
        self.assertIn("Gateway via mcode", "\n".join(screen.drawn))
        candidate, = result.config.workflow.scout.models
        self.assertEqual((candidate["provider"], candidate["api_provider"], candidate["model"]), ("agy", "lab", ROUTER))
        config_menu.sync_models("lab", provider, {"a": {}, ROUTER: {}, GO: {}})
        self.assertEqual(provider["agy"]["default_model"], ROUTER)

    def test_only_a_compatible_sibling_supplies_a_missing_endpoint(self):
        """Missing keys or other protocols must fail before the CLI can use saved billing."""
        for protocol in ("anthropic-messages", "openai-responses", "google-generative-ai"):
            config = connection(mcode={"url": "https://example.invalid", "api_format": protocol})
            with self.subTest(protocol=protocol), self.assertRaisesRegex(AgentBoxError, "agy.url"):
                ext.selected_model(config, "lab", "agy", [])
        with self.assertRaisesRegex(AgentBoxError, "agy.url"):
            ext.selected_model(connection(""), "lab", "agy", [])
        missing = connection(api_key=" ")
        with self.assertRaisesRegex(AgentBoxError, "requires an API key"):
            ext.selected_model(missing, "lab", "agy", [])
        with (patch("agent_box.config.effective_config", return_value=missing),
              self.assertRaisesRegex(AgentBoxError, "requires an API key")):
            provider_runner.preflight(dict(provider="agy", api_provider="lab", model=GO, effort="default"))
        for model in ("../actor", "org//actor", "org/../actor", "https://example.invalid", "org/actor,other"):
            with self.subTest(model=model), self.assertRaises(AgentBoxError):
                ext.selected_model(connection(), "lab", "agy", ["--model", model])

    def test_explicit_gemini_keeps_plain_ids_and_blocks_gateway_overrides(self):
        """A sibling Chat Completions endpoint cannot alter Gemini billing or its model grammar."""
        config = connection(agy={"url": "https://gemini.invalid"})
        self.assertEqual(ext.selected_model(config, "lab", "agy", []), GO)
        with self.assertRaisesRegex(AgentBoxError, "plain model ID"):
            ext.selected_model(config, "lab", "agy", ["--model", ROUTER])
        with self.assertRaisesRegex(AgentBoxError, "plain model ID"):
            ext.check_model_effort(config, dict(provider="agy", api_provider="lab", model=ROUTER))
        # The project editor saves only what workflow validation accepts.
        pin = dict(provider="agy", api_provider="lab", model=ROUTER, effort="default")
        draft = config.to_dict()
        draft["workflow"] = {"scout": {"models": [pin]}}
        errors = Config.from_dict(draft).workflow.validate(config.agents.external_apis)
        self.assertTrue(any("plain model ID" in error for error in errors), errors)
        self.assertFalse(Config.from_dict(draft).workflow.validate(connection().agents.external_apis))
        with tempfile.TemporaryDirectory() as directory:
            command, env = ext.prepare(["agy"], "lab", "agy", config, directory, {"AGY_LLM_GATEWAY_API_KEY": "stale"})
            self.assertEqual(command[-1], agy.EXTERNAL_MODEL)
            self.assertEqual(env[agy.API_KEY_ENV], KEY)
            self.assertEqual(env[agy.API_URL_ENV], "https://gemini.invalid")
            self.assertNotIn("AGY_LLM_GATEWAY_API_KEY", env)

    def test_prepared_gateway_detects_endpoint_changes_but_allows_key_rotation(self):
        """An unchanged empty agy.url must not hide a switch to a different server."""
        config = connection()
        route = dict(provider="agy", **ext.route_identity(config, "lab", "agy"))
        spec = config.agents.external_apis["lab"]
        spec.api_key = "rotated"
        ext.check_route(config, route)
        spec.mcode.url = "https://changed.invalid/v1"
        with self.assertRaisesRegex(AgentBoxError, "changed"):
            ext.check_route(config, route)

    def test_switching_to_gateway_resets_effort_and_managed_launch_ignores_saved_levels(self):
        """A carried Codex effort would make agy reject both a new selection and an existing saved route."""
        config = connection()
        config.workflow.scout.models = [dict(provider="codex", model="gpt-6-astra", effort="high",
                                             api_provider="", speed="inherit")]
        keys = [*menu.select("workflow"), "\n", *menu.select("scout", ("workflow",)), "\n",
                *menu.select("models", ("workflow", "scout")), "\n", "\n", "\n",
                *f"[agy@lab: {ROUTER}]", "\n", "\x1b", "\x1b", "\x1b", curses.KEY_END, curses.KEY_UP, "\n"]
        result, _ = menu.ConfigMenuTests().edit(config, keys)
        candidate, = result.config.workflow.scout.models
        self.assertEqual(candidate, dict(provider="agy", api_provider="lab", model=ROUTER,
                                         effort="default", speed="inherit"))
        saved = dict(candidate, effort="high")
        self.assertEqual(config_menu.candidate_efforts(saved, config.to_dict()), ("default",))
        self.assertNotIn("--effort", managed_command(config, saved))

    def test_discovered_minimal_effort_cannot_block_either_gateway_launcher(self):
        """A shared catalog can advertise a default outside agy's vocabulary that Gateway never sends."""
        config = connection(models={ROUTER: {"discovered": {"effort": "minimal",
                                                            "supported_efforts": ["minimal", "high"]}}})
        route = dict(provider="agy", api_provider="lab", model=ROUTER, effort="default")
        self.assertEqual(ext.selected_model(config, "lab", "agy", []), ROUTER)
        with tempfile.TemporaryDirectory() as directory:
            standalone, _ = ext.prepare(["agy"], "lab", "agy", config, directory, {})
        for command in (standalone, managed_command(config, route)):
            self.assertEqual(command[command.index("--model") + 1], ROUTER)
            self.assertNotIn("--effort", command)

    def test_standalone_gateway_forwards_explicit_effort_for_the_cli_to_reject(self):
        """Silently dropping a standalone flag would hide agy's unsupported effort error."""
        with tempfile.TemporaryDirectory() as directory:
            command, _ = ext.prepare(["agy", "--effort", "high"], "lab", "agy", connection(), directory, {})
        self.assertEqual(command[command.index("--effort") + 1], "high")

    def test_gateway_launch_omits_the_catalog_default_effort(self):
        """agy 1.6.0 rejects --effort for Gateway models, so a discovered default would break every launch."""
        models = {ROUTER: {"discovered": {"effort": "high", "supported_efforts": ["low", "high", "max"]}}}
        with tempfile.TemporaryDirectory() as directory:
            cmd, _ = ext.prepare(["agy"], "lab", "agy", connection(models=models), directory, {})
        self.assertNotIn("--effort", cmd)
        gemini = connection(models={"plain": models[ROUTER]}, agy={"url": "https://gemini.invalid"})
        with tempfile.TemporaryDirectory() as directory:
            cmd, _ = ext.prepare(["agy", "--model", "plain"], "lab", "agy", gemini, directory, {})
        self.assertIn("--effort", cmd)

    def test_a_large_catalog_keeps_the_selected_model_within_agys_limit(self):
        """agy 1.6.0 reads only the first 32 Gateway models; a later selection is rejected as unknown."""
        config = connection(models={f"vendor/model-{n}": {} for n in range(100)})
        with tempfile.TemporaryDirectory() as directory:
            _, env = ext.prepare(["agy", "--model", "vendor/model-99"], "lab", "agy", config, directory, {})
        models = env["AGY_LLM_GATEWAY_MODELS"].split(",")
        self.assertEqual(models[0], "vendor/model-99")
        self.assertEqual(len(models), agy.GATEWAY_MODEL_LIMIT)

    def test_session_header_survives_repreparation_and_credentials_stay_local(self):
        """Only a new session snapshot may change the ID, even for a manual model."""
        config = connection(agy={"default_model": GO})
        original = {"GOOGLE_API_KEY": "other", "GEMINI_API_KEY": "ambient", "GOOGLE_GENAI_USE_VERTEXAI": "true",
                    "GOOGLE_APPLICATION_CREDENTIALS": "/other", "AGY_LLM_GATEWAY_HEADERS": "inherited",
                    "AGY_LLM_GATEWAY_API_KEY": "parent", "AGY_LLM_GATEWAY_EXTRA": "drop"}
        sessions = []
        for run in ("first", "first", "next"):
            with tempfile.TemporaryDirectory() as directory:
                parent = dict(original, AGENT_BOX_RUNTIME_CONFIG=f"/snapshots/{run}/config.json")
                cmd, env = ext.prepare(["agy", "--model", "org/manual"], "lab", "agy", config, directory, parent)
                self.assertEqual(env["AGY_LLM_GATEWAY_MODELS"].split(","), ["org/manual", ROUTER, GO])
                self.assertEqual(cmd[-1], "org/manual")
                self.assertFalse(any(name.startswith(("GOOGLE_", "GEMINI_")) for name in env))
                self.assertNotIn("AGY_LLM_GATEWAY_EXTRA", env)
                self.assertEqual(ext.builtin_environment(env), parent)
                self.assertNotIn(KEY, str(cmd) + "".join(p.read_text() for p in Path(directory).iterdir()))
                headers = json.loads(env["AGY_LLM_GATEWAY_HEADERS"])
                sessions.append(headers["x-opencode-session"])
        self.assertEqual(sessions[0], sessions[1])
        self.assertNotEqual(sessions[0], sessions[2])
        config.box.env.set["AGY_LLM_GATEWAY_API_KEY"] = KEY
        invocation, env = runtime.invocation_env(config, "agy")
        self.assertIn("AGY_LLM_GATEWAY_API_KEY", invocation)
        self.assertNotIn(KEY, str(invocation))
        self.assertEqual(env["AGY_LLM_GATEWAY_API_KEY"], KEY)


# The suite's isolated PATH has no provider binaries. This stand-in exercises
# the process boundary and stream handling. The native probe below shares the server.
CLIENT = r'''
import json, os, pathlib, sys, urllib.request
if sys.argv[1:] == ["--version"]:
    print("1.6.0")
    sys.exit()
env = os.environ
managed = "--agent" in sys.argv
home = pathlib.Path(env["HOME"])
path = (home / ".gemini/antigravity-cli/settings.json" if managed else
        pathlib.Path(sys.argv[sys.argv.index("--settings") + 1]))
profile = json.loads(path.read_text())
assert profile["modelProvider"] == "" and "customModelsConfig" not in profile
assert path.stat().st_mode & 0o777 == 0o600
key = env["AGY_LLM_GATEWAY_API_KEY"]
assert key not in str(sys.argv) + path.read_text()
assert not any(name.startswith(("GEMINI_", "GOOGLE_")) for name in env)
assert env["AGY_LLM_GATEWAY_WIRE_PROTOCOL"] == "openai"
model = sys.argv[sys.argv.index("--model") + 1]
assert model in env["AGY_LLM_GATEWAY_MODELS"].split(",")
if managed:
    assert profile["permissions"]["allow"] == ["mcp(scope/*)"]
    assert env["AGY_CLI_FORCE_FILE_TOKEN_STORAGE"] == "1"
    assert not list(path.parent.glob("*oauth*"))
    assert json.loads(sys.stdin.readline())["event"] == "user"
base = env["AGY_LLM_GATEWAY_URL"]
assert base.startswith("http://127.0.0.1:")
headers = json.loads(env["AGY_LLM_GATEWAY_HEADERS"])
headers["Authorization"] = "Bearer " + key
body = json.dumps({"model": model, "stream": True}).encode()
for _ in range(2):
    request = urllib.request.Request(base + "/v1/chat/completions", body, headers)
    with urllib.request.urlopen(request, timeout=5) as response:
        frames = [line[6:].strip() for line in response if line.startswith(b"data: ")]
    assert frames.pop() == b"[DONE]"
    reply = "".join(json.loads(frame)["choices"][0]["delta"].get("content", "") for frame in frames)
    assert reply == "fixture reply"
if managed:
    def emit(event, **fields):
        print(json.dumps({"event": event, "conversation_id": "test", event: dict(fields, conversation_id="test")}))
    emit("init", model=model, cwd=os.getcwd(), agent="scope")
    emit("step_update", step_type="user_input", state="DONE", step_index=0)
    emit("step_update", step_type="agent_response", state="DONE", step_index=1, text_delta=reply)
    emit("result", status="SUCCESS", response=reply + " " + key, num_turns=1)
'''


class StreamingHandler(BaseHTTPRequestHandler):
    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        self.server.requests.append((self.path, self.headers, body))
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.end_headers()
        for delta, finish in (({"role": "assistant", "content": "fixture "}, None),
                              ({"content": "reply"}, None), ({}, "stop")):
            event = dict(id="chatcmpl-fixture", object="chat.completion.chunk", created=1, model=body["model"],
                         choices=[dict(index=0, delta=delta, finish_reason=finish)])
            self.wfile.write(f"data: {json.dumps(event)}\n\n".encode())
            self.wfile.flush()
        self.wfile.write(b"data: [DONE]\n\n")

    def log_message(self, *args):
        pass


class GatewayStreamTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.repo = self.root / "repo"
        self.repo.mkdir()
        self.profiles = self.root / "profiles"
        self.profiles.mkdir()
        self.enterContext(patch.object(ext, "SESSION_TEMP_ROOT", self.profiles))
        self.enterContext(patch.object(provider_runner, "SESSION_TEMP_ROOT", self.profiles))
        self.enterContext(patch.object(provider_runner, "WORKFLOW_STATE", self.root / "workflow"))
        self.enterContext(patch.object(agy, "in_managed_workspace", return_value=False))
        self.server = self.enterContext(ThreadingHTTPServer(("127.0.0.1", 0), StreamingHandler))
        self.server.requests = []
        thread = threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(self.server.shutdown)

    def exercise(self, binary, *, native=False):
        sessions = set()
        env = dict(HOME=str(self.root), PATH=str(binary.parent) + os.pathsep + os.defpath,
                   AGY_CLI_DISABLE_AUTO_UPDATE="1", AGY_CLI_FORCE_FILE_TOKEN_STORAGE="1",
                   GEMINI_API_KEY="other-account", GOOGLE_API_KEY="another-account",
                   GOOGLE_GEMINI_BASE_URL="https://wrong.invalid", AGY_LLM_GATEWAY_HEADERS="stale")
        with contextlib.chdir(self.repo), patch.dict(os.environ, env, clear=True):
            for prefix, model in (("/api", ROUTER), ("/inference/go/openai", GO)):
                base = f"http://127.0.0.1:{self.server.server_port}{prefix}"
                config = connection(base + "/v1/", agy={"default_model": model})
                for managed in (False, True):
                    with self.subTest(model=model, managed=managed), patch("agent_box.config.effective_config", return_value=config):
                        self.server.requests.clear()
                        if managed:
                            route = dict(provider="agy", api_provider="lab", model=model, effort="default")
                            diagnostics = {}
                            report = provider_runner.run(route, "scout", self.repo, "hello", timeout=30,
                                                         diagnostics=diagnostics)
                            self.assertEqual(report.strip(), "fixture reply" if native else "fixture reply <redacted credential>")
                            self.assertNotIn(KEY, json.dumps(diagnostics))
                        else:
                            self.assertEqual(ext.main(["lab", "agy", str(binary), "-p", "hello"]), 0)
                        self.assertEqual(list(self.profiles.iterdir()), [])
                        self.assertGreaterEqual(len(self.server.requests), 1 if native else 2)
                        ids = set()
                        for path, headers, body in self.server.requests:
                            self.assertEqual(path, prefix + "/v1/chat/completions")
                            self.assertEqual(body["model"], model)
                            self.assertIs(body["stream"], True)
                            self.assertEqual(headers.get_all("authorization"), ["Bearer " + KEY])
                            self.assertNotIn("x-goog-api-key", headers)
                            session, = headers.get_all("x-opencode-session", [])
                            self.assertTrue(session)
                            ids.add(session)
                        self.assertEqual(len(ids), 1)
                        self.assertTrue(ids.isdisjoint(sessions))
                        sessions.update(ids)

    def test_both_launchers_isolate_gateway_requests_and_remove_private_files(self):
        """A retry must keep one session, and the next standalone or managed launch needs a new one."""
        binary = self.root / "agy"
        binary.write_text(f"#!{sys.executable}\n" + CLIENT)
        binary.chmod(0o700)
        self.exercise(binary)

    @unittest.skipUnless(os.environ.get("AGY_GATEWAY_TEST_BINARY"), "requires an explicit native agy executable")
    def test_native_gateway_streams_to_the_same_loopback_routes(self):
        """Verify the installed CLI's URL, model and header conventions independently of the stand-in."""
        binary = self.root / "agy"
        binary.symlink_to(Path(os.environ["AGY_GATEWAY_TEST_BINARY"]).resolve(strict=True))
        self.exercise(binary, native=True)
