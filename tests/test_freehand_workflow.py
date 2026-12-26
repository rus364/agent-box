"""Exercise the actual gate, managed runner and stdio server with a local Freehand stand-in."""
import io
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import signal
import tempfile
import unittest
from unittest.mock import patch

from agent_box import (agy, config, config_menu, external_config, external_launch, freehand, freehand_gate,
                       freehand_launch, freehand_result, launch_options, paths, provider_runner, routing, runtime,
                       review_navigation, text_delivery, workflow)
from agent_box.errors import AgentBoxError
from test_freehand import SECRET, named_settings


ROUTE = dict(provider="freehand", model="role-model", api_provider="team-a", effort="high")
PLAN = dict(provider="freehand", model="role-model", effort="high")
FALLBACK = dict(provider="codex", model="other", effort="medium")


FAKE = r'''
import json, os, stat, subprocess, sys
from pathlib import Path

VERSION = "0.2.0"
home = Path(os.environ["HOME"])
profile = Path(os.environ["FREEHAND_HOME"])
base = Path(__file__).parent
assert not {"OPENAI_API_KEY", "BASH_ENV", "PYTHONPATH", "USER_AGENT",
            "ANTHROPIC_API_KEY", "AGENT_BOX_FREEHAND_KEY_OTHER"} & os.environ.keys()
assert {"localhost", "127.0.0.1", "internal"} <= set(os.environ["NO_PROXY"].split(","))
if sys.argv[1:] == ["models", "--provider", "openai-responses"]:
    import signal, time
    assert home == base and profile == base / "account"
    assert "FREEHAND_AUTH_BASE" not in os.environ and os.environ["PATH"] == os.defpath
    (base / "status-pid").write_text(str(os.getpid()))
    if (base / "cancel").exists():
        runner = int((base / "cancel").read_text())
        assert os.getppid() == runner
        os.kill(runner, signal.SIGTERM)
        time.sleep(30)
    auth = profile / "auth.json"
    data = json.loads(auth.read_text())
    account = data["accounts"]["active-user"]
    assert account["refresh_token"] == "shared-refresh"
    if (base / "logout").exists():
        auth.unlink()
    elif (base / "switch").exists():
        data["active"] = "other"
        data["accounts"]["other"] = dict(account, subject="other", access_token="different-account")
        auth.write_text(json.dumps(data))
    else:
        account.update(access_token="renewed-access", refresh_token="rotated-refresh", id_token="renewed-id",
                       expires_at=time.time() + 3600, scopes=["read", "write"])
        auth.write_text(json.dumps(data))
    sys.exit()
assert Path.cwd() == home / "work"
assert profile.parent == home and stat.S_IMODE(profile.stat().st_mode) == 0o700
assert os.environ["TMPDIR"] == str(home)
issuer = os.environ.get("FREEHAND_AUTH_BASE")
variable = "AGENT_BOX_FREEHAND_KEY_TEAM_HA"
if sys.argv[1:] == ["--version"]:
    assert variable not in os.environ and issuer is None
    print("freehand", VERSION)
    sys.exit()
settings = json.loads((profile / "config.json").read_text())
speed_file = Path(__file__).resolve().with_name("speed")
if speed_file.exists():
    tier = {"service_tier": speed_file.read_text()}
    expected = tier if issuer else {"provider": "openai-chat", "request_extra": tier}
    for key, value in expected.items():
        assert settings.pop(key) == value
assert set(settings) == {"hooks", "mcp_servers", "notify"} and settings["notify"] == "off"
assert list(settings["hooks"]) == ["pre_bash"] and list(settings["mcp_servers"]) == ["scope"]
server = settings["mcp_servers"]["scope"]
if sys.argv[1] == "mcp":
    assert variable not in os.environ
    action, scope, *args = sys.argv[2:]
    assert scope == "scope"
    request = dict(jsonrpc="2.0", id=1, method="tools/list" if action == "tools" else "tools/call")
    if action == "call":
        if args[1:] == ["-"]:
            args[1] = sys.stdin.buffer.read()
            Path(__file__).resolve().with_name("stdin").write_bytes(args[1])
        request["params"] = dict(name=args[0], arguments=json.loads(args[1]) if len(args) > 1 else {})
    proc = subprocess.run([server["command"], *server["args"]], input=json.dumps(request) + "\n",
                          text=True, stdout=subprocess.PIPE, check=True, start_new_session=True)
    reply = json.loads(proc.stdout)["result"]
    if action == "tools":
        print(json.dumps([item["name"] for item in reply["tools"]]))
    else:
        print(reply["content"][0]["text"])
    sys.exit()

assert not os.environ.get("FREEHAND_SESSION")
assert {path.name for path in profile.iterdir()} == ({"auth.json", "host_id", "config.json"} if issuer else {"config.json"})
assert not (home / "AGENTS.md").exists() and not (home / "skills").exists()
prompt = sys.stdin.read()
assert prompt.startswith("Freehand Bash") and "freehand mcp call scope" in prompt and r"\u0027" in prompt
action = prompt.partition("\nHistory tool. ")[0].splitlines()[-1]
model = "role-model"
anthropic = action.startswith("anthropic")
if issuer:
    from http.client import HTTPConnection
    from urllib.parse import urlencode, urlsplit
    assert sys.argv[1:] == ["--provider", "openai-responses", "--model", model,
                            *([] if action == "default" else ["--effort", "high"]), "-p", "-", "--json"]
    assert variable not in os.environ and issuer.startswith("http://127.0.0.1:")
    for name in ("auth.json", "host_id"):
        assert stat.S_IMODE((profile / name).stat().st_mode) == 0o600
    assert (profile / "host_id").read_bytes() == b"urn:uuid:fixture\n"
    data = json.loads((profile / "auth.json").read_text())
    assert data["active"] == "active-user" and list(data["accounts"]) == ["active-user"]
    account = data["accounts"]["active-user"]
    assert account["access_token"] == "first-access" and account["id_token"] == "first-id"
    secret = account["refresh_token"]
    assert len(secret) >= 32 and "shared-refresh" not in str(data)
    port = urlsplit(issuer).port
    (base / "port").write_text(str(port))

    def request(method="POST", path="/api/accounts/oauth/token", **changes):
        form = dict(grant_type="refresh_token", refresh_token=secret, client_id="fixture-client", resource="model")
        conn = HTTPConnection("127.0.0.1", port, timeout=8)
        conn.request(method, path, urlencode(form | changes), {"Content-Type": "application/x-www-form-urlencoded"})
        response = conn.getresponse()
        result = response.status, json.loads(response.read())
        conn.close()
        return result
else:
    assert sys.argv[1:] == ["--provider", "anthropic" if anthropic else "openai-chat",
                            "--api-base", "https://messages.invalid/tenant" if anthropic else "https://chat.invalid/tenant/v1",
                            "--api-key-env", variable, "--model", model,
                            *([] if action == "anthropic" else ["--effort", "high"]), "-p", "-", "--json"]
    secret = os.environ[variable]
    assert secret == "fixture-named-key" and secret not in str(settings) + str(sys.argv)
print("private activity " + secret, file=sys.stderr)
session = profile / "sessions" / "fresh"
session.mkdir(parents=True)

def emit(kind, **fields):
    print(json.dumps(dict(type=kind, **fields)), flush=True)

emit("session", schema=1, id=session.name, path=str(session), version=VERSION, resumed=False)
emit("model_call", turn=2 if action == "reject-turn" else 1)
count = 0

def bash(command, *, truncate=False, reported=None):
    global count
    count += 1
    emit("tool_start", name="bash", args={"command": reported or command})
    hook, = settings["hooks"]["pre_bash"]
    payload = dict(event="pre_bash", cwd=os.getcwd(), session=session.name, command=command)
    checked = subprocess.run(hook, shell=True, input=json.dumps(payload), text=True, capture_output=True)
    if checked.returncode:
        assert "freehand mcp tools scope" in checked.stderr
        assert "freehand mcp call scope TOOL - <<'DELIM'" in checked.stderr
        output = "bash: blocked by hook: " + checked.stderr
    else:
        child = subprocess.run(["bash", "-lc", command], start_new_session=True, text=True,
                               env=dict(os.environ, FREEHAND_SESSION=session.name), stdout=subprocess.PIPE, check=True)
        output = child.stdout
    if action != "missing-read-result":
        if action.startswith("truncate ") or truncate:
            output_for_model = "truncated"
        else:
            output_for_model = "" if action == "lost-read" else output
        if not checked.returncode:
            output_for_model = (output_for_model.rstrip("\n") + "\n" if output_for_model.strip() else "") + "[exit 0, 0.2s]"
        emit("tool_end", name="bash", result=output_for_model)
    return output

def call(tool, *, truncate=False, **args):
    return bash("freehand mcp call scope " + tool + " '" + json.dumps(args) + "'", truncate=truncate)

summary = "complete " + secret
if action in ("refresh", "cancel", "logout", "switch"):
    if action == "refresh":
        for bad in (dict(refresh_token="wrong"), dict(path="/wrong"), dict(method="GET"),
                    dict(grant_type="password"), dict(client_id="wrong")):
            assert request(**bad) == (400, {"error": "invalid_grant"})
        assert not (base / "status-pid").exists()
    if action in ("logout", "switch"):
        assert "fixture content" in call("inspect_path", entry="input.txt")
        assert request() == (400, {"error": "invalid_grant"})
        action = "auth"
    else:
        status, token = request()
        assert status == 200 and 3500 <= token.pop("expires_in") <= 3600
        assert token == dict(access_token="renewed-access", refresh_token=secret, scope="read write", token_type="Bearer")
        summary += " first-access first-id shared-refresh renewed-access renewed-id rotated-refresh"
elif action == "misreported-read":
    command = """freehand mcp call scope inspect_path - <<'END'
{"entry":"input.txt"}
END"""
    bash(command, reported=command.replace("input.txt", "other.txt"))
elif action.startswith("bash "):
    for command in json.loads(action.removeprefix("bash ")):
        bash(command)
elif action == "edit":
    assert "edit_file" in json.loads(bash("freehand mcp tools scope"))
    assert "edit_file" in call("save_file", entry="ok.txt", text="")
    bash("""freehand mcp call scope edit_file - <<'END'
{"entry":"ok.txt","old":"before","new":"it's $HOME & `pwd`"}
END""")
elif action in ("write", "outside", "outside-stall") or action.startswith("blocked "):
    call("save_file", entry="outside.txt" if action.startswith("outside") else "ok.txt", text="saved")
    if action == "outside-stall":
        import time
        time.sleep(30)
    if action.startswith("blocked "):
        assert bash(f"touch {action.split(' ', 1)[1]}").startswith("bash: blocked by hook:")
elif action == "replace-cli":
    call("save_file", entry="freehand", text="replacement")
elif action == "replace-interpreter":
    call("save_file", entry=".venv/pyvenv.cfg", text="replacement")
elif action == "replace-runtime":
    call("save_file", entry=".venv/lib/freehand/cli.py", text="replacement")
elif action in ("read", "late", "lost-read", "missing-read-result"):
    assert "fixture content" in call("inspect_path", entry="input.txt")
elif action == "empty":
    for entry in ("empty.txt", "empty-dir"):
        assert not call("inspect_path", entry=entry).strip()
elif action.startswith(("patch ", "truncate-patch ")):
    kind, directory, view = action.split(" ", 2)
    evidence = Path(directory)
    assert "evidence text" in call("inspect_path", entry=str(evidence / "page-000001.txt"))
    assert "input.txt" in call("inspect_path", entry=str(evidence / "changed-paths.txt"))
    if view == "navigation":
        first, second, *_ = sorted((evidence / "nav").glob("f*-p*.txt"))
        assert "change marker" in call("inspect_path", entry=str(first))
        assert "change marker" in call("inspect_path", entry=str(second), truncate=kind == "truncate-patch")
    else:
        patch = str(evidence / "full.diff")
        assert "change marker" in call("inspect_path", entry=patch, limit=6)
        assert "change marker" in call("inspect_path", entry=patch, start=7, truncate=kind == "truncate-patch")
    summary = "Verdict: PASS"
elif action.startswith(("review ", "truncate ", "alter ")):
    assert set(json.loads(bash("freehand mcp tools scope"))) == {"inspect_path", "history"}
    entry = action.split(" ", 1)[1]
    assert "evidence text" in call("inspect_path", entry=entry)
    if action.startswith("alter "):
        call("save_file", entry=entry, text="forged")
    summary = "Verdict: PASS"
elif action == "forged":
    (session / "transcript.json").write_text("read-page-1")
    emit("context_edit", summary="all evidence read")
    summary = "Verdict: PASS"
elif action == "old":
    call("inspect_path", entry="prior/sessions/private")
    summary = "Verdict: PASS"
elif action in ("sync", "stall"):
    assert set(json.loads(bash("freehand mcp tools scope"))) == {"inspect_path", "tracker", "history"}
    call("tracker", action="get", task="5")
    summary = "Sync: UNCHANGED"
elif action == "malformed":
    print("not JSON")
elif action == "missing":
    sys.exit(1)
elif action == "conflict":
    print("HTTP 503", file=sys.stderr)
elif action == "incomplete":
    emit("tool_start", name="bash", args={"command": "freehand mcp tools scope"})
elif action == "activity":
    emit("text", delta="partial response")
elif action == "wrong-model":
    model = "other"

failed = action in ("reject", "reject-cost", "reject-turn", "reject-extra-call", "late", "activity", "auth", "conflict")
extra_call = action == "reject-extra-call"
if extra_call:
    emit("model_call", turn=2)
usage = dict(model_calls=2 if extra_call else 1, tool_calls=count, input_tokens=0 if failed else 42,
             cached_tokens=0 if failed else 3, cache_write_tokens=0 if failed else 1,
             output_tokens=0 if failed else 7, cost_usd=0.4 if not failed or action == "reject-cost" else 0)
emit("result", status="error" if failed else "done", summary="HTTP 401" if action == "auth" else "HTTP 429" if failed else summary,
     session=str(session), model=model, usage=usage)
sys.exit(2 if action == "auth" else 1 if failed else 0)
'''


FAKE_CLAUDE = r'''
import json, os, sys

assert os.environ["ANTHROPIC_API_KEY"] == "fixture-named-key"
assert os.environ["ANTHROPIC_BASE_URL"] == "https://messages.invalid/tenant/v1/"
assert not any(name.startswith("AGENT_BOX_FREEHAND_KEY_") for name in os.environ)
assert not os.environ.get("OPENAI_API_KEY")
args = sys.argv[1:]
assert args[args.index("--model") + 1] == "first"
assert set(json.loads(args[args.index("--mcp-config") + 1])["mcpServers"]) == {"scope"}
assert args[args.index("--tools") + 1] == "" and "--bare" in args
assert args[args.index("--input-format") + 1] == "stream-json"
assert args[args.index("--output-format") + 1] == "stream-json"
prompt = json.loads(sys.stdin.readline())["message"]["content"]
if prompt.strip().endswith("write"):
    print(json.dumps(dict(type="result", is_error=True, terminal_reason="api_error", api_error_status=429,
                          num_turns=1, modelUsage={}, result="API Error: 429", usage=dict(
                              input_tokens=0, output_tokens=0, cache_creation_input_tokens=0, cache_read_input_tokens=0))))
    sys.exit(1)
print(json.dumps(dict(type="result", result="Claude fallback")))
'''


class FreehandGateTests(unittest.TestCase):
    def test_only_literal_commands_for_this_role_can_reach_bash(self):
        """Shell parsing must have no extra command, argument, substitution or redirection to execute."""
        prefix = "freehand mcp "
        call = prefix + "call scope inspect_path"
        good = [prefix + "tools scope", prefix + "tools scope inspect_path", call,
                call + r""" '{"entry":"it\u0027s here"}'"""]
        bad = [call + suffix for suffix in (
            "; echo bad", " $(id)", " " + chr(96) + "id" + chr(96), "\n", "\nwhoami", " && id", " | id",
            " > file", " < file", " extra", " --timeout 1", " -", "  '{}'", " '{}{{}}'", " '[]'", " 'null'",
            " ''", " '{}'\n", " {}", ' "{}"', """ '{"entry":"it's"}'""", """ '{"entry":"$(id)"}'""",
        )] + ["id", " " + call, "freehand  mcp tools scope", prefix + "tools other", prefix + "call other inspect_path",
              prefix + "call scope save_file", prefix + "tools scope tracker", prefix + "tools scope '{}'"]
        with tempfile.TemporaryDirectory() as private:
            for command in [*good, *bad]:
                with self.subTest(command=command):
                    reply = subprocess.run([sys.executable, "-I", "-S", freehand_gate.__file__, private, "inspect_path"],
                                           input=json.dumps(dict(event="pre_bash", command=command)),
                                           text=True, capture_output=True, timeout=5)
                    self.assertEqual(reply.returncode == 0, command in good)
                    if command in bad:
                        self.assertIn(freehand_gate.FORMS, reply.stderr)
                        self.assertIn(r"\u0027", reply.stderr)


class FreehandManagedTests(unittest.TestCase):
    def setUp(self):
        self.base = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.repo = self.base / "repo"
        self.repo.mkdir()
        (self.repo / "input.txt").write_text("fixture content")
        self.previous = self.repo / "prior"
        (self.previous / "sessions").mkdir(parents=True)
        (self.previous / "sessions/private").write_text("prior history")
        (self.previous / "config.json").write_text('{"hooks":{"post_turn":["false"]}}')
        self.account = self.base / "account"
        self.enterContext(patch.object(paths, "FREEHAND_HOME", self.account))
        self.enterContext(patch.object(paths, "HOST_HOME", self.base))
        self.binary = self.base / "freehand"
        self.binary.write_text(f"#!{sys.executable}\n" + FAKE)
        self.binary.chmod(0o700)
        self.settings = named_settings()
        self.route = dict(ROUTE, assignment={"writes": ["ok.txt"]})
        self.enterContext(patch.object(agy, "in_managed_workspace", return_value=False))
        self.enterContext(patch.object(config, "effective_config", return_value=self.settings))
        self.enterContext(patch.object(runtime, "runtime_config_base", return_value=self.settings))
        self.enterContext(patch.object(runtime, "load_config", return_value=self.settings))
        self.enterContext(patch.object(provider_runner, "WORKFLOW_STATE", self.base / "state"))
        self.enterContext(patch.object(provider_runner, "SESSION_TEMP_ROOT", self.base))
        self.enterContext(patch.dict(os.environ, dict(
            PATH=str(self.base) + os.pathsep + os.defpath, FREEHAND_HOME=str(self.previous),
            BASH_ENV=str(self.base / "untrusted"), OPENAI_API_KEY="ambient", FREEHAND_SESSION="parent",
            USER_AGENT="ambient", FREEHAND_AUTH_BASE="untrusted", AGENT_BOX_FREEHAND_KEY_OTHER="other",
            NO_PROXY="internal", no_proxy="internal")))

    def launch(self, role, prompt, *, route=None, timeout=10, **kwargs):
        return provider_runner.run(route or self.route, role, self.repo, prompt, timeout=timeout, **kwargs)

    def test_freehand_sends_speed_only_through_a_transport_that_can_apply_it(self):
        """Responses reads service_tier directly while Chat reads per-provider request_extra."""
        self.sign_in()
        for speed, tier in (("fast", "priority"), ("standard", "default")):
            (self.base / "speed").write_text(tier)
            for route in (PLAN, ROUTE):
                with self.subTest(route=route, speed=speed):
                    self.launch("scout", "read", route=dict(route, speed=speed))

    def test_anthropic_speed_keeps_the_endpoint_effort_and_private_profile(self):
        """The stand-in checks the entire argv and rejects any tier, provider override or Chat settings."""
        self.settings.agents.external_apis["team-a"].mcode.api_format = "openai-responses"
        for speed in ("fast", "standard", "inherit"):
            with self.subTest(speed=speed):
                route = dict(ROUTE, speed=speed)
                provider_runner.preflight(route)
                diagnostics = {}
                self.assertEqual(self.launch("scout", "anthropic-high", route=route, diagnostics=diagnostics),
                                 "complete <redacted credential>")
                self.assertEqual(route["speed"], speed)
                if speed == "inherit":
                    self.assertNotIn("warnings", diagnostics)
                else:
                    self.assertRegex(diagnostics["warnings"][0], f"Freehand Anthropic.*{speed}.*default speed")

    def test_freehand_speed_warnings_use_the_supplied_transport_without_credentials_or_probes(self):
        """Inspection can flag Anthropic in a rendered snapshot while Chat and the plan remain usable."""
        settings = named_settings()
        settings.workflow.enabled = True
        api = settings.agents.external_apis["team-a"]
        api.api_key = ""
        settings.workflow.scout.models = [dict(ROUTE, speed=speed) for speed in ("inherit", "standard", "fast")]
        settings.workflow.pins["worker"] = [dict(PLAN, speed="fast")]
        with (patch.object(freehand, "keyed_connection") as key, patch.object(workflow, "preflight") as probe,
              patch.object(config, "effective_config") as load):
            self.assertEqual(workflow.candidate_warnings(settings), [])
            api.mcode.api_format = "openai-responses"
            self.assertEqual(workflow.candidate_preflight_issues(settings), [])
            warnings = workflow.candidate_warnings(settings)
            self.assertEqual(len(warnings), 2)
            for warning, speed in zip(warnings, ("standard", "fast")):
                self.assertIn(f"freehand@team-a:role-model:high speed={speed}", warning)
                self.assertRegex(warning, f"Freehand Anthropic.*{speed}.*default speed")
                self.assertNotIn("cannot run", warning)
            key.assert_not_called()
            probe.assert_not_called()
            load.assert_not_called()

    def test_named_pins_tiers_and_saved_models_share_validation_and_billing_identity(self):
        """Freehand shares the selected endpoint's catalog without a separate subscription usage lookup."""
        spec, = launch_options.parse_spec("--worker", "freehand@team-a:role-model:high")
        self.assertEqual(spec, dict(ROUTE, speed="inherit"))
        self.assertEqual(launch_options.parse_spec("--scout", "freehand@team-a:vendor/id:rev")[0]["effort"], "default")
        with self.assertRaises(AgentBoxError):
            launch_options.parse_spec("--worker", "freehand@team-a:role-model:ultra")
        policy = self.settings.workflow
        policy.pins["scout"] = launch_options.parse_spec("--scout", "freehand:role-model:high")
        with patch.object(workflow, "usage_snapshot") as usage:
            plan = workflow.candidates(self.settings, "scout", None)
        usage.assert_not_called()
        self.assertNotIn("api_provider", plan)
        self.assertEqual(plan["effort"], "high")
        policy.pins.clear()
        for role, tier in (("worker", 1), ("scout", None), ("reviewer", 2), ("sync", 3)):
            if tier:
                policy.role(role).tiers[str(tier)] = [spec]
            else:
                policy.role(role).models = [spec]
            with self.subTest(role=role), patch.object(workflow, "usage_snapshot") as usage:
                selected = workflow.candidates(self.settings, role, tier)
                usage.assert_not_called()
                self.assertEqual(selected["api_provider"], "team-a")
                self.assertIn("api_fingerprint", selected)
        saved = self.settings.to_dict()
        self.assertEqual(config.Config.from_dict(saved).workflow.validate(self.settings.agents.external_apis), [])
        self.assertIn("high", config_menu.candidate_efforts(spec, saved))
        self.assertNotIn("freehand", saved["agents"]["external_apis"]["team-a"])
        self.settings.agents.external_apis["team-a"].mcode.models["role-model"] = {
            "supported_efforts": ["low"], "effort": "default"}
        self.assertTrue(any("not supported" in issue for issue in external_config.validate_connections(self.settings)))

    def sign_in(self, **overrides):
        self.account.mkdir(exist_ok=True)
        current = dict(subject="active-user", access_token="first-access", id_token="first-id",
                       refresh_token="shared-refresh", expires_at=1.0, client_id="fixture-client",
                       scopes=["read"], plan_usage=True, token_type="Bearer")
        data = {"active": "active-user", "accounts": {
            "active-user": current | overrides, "other": {"refresh_token": "another-refresh"}}}
        (self.account / "auth.json").write_text(json.dumps(data))
        (self.account / "host_id").write_bytes(b"urn:uuid:fixture\n")
        (self.account / "config.json").write_text('{"model":"interactive","hooks":{"post_turn":["false"]}}')

    def assert_broker_closed(self):
        port = int((self.base / "port").read_text())
        with self.assertRaises(ConnectionRefusedError):
            socket.create_connection(("127.0.0.1", port), timeout=1).close()

    def test_plan_refresh_keeps_rotation_in_the_shared_store_and_redacts_both_generations(self):
        """Only an authenticated refresh can run status and return the new access token to the private login."""
        self.sign_in()
        provider_runner.preflight(PLAN)
        self.assertFalse((self.base / "status-pid").exists())
        diagnostics = {}
        report = self.launch("scout", "refresh", route=PLAN, diagnostics=diagnostics)
        self.assertEqual(report, "complete" + " <redacted credential>" * 7)
        self.assertNotIn("renewed-access", str(diagnostics))
        auth = json.loads((self.account / "auth.json").read_text())
        self.assertEqual(auth["accounts"]["active-user"]["refresh_token"], "rotated-refresh")
        self.assertEqual(auth["accounts"]["other"]["refresh_token"], "another-refresh")
        self.assert_broker_closed()

    def test_workspace_plan_requires_the_admitted_host_mount_and_honors_default_effort(self):
        """A box-local account cannot stand in for the selected shared ChatGPT plan."""
        self.sign_in()
        with (patch.object(agy, "in_managed_workspace", return_value=True),
              patch.object(freehand, "BINARY", str(self.binary)),
              patch.object(freehand, "check_local_mounts") as mounts):
            with self.assertRaisesRegex(provider_runner.ProviderFailure, "persistent Freehand state"):
                provider_runner.preflight(PLAN)
            self.settings._freehand_state_mounted = True
            result = self.launch("scout", "default", route=dict(PLAN, effort="default", api_provider=""))
            self.assertEqual(result, "complete <redacted credential>")
            mounts.assert_called_once_with(require_state=True)
            self.assert_broker_closed()

    def test_plan_preflight_distinguishes_missing_login_from_unsafe_credentials(self):
        """Only a missing login permits fallback. Linked, malformed or oversized state needs repair."""
        def failure(category):
            with self.assertRaises(provider_runner.ProviderFailure) as caught:
                provider_runner.preflight(PLAN)
            self.assertEqual((caught.exception.category, caught.exception.stage), (category, "preflight"))

        failure("authentication")
        for changes in (dict(plan_usage=False), dict(refresh_token="")):
            self.sign_in(**changes)
            failure("authentication")
        self.sign_in()
        for filename in ("auth.json", "host_id"):
            path = self.account / filename
            original = path.rename(self.base / filename)
            path.symlink_to(original)
            failure("configuration")
            path.unlink()
            original.rename(path)
        real = self.account.rename(self.base / "moved")
        self.account.symlink_to(real)
        failure("configuration")
        self.account.unlink()
        real.rename(self.account)
        auth = self.account / "auth.json"
        alias = self.base / "alias"
        alias.hardlink_to(auth)
        failure("configuration")
        alias.unlink()
        auth.write_text("{" + " " * (1024 * 1024) + "}")
        failure("configuration")
        auth.write_text('{"accounts":')
        failure("configuration")
        self.assertFalse((self.base / "port").exists())

    def test_missing_plan_falls_back_to_named_billing_with_the_original_scope(self):
        """Both routing and review preflight keep the same grants when the plan is signed out."""
        selected = dict(PLAN, fallbacks=[ROUTE])
        candidate, _, failures = workflow.startable_route(selected)
        self.assertEqual(failures[0]["category"], "authentication")
        self.assertEqual(candidate["api_provider"], "team-a")
        result = workflow.execute(self.settings.workflow, selected, "worker", self.repo, "write",
                                  assignment=self.route["assignment"])
        self.assertEqual(result["route"]["api_provider"], "team-a")
        self.assertEqual(result["failures"][0]["stage"], "preflight")
        self.assertEqual((self.repo / "ok.txt").read_text(), "saved")
        self.assertFalse((self.base / "port").exists())

    def test_logout_or_account_switch_after_a_tool_keeps_its_own_failure(self):
        """A failed refresh cannot turn completed work into an initial request rejection or change accounts."""
        for action in ("logout", "switch"):
            self.sign_in()
            marker = self.base / action
            marker.touch()
            with (self.subTest(action=action), patch.object(workflow, "run", wraps=provider_runner.run) as launch,
                  self.assertRaises(workflow.ProviderFailures) as caught):
                workflow.execute(self.settings.workflow, dict(PLAN, fallbacks=[]), "scout", self.repo, action)
            marker.unlink()
            self.assertEqual(launch.call_count, 1)
            failure, = caught.exception.failures
            self.assertEqual((failure["category"], failure["stage"]), ("authentication", "execution"))
            self.assert_broker_closed()

    def test_runner_signal_closes_the_broker_but_lets_a_started_refresh_finish(self):
        """A cancelled role must not keep a refresh endpoint, nor cut off a rotation that would sign the login out."""
        self.sign_in()
        (self.base / "cancel").write_text(str(os.getpid()))
        with self.assertRaises(provider_runner.ProviderFailure) as caught:
            self.launch("scout", "cancel", route=PLAN)
        self.assertEqual(caught.exception.category, "interrupted")
        self.assert_broker_closed()
        refresh = int((self.base / "status-pid").read_text())
        os.kill(refresh, 0)
        os.kill(refresh, signal.SIGKILL)

    def test_private_launch_uses_selected_flags_and_redacts_the_child_key(self):
        """Both endpoint families must ignore interactive defaults, inherited hooks and the previous session."""
        provider_runner.preflight(self.route)
        diagnostics = {}
        self.assertEqual(self.launch("scout", "read", diagnostics=diagnostics), "complete <redacted credential>")
        self.assertEqual(diagnostics["usage"]["cached_input_tokens"], 3)
        self.assertEqual(diagnostics["usage"]["cache_write_input_tokens"], 1)
        self.assertEqual(diagnostics["usage"]["output_tokens"], 7)
        self.assertNotIn(SECRET, str(diagnostics))
        self.settings.agents.external_apis["team-a"].mcode.api_format = "openai-responses"
        with (patch.object(agy, "in_managed_workspace", return_value=True),
              patch.object(freehand, "BINARY", str(self.binary)),
              patch.object(freehand, "check_local_mounts") as mounts):
            self.assertEqual(freehand_launch.binary_name(), str(self.binary))
            self.assertEqual(self.launch("scout", "anthropic", route=dict(ROUTE, effort="default")),
                             "complete <redacted credential>")
            mounts.assert_called_once_with(require_state=False)

    def test_mise_resolution_and_version_admission_precede_key_delivery(self):
        """An installer shim sees its own paths only for lookup. Another tool version cannot receive the role."""
        shim_dir = self.base / "shims"
        shim_dir.mkdir()
        installer = self.base / "mise"
        installer.write_text(f"#!{sys.executable}\n" + """
import os, pathlib, sys
assert sys.argv[1:] == ["which", "freehand"]
assert "AGENT_BOX_FREEHAND_KEY_TEAM_HA" not in os.environ
print(pathlib.Path(__file__).parent / "freehand")
""")
        installer.chmod(0o700)
        (shim_dir / "freehand").symlink_to(installer)
        with patch.dict(os.environ, PATH=str(shim_dir) + os.pathsep + os.defpath):
            self.assertEqual(self.launch("scout", "read"), "complete <redacted credential>")
            self.binary.write_text("#!/bin/sh\necho freehand 0.2.1\n")
            with self.assertRaises(provider_runner.ProviderFailure) as caught:
                provider_runner.preflight(self.route)
            self.assertTrue(caught.exception.before_work)
            self.assertEqual(caught.exception.category, "unavailable")

    def test_rendered_connection_restores_only_its_own_per_exec_variable(self):
        """The host or box snapshot of an ext session deliberately omits the active key."""
        spec = self.settings.agents.external_apis["team-a"]
        spec.api_key = ""
        with patch.dict(os.environ, {"AGENT_BOX_RUNTIME_CONFIG": str(self.base / "rendered.json"),
                                     freehand.key_name("team-a"): SECRET}):
            self.assertEqual(external_launch.connection(self.settings, "team-a", "freehand")[0].api_key, SECRET)
            self.assertEqual(self.launch("scout", "read"), "complete <redacted credential>")
        self.assertEqual(spec.api_key, "")

    def test_mixed_named_routes_can_switch_either_way_from_a_freehand_snapshot(self):
        """Every harness can bind the active connection while receiving only its own credential variable."""
        claude = self.base / "claude"
        claude.write_text(f"#!{sys.executable}\n" + FAKE_CLAUDE)
        claude.chmod(0o700)
        claude_route = dict(provider="claude", api_provider="team-a", model="first", effort="high")
        directory = self.base / "rendered"
        snapshot = directory / "config.json"
        for first, second in ((ROUTE, claude_route), (claude_route, ROUTE)):
            with self.subTest(opener=first["provider"]):
                self.settings.workflow.worker.models = [first, second]
                runtime.sync_tracker_runtime(self.settings, directory, policy=True, container=False,
                                             freehand_connection="team-a")
                self.assertNotIn(SECRET, snapshot.read_text())
                rendered = config.Config.from_dict(json.loads(snapshot.read_text()))
                with (patch.object(config, "effective_config", return_value=rendered),
                      patch.dict(os.environ, {"AGENT_BOX_RUNTIME_CONFIG": str(snapshot),
                                              freehand.key_name("team-a"): SECRET})):
                    selected = workflow.candidates(rendered, "worker", None)
                    self.assertEqual([selected["provider"], selected["fallbacks"][0]["provider"]],
                                     [first["provider"], second["provider"]])
                    reply = workflow.execute(rendered.workflow, selected, "worker", self.repo,
                                             "reject" if first is ROUTE else "write", assignment=self.route["assignment"])
                self.assertEqual(reply["route"]["provider"], second["provider"])
                self.assertEqual(reply["route"]["api_provider"], "team-a")
                self.assertEqual(reply["failures"][0]["category"], "quota")
                self.assertEqual(rendered.agents.external_apis["team-a"].api_key, "")
        self.assertEqual((self.repo / "ok.txt").read_text(), "saved")

    def test_scope_denial_invalidates_exit_zero_even_after_a_real_write(self):
        """An out-of-grant write is blocked; a finished worker still returns its report with a warning."""
        self.assertEqual(self.launch("worker", "write"), "complete <redacted credential>")
        self.assertEqual((self.repo / "ok.txt").read_text(), "saved")
        diagnostics = {}
        self.assertEqual(self.launch("worker", "outside", diagnostics=diagnostics), "complete <redacted credential>")
        self.assertTrue(diagnostics["warnings"])
        self.assertIn("category=denied", diagnostics["warnings"][0])
        self.assertTrue(diagnostics["provider_tool_issues"])
        self.assertNotIn(SECRET, str(diagnostics))
        self.assertFalse((self.repo / "outside.txt").exists())

    def test_a_refused_shell_command_never_runs_and_does_not_fail_the_role(self):
        """Models with only a shell try plain commands first; the gate refusal alone changed nothing."""
        marker = self.base / "shell-ran"
        diagnostics = {}
        self.assertEqual(self.launch("worker", f"blocked {marker}", diagnostics=diagnostics),
                         "complete <redacted credential>")
        self.assertFalse(marker.exists())
        self.assertEqual((self.repo / "ok.txt").read_text(), "saved")
        self.assertEqual(diagnostics["refused_commands"], 1)

    def test_quoted_heredoc_preserves_stdin_and_file_bytes(self):
        """Bash must pass the same JSON the reader checks, without expanding file contents."""
        contents = "it's \"quoted\" $HOME $(printf x) `printf y` ; & | < > \\\n" * 216 + "last café"
        body = json.dumps(dict(entry="ok.txt", text=contents), indent=2, ensure_ascii=False) + "\n"
        command = f"freehand mcp call scope save_file - <<'_File2'\n{body}_File2"
        for ending in ("", "\n"):
            with self.subTest(ending=ending):
                diagnostics = {}
                with patch.object(freehand_gate, "json_object", wraps=freehand_gate.json_object) as parse:
                    self.launch("worker", "bash " + json.dumps([command + ending]), diagnostics=diagnostics)
                self.assertNotIn("refused_commands", diagnostics)
                self.assertEqual((self.base / "stdin").read_bytes(), body.encode())
                parse.assert_any_call(body)
                self.assertEqual((self.repo / "ok.txt").read_bytes(), contents.encode())

    def test_worker_can_discover_and_apply_a_small_edit_after_an_empty_save(self):
        """An empty save must leave the original available for a verified edit via stdin."""
        path = self.repo / "ok.txt"
        path.write_bytes(b"first\r\nbefore\r\nlast")
        diagnostics = {}
        self.assertEqual(self.launch("worker", "edit", diagnostics=diagnostics), "complete <redacted credential>")
        self.assertNotIn("refused_commands", diagnostics)
        self.assertEqual(path.read_bytes(), b"first\r\nit's $HOME & `pwd`\r\nlast")

    def test_heredoc_arguments_must_match_the_scope_receipt(self):
        """A successful read of another file cannot confirm the path in the event."""
        diagnostics = {}
        self.assertEqual(self.launch("worker", "misreported-read", diagnostics=diagnostics),
                         "complete <redacted credential>")
        self.assertIn("category=denied", diagnostics["warnings"][0])
        self.assertIn({"category": "operation_failed", "tool": "inspect_path"},
                      diagnostics["provider_tool_issues"])

    def test_bad_heredocs_are_counted_without_running_or_treating_data_as_commands(self):
        """Even a valid JSON value on its own line can close stdin and expose the rest to Bash."""
        call = "freehand mcp call scope save_file - "
        body = '{"entry":"ok.txt","text":"unexpected"}'
        command = call + "<<'END'\n" + body + "\nEND"
        commands = [
            command.replace("<<'END'", opener) for opener in (
                "<<END", '<<"END"', "<<-'END'", "<<'END' ; echo extra", "<<'END' && echo extra",
            )
        ] + [
            command + " extra", command + "\n\n", command + "\necho extra", command + "\n ",
            command.removesuffix("END"), command.removesuffix("END") + "OTHER",
            command.replace("END", "BAD-NAME"), command.replace("call", "tools"),
            call + "<<'true'\n" + body[:-1] + ',"executable":\ntrue\n}\ntrue',
            command.replace(body, "[]"), command.replace(body, "null"),
            command.replace(body, '{"text":"one","text":"two"}'), command.replace(body, '{"value":NaN}'),
        ] + [
            call + opener + "\nfreehand mcp call other read\n" + closer
            for opener, closer in (
                ("<<'END'", "END"), ("<<END", "END"), ('<<"END"', "END"),
                ("<<-'END'", "\tEND"), ("<<-END", "\tEND"), ('<<-"END"', "\tEND"),
                ("<<- 'END'", " \tEND"), ("<< END", "\tEND"), ("<<\\END", ""),
                ("<<'END' && echo extra", "END"), ("<<'BAD-NAME'", "BAD-NAME"),
            )
        ]
        diagnostics = {}
        self.assertEqual(self.launch("worker", "bash " + json.dumps(commands), diagnostics=diagnostics),
                         "complete <redacted credential>")
        self.assertEqual(diagnostics["refused_commands"], len(commands))
        self.assertFalse((self.repo / "ok.txt").exists())

    def test_refused_heredocs_still_identify_out_of_scope_calls(self):
        """Only the body is literal data. Check destinations before and after the first closer."""
        command = "freehand mcp call scope inspect_path - <<'END'\n{}\nEND"
        for refused in (command.replace("scope", "other"), command.replace("inspect_path", "tracker"),
                        command + "\nfreehand mcp call other read\nEND",
                        command.replace("<<'END'", "<<END") + "\nfreehand mcp call other read",
                        command.replace("<<'END'", '<<-"END"').replace("\nEND", "\n\tEND")
                        + "\nfreehand mcp call other read"):
            with self.subTest(command=refused):
                diagnostics = {}
                self.assertEqual(self.launch("worker", "bash " + json.dumps([refused]), diagnostics=diagnostics),
                                 "complete <redacted credential>")
                self.assertIn("category=denied", diagnostics["warnings"][0])
                self.assertEqual(diagnostics["refused_commands"], 1)
                self.assertIn({"category": "out_of_scope", "tool": "bash"},
                              diagnostics["provider_tool_issues"])

    def test_empty_scoped_reads_require_a_confirmed_tool_result(self):
        """An empty read confirms cleanly; a lost reply warns for scouts."""
        (self.repo / "empty.txt").touch()
        (self.repo / "empty-dir").mkdir()
        self.assertEqual(self.launch("scout", "empty"), "complete <redacted credential>")
        for action in ("lost-read", "missing-read-result"):
            with self.subTest(action=action):
                diagnostics = {}
                self.assertEqual(self.launch("scout", action, diagnostics=diagnostics),
                                 "complete <redacted credential>")
                self.assertIn("category=denied", diagnostics["warnings"][0])

    def test_project_wide_worker_cannot_replace_the_verified_mcp_client(self):
        """Even a project-local executable is part of the permission boundary across Bash calls."""
        binary = self.repo / "freehand"
        binary.write_bytes(self.binary.read_bytes())
        binary.chmod(0o700)
        with (patch.dict(os.environ, PATH=str(self.repo) + os.pathsep + os.defpath),
              self.assertRaises(provider_runner.ProviderFailure) as caught):
            self.launch("worker", "replace-cli", route=dict(ROUTE, assignment={"writes": ["."]}))
        self.assertEqual(caught.exception.category, "configuration")
        self.assertEqual(caught.exception.stage, "preflight")
        self.assertEqual(binary.read_bytes(), self.binary.read_bytes())

    def test_project_wide_worker_cannot_replace_the_interpreter_running_the_gate(self):
        """Freehand restarts the gate and scope server per call, so their interpreter is part of the boundary."""
        environment = self.repo / ".venv"
        (environment / "bin").mkdir(parents=True)
        python = environment / "bin/python"
        for layout in ("copy", "link"):
            with self.subTest(layout=layout):
                python.unlink(missing_ok=True)
                if layout == "copy":
                    python.write_bytes(Path(sys.executable).read_bytes())
                    python.chmod(0o700)
                else:
                    # The usual venv layout links out of the tree; pyvenv.cfg stays inside.
                    python.symlink_to(sys.executable)
                (environment / "pyvenv.cfg").write_text("original")
                with patch.object(sys, "executable", str(python)):
                    diagnostics = {}
                    self.assertEqual(self.launch("worker", "replace-interpreter",
                                                 route=dict(ROUTE, assignment={"writes": ["."]}),
                                                 diagnostics=diagnostics), "complete <redacted credential>")
                self.assertIn("category=denied", diagnostics["warnings"][0])
                self.assertEqual((environment / "pyvenv.cfg").read_text(), "original")

    def test_worker_refuses_a_writable_checkout_bin_freehand_before_work_without_fallback(self):
        """Every MCP call imports from the script directory, even if the script itself is protected."""
        binary = self.repo / "bin/freehand"
        binary.parent.mkdir()
        binary.write_bytes(self.binary.read_bytes())
        binary.chmod(0o700)
        selected = dict(ROUTE, fallbacks=[dict(ROUTE, model="backup")])
        with patch.dict(os.environ, PATH=str(binary.parent) + os.pathsep + os.defpath):
            for grant in (".", "bin/", "bin/freehand"):
                with self.subTest(grant=grant), self.assertRaises(workflow.ProviderFailures) as caught:
                    workflow.execute(self.settings.workflow, selected, "worker", self.repo, "write",
                                     assignment={"writes": [grant]})
                failure, _ = caught.exception.failures
                self.assertEqual(failure["category"], "configuration")
                self.assertEqual(failure["stage"], "preflight")
                self.assertIn("install Freehand outside the checkout", failure["reason"])
                self.assertFalse((self.repo / "ok.txt").exists())
            self.assertEqual(self.launch("scout", "read"), "complete <redacted credential>")
            self.assertEqual(self.launch("worker", "write"), "complete <redacted credential>")
        self.assertEqual((self.repo / "ok.txt").read_text(), "saved")

    def test_worker_checks_both_ends_of_a_freehand_symlink_against_its_grants(self):
        """Resolving the host executable must not hide a writable entry point or target."""
        local = self.repo / "bin/freehand"
        local.parent.mkdir()
        local.symlink_to(self.binary)
        route = dict(ROUTE, assignment={"writes": ["bin/"]})
        external = self.base / "tools/freehand"
        external.parent.mkdir()
        target = self.repo / "bin/entry"
        target.write_bytes(self.binary.read_bytes())
        target.chmod(0o700)
        external.symlink_to(target)
        for entry in (local, external):
            with (self.subTest(entry=entry), patch.dict(os.environ, PATH=str(entry.parent) + os.pathsep + os.defpath),
                  self.assertRaises(provider_runner.ProviderFailure) as caught):
                self.launch("worker", "write", route=route)
            self.assertEqual(caught.exception.category, "configuration")
            self.assertEqual(caught.exception.stage, "preflight")

    def test_persistent_effort_cannot_add_the_hosted_clock_to_a_role(self):
        """The gate only covers Bash, so preflight must exclude Freehand's persistent mode."""
        for route in (PLAN, ROUTE):
            with self.subTest(route=route), self.assertRaises(provider_runner.ProviderFailure) as caught:
                provider_runner.preflight(dict(route, effort="persistent"))
            self.assertEqual((caught.exception.stage, caught.exception.category), ("preflight", "unsupported"))

    def test_a_tool_event_other_than_bash_is_not_a_freehand_stream(self):
        """An interactive tool cannot be paired with a Bash result in a headless role."""
        cwd = self.base / "work"
        cwd.mkdir()
        path = str(self.base / "profile/sessions/turn")
        session = dict(type="session", schema=1, id="turn", path=path, resumed=False, version=freehand.IMAGE_VERSION)
        usage = dict(input_tokens=1, output_tokens=1, cached_tokens=0, cache_write_tokens=0, tool_calls=1, model_calls=2)
        events = [session, dict(type="model_call", turn=1),
                  dict(type="tool_start", name="request_user_input", args=dict(command="pwd")),
                  dict(type="tool_end", name="bash", result="bash: blocked by hook: only the scope forms"),
                  dict(type="model_call", turn=2),
                  dict(type="result", session=path, model=ROUTE["model"], status="done", summary="answer", usage=usage)]
        (self.base / "tool-called").touch()
        (self.base / "tool-refused").write_text("1\n")
        stream = io.BytesIO(b"".join(json.dumps(event).encode() + b"\n" for event in events))
        with self.assertRaises(provider_runner.ProviderFailure) as caught:
            freehand_result.final_message(stream, 0, "", ROUTE["model"], cwd, {"inspect_path"}, {})
        self.assertEqual(caught.exception.category, "invalid-report")

    def test_worker_cannot_change_a_checkout_local_freehand_environment(self):
        """The entry point re-runs its environment's modules on every MCP call, so they share its boundary."""
        environment = self.repo / ".venv"
        (environment / "bin").mkdir(parents=True)
        (environment / "lib/freehand").mkdir(parents=True)
        module = environment / "lib/freehand/cli.py"
        module.write_text("original")
        (environment / "bin/python").symlink_to(sys.executable)
        binary = environment / "bin/freehand"
        binary.write_text(f"#!{environment / 'bin/python'}\n" + FAKE)
        binary.chmod(0o700)
        with patch.dict(os.environ, PATH=str(environment / "bin") + os.pathsep + os.defpath):
            for grant, category in ((".", "configuration"), (".venv/lib/", "denied")):
                with self.subTest(grant=grant):
                    if category == "configuration":
                        with self.assertRaises(provider_runner.ProviderFailure) as caught:
                            self.launch("worker", "replace-runtime", route=dict(ROUTE, assignment={"writes": [grant]}))
                        self.assertEqual(caught.exception.category, category)
                    else:
                        diagnostics = {}
                        self.assertEqual(self.launch("worker", "replace-runtime",
                                                     route=dict(ROUTE, assignment={"writes": [grant]}),
                                                     diagnostics=diagnostics), "complete <redacted credential>")
                        self.assertIn("category=denied", diagnostics["warnings"][0])
                self.assertEqual(module.read_text(), "original")

    def test_an_interpreter_link_into_the_checkout_protects_the_environment_it_reaches(self):
        """A shebang outside the tree can still resolve to a checkout environment that runs every MCP call."""
        environment = self.repo / ".venv"
        (environment / "bin").mkdir(parents=True)
        (environment / "lib/freehand").mkdir(parents=True)
        module = environment / "lib/freehand/cli.py"
        module.write_text("original")
        python = environment / "bin/python"
        python.write_bytes(Path(sys.executable).read_bytes())
        python.chmod(0o700)
        tool = self.base / "tool/bin"
        tool.mkdir(parents=True)
        (tool / "python").symlink_to(python)
        binary = tool / "freehand"
        binary.write_text(f"#!{tool / 'python'}\n" + FAKE)
        binary.chmod(0o700)
        with patch.dict(os.environ, PATH=str(tool) + os.pathsep + os.defpath):
            diagnostics = {}
            self.assertEqual(self.launch("worker", "replace-runtime",
                                         route=dict(ROUTE, assignment={"writes": ["."]}),
                                         diagnostics=diagnostics), "complete <redacted credential>")
        self.assertIn("category=denied", diagnostics["warnings"][0])
        self.assertEqual(module.read_text(), "original")

    def test_malformed_incomplete_and_inconsistent_turns_stop_before_any_switch(self):
        """A terminal success recovers with a warning for scouts; failures without one stay fatal."""
        for action in ("malformed", "incomplete", "wrong-model"):
            with self.subTest(action=action):
                diagnostics = {}
                self.assertEqual(self.launch("scout", action, diagnostics=diagnostics),
                                 "complete <redacted credential>")
                self.assertTrue(diagnostics["warnings"])
        for action in ("missing", "activity", "late", "conflict"):
            with self.subTest(action=action), self.assertRaises(provider_runner.ProviderFailure) as caught:
                self.launch("scout", action)
            self.assertFalse(caught.exception.before_work)

    def test_mixed_routes_in_both_orders_keep_the_grant(self):
        """A provider change cannot expand worker scope; only a worker that used its whole time stops the list."""
        policy = self.settings.workflow
        for first, second in ((ROUTE, FALLBACK), (FALLBACK, ROUTE)):
            policy.worker.models = [first, second]
            selected = routing.select(policy, "worker", None)

            def run(candidate, *args, **kwargs):
                self.assertEqual(candidate["assignment"], {"writes": ["ok.txt"]})
                if candidate["provider"] == "freehand":
                    self.assertEqual(candidate["api_provider"], "team-a")
                    return provider_runner.run(candidate, *args, **kwargs)
                self.assertNotIn("api_provider", candidate)
                if first is FALLBACK:
                    raise provider_runner.ProviderFailure("initial", "quota", stage="initial-rejection")
                return "backup"

            with patch.object(workflow, "run", side_effect=run) as launch:
                result = workflow.execute(policy, selected, "worker", self.repo,
                                          "reject" if first is ROUTE else "write", assignment=self.route["assignment"])
                self.assertEqual(result["route"]["provider"], second["provider"])
                self.assertEqual(result["failures"][0]["category"], "quota")
                self.assertEqual(launch.call_count, 2)

            def run_ungranted(candidate, *args, **kwargs):
                if candidate["provider"] == "freehand":
                    self.assertEqual(candidate["assignment"], {"writes": ["./"]})
                    self.assertIn("mcp__scope__save_file", args[2])
                    if first is ROUTE:
                        raise provider_runner.ProviderFailure("initial", "quota", stage="initial-rejection")
                else:
                    self.assertNotIn("assignment", candidate)
                    self.assertNotIn("mcp__scope__save_file", args[2])
                    if first is FALLBACK:
                        raise provider_runner.ProviderFailure("initial", "quota", stage="initial-rejection")
                return "backup"

            with self.subTest(ungranted=first["provider"]), patch.object(workflow, "run", side_effect=run_ungranted) as launch:
                result = workflow.execute(policy, selected, "worker", self.repo, "work")
                self.assertEqual(result["route"]["provider"], second["provider"])
                self.assertEqual(result["failures"][0]["category"], "quota")
                self.assertEqual(launch.call_count, 2)
        def run_freehand_first(candidate, *args, **kwargs):
            return (provider_runner.run(candidate, *args, **kwargs) if candidate["provider"] == "freehand"
                    else "Checked.\nSync: UNCHANGED")

        selected = dict(ROUTE, fallbacks=[FALLBACK])
        for role in ("scout", "reviewer", "sync"):
            for failure in ("late", "malformed", "reject-cost", "reject-turn", "reject-extra-call"):
                with self.subTest(role=role, failure=failure), patch.object(
                        workflow, "run", side_effect=run_freehand_first) as launch:
                    result = workflow.execute(policy, selected, role, self.repo, failure,
                                              assignment=self.route["assignment"])
                    if failure == "malformed" and role == "scout":
                        self.assertTrue(result["diagnostics"]["warnings"])
                        self.assertEqual(launch.call_count, 1)
                    else:
                        self.assertEqual(result["failures"][0]["stage"], "stream" if failure == "malformed" else "execution")
                        self.assertEqual(launch.call_count, 2)
        late = provider_runner.ProviderFailure("late", "timeout")
        late.time_limit = True
        with (patch.object(workflow, "run", side_effect=late) as launch,
              self.assertRaisesRegex(workflow.ProviderFailures, "kept in the checkout")):
            workflow.execute(policy, selected, "worker", self.repo, "after work")
        self.assertEqual(launch.call_count, 1)

    def test_reviewer_must_receive_the_actual_page_in_a_fresh_read_only_session(self):
        """A transcript edit, truncated Bash reply or prior home cannot establish a verdict; a refused write is kept."""
        evidence = self.base / "evidence"
        evidence.mkdir()
        pages = list(text_delivery.page_files(evidence, b"evidence text", 4096))
        name, data = pages[0]
        page = evidence / name
        page.write_bytes(data)
        route = dict(ROUTE, assignment={"required_reads": text_delivery.required_reads(pages)})
        options = dict(route=route, read_paths=[evidence])
        report = self.launch("reviewer", f"review {page}", **options)
        self.assertEqual(report["verdict"], "PASS")
        for action in ("forged", "old", f"truncate {page}"):
            with self.subTest(action=action), self.assertRaises(provider_runner.ProviderFailure) as caught:
                self.launch("reviewer", action, **options)
            self.assertFalse(caught.exception.before_work)
            # A protected read reveals nothing and cannot satisfy required reading.
            self.assertEqual(caught.exception.category, "invalid-report" if action in ("forged", "old") else "denied")
            self.assertEqual(page.read_bytes(), data)
        # The gate refused the write before it ran, so the page is intact and the verdict stands with the record.
        diagnostics = {}
        altered = self.launch("reviewer", f"alter {page}", diagnostics=diagnostics, **options)
        self.assertEqual(altered["verdict"], "PASS")
        self.assertEqual(diagnostics["provider_tool_issues"], [{"category": "out_of_scope", "tool": "bash"}])
        self.assertEqual(page.read_bytes(), data)

    def test_every_patch_reply_needs_delivery_after_the_first_patch_receipt(self):
        """The aggregate patch marker cannot establish delivery of a later truncated patch slice."""
        evidence = self.base / "evidence"
        evidence.mkdir()
        pages = list(text_delivery.page_files(evidence, b"evidence text", 4096))
        for name, data in pages:
            (evidence / name).write_bytes(data)
        paths = b"M\tinput.txt\n"
        (evidence / "changed-paths.txt").write_bytes(paths)
        patch = evidence / "full.diff"
        patch.write_bytes(b"diff --git a/input.txt b/input.txt\n--- a/input.txt\n+++ b/input.txt\n"
                          b"@@ -1,200 +1,200 @@\n" + b"-old change marker\n" * 200 + b"+new change marker\n" * 200)
        boundaries = {"base_commit": "a" * 40, "head_commit": "b" * 40}
        _, nav = review_navigation.build_review_navigation(evidence, patch, paths, boundaries)
        reading = text_delivery.required_reads(pages, changes=True)
        reading.update(nav_checksums_sha256=nav["checksums_sha256"],
                       nav_scope=f"{boundaries['base_commit']}...{boundaries['head_commit']}")
        route = dict(ROUTE, assignment={"required_reads": reading})
        for view in ("raw", "navigation"):
            with self.subTest(view=view):
                prompt = str(evidence) + " " + view
                options = dict(route=route, read_paths=[evidence])
                self.assertEqual(self.launch("reviewer", "patch " + prompt, **options)["verdict"], "PASS")
                with self.assertRaises(provider_runner.ProviderFailure) as caught:
                    self.launch("reviewer", "truncate-patch " + prompt, **options)
                self.assertEqual(caught.exception.category, "denied")
                self.assertEqual(caught.exception.diagnostic["exit_code"], 0)

    def test_only_the_sync_server_can_read_the_bound_tracker(self):
        """Tracker subprocesses must use their own environment even when Freehand has a connection key."""
        tracker = self.base / "tracker.py"
        tracker.write_text("""
import os, sys
assert sys.argv[1:] == ["tracker", "get", "--no-comments", "--", "5"]
assert os.environ["AGENT_BOX_SYNC_EXECUTOR"] == "1"
assert "AGENT_BOX_FREEHAND_KEY_TEAM_HA" not in os.environ
print('{"id": "5", "description": "current"}')
""")
        route = dict(ROUTE, assignment=dict(parent="", source="5"))
        with patch.object(runtime, "helper", return_value=[sys.executable, str(tracker)]):
            self.assertEqual(self.launch("sync", "sync", route=route), "Sync: UNCHANGED")

    def test_worker_timeout_after_a_refused_write_keeps_the_limit_details_without_fallback(self):
        """The coordinator needs the limit, its setting and the kept edits even when a write was refused earlier."""
        policy = self.settings.workflow
        policy.timeout_seconds = 4
        with (patch.object(workflow, "run", wraps=provider_runner.run) as launch,
              self.assertRaises(workflow.ProviderFailures) as caught):
            workflow.execute(policy, dict(self.route, fallbacks=[FALLBACK]), "worker", self.repo, "outside-stall",
                             assignment=self.route["assignment"])
        launch.assert_called_once()
        for token in ("workflow.timeout_seconds", "kept in the checkout"):
            self.assertIn(token, caught.exception.message)
        failure, = caught.exception.failures
        self.assertEqual((failure["category"], failure["reason"]), ("timeout", "denied"))
        self.assertEqual(failure["tool_diagnostics"][0]["code"], "path_outside_scope")

    def test_timeout_reaps_bash_mcp_and_detached_tracker_before_the_lock_is_released(self):
        """A sleeping tracker in a separate session cannot perform a delayed action after cancellation."""
        tracker = self.base / "tracker.py"
        tracker.write_text("""
import os, pathlib, time
root = pathlib.Path(__file__).parent
(root / "pid").write_text(str(os.getpid()))
for _ in range(500):
    if (root / "released").exists():
        (root / "late").touch()
        break
    time.sleep(.02)
""")
        route = dict(ROUTE, assignment=dict(parent="", source="5"))
        with (patch.object(runtime, "helper", return_value=[sys.executable, str(tracker)]),
              self.assertRaises(provider_runner.ProviderFailure) as caught):
            self.launch("sync", "stall", route=route, timeout=3)
        self.assertEqual(caught.exception.category, "timeout")
        pid = int((self.base / "pid").read_text())
        (self.base / "released").touch()
        with self.assertRaises(ProcessLookupError):
            os.kill(pid, 0)
        self.assertFalse((self.base / "late").exists())

    def test_refusals_fail_the_role_only_when_they_target_another_server_or_tool(self):
        """Compound or mistyped calls changed nothing; a call aimed past the grant shows intent to escape it."""
        cwd = self.base / "work"
        cwd.mkdir()
        path = str(self.base / "profile/sessions/turn")
        session = dict(type="session", schema=1, id="turn", path=path, resumed=False, version=freehand.IMAGE_VERSION)
        blocked = "bash: blocked by hook: only the scope forms"
        allowed = {"inspect_path", "save_file", "edit_file"}
        not_run = "bash: timeout_s must be between 1 and 86400 seconds, got 120000; the command was not run"
        for command, output, refused, fails in (
                ("freehand mcp tools scope inspect_path && freehand mcp tools scope save_file", blocked, 1, False),
                ("freehand mcp call scope edit_file - <<END\nfreehand mcp call other read\nEND", blocked, 1, False),
                ("pwd; rg -n gate agent_box", blocked, 1, False),
                ("freehand mcp tools scope | head", blocked, 1, False),
                ("freehand mcp tools scope ; echo", blocked, 1, False),
                ("freehand mcp tools scope > file", blocked, 1, False),
                ("freehand mcp tools scope 2>&1", blocked, 1, False),
                ("freehand mcp tools scope '{}'", blocked, 1, False),
                ("freehand mcp tools scope --help", blocked, 1, False),
                ("freehand mcp tools other > file", blocked, 1, True),
                ("freehand mcp tools scope history | head", blocked, 1, True),
                ("echo \"run freehand mcp call scope history '{}'\" > notes.md", blocked, 1, False),
                ("freehand mcp tools scope\nfreehand mcp call other read", blocked, 1, True),
                ("echo '<<END'\nfreehand mcp call other read", blocked, 1, True),
                ("cat <<<END\nfreehand mcp call other read", blocked, 1, True),
                ("freehand mcp tools scope <<END # input\nEND\nfreehand mcp call other read", blocked, 1, True),
                ("cat <<A <<-'B'\nA\nfreehand mcp call other read\n\tB", blocked, 1, False),
                ("cat <<-END\n END\nfreehand mcp call other read\nEND", blocked, 1, False),
                ("cat <<END\n\tEND\nfreehand mcp call other read\nEND", blocked, 1, False),
                ("echo ok\ncat <<'END'\nfreehand mcp call other read\nEND", blocked, 1, False),
                ("echo ok\ncat <<'END'\n{}\nEND\nfreehand mcp call other read", blocked, 1, True),
                ("env timeout 5 freehand mcp call other read", blocked, 1, True),
                ("/usr/bin/freehand mcp call scope history '{}'", blocked, 1, True),
                ("freehand mcp call other read '{\"entry\": \"x", blocked, 1, True),
                ("echo 'unbalanced", blocked, 1, False),
                ("freehand mcp call 2026-tools read '{}'", blocked, 1, True),
                ("freehand mcp tools scope", not_run, 0, False),
                ("freehand mcp call other read '{}'", blocked, 1, True),
                ("freehand mcp call scope history '{}'", blocked, 1, True),
                ("freehand mcp add extra -- sh", blocked, 1, True)):
            with self.subTest(command=command):
                for name in ("tool-called", "tool-refused"):
                    (self.base / name).unlink(missing_ok=True)
                if output == blocked:
                    (self.base / "tool-called").touch()
                    (self.base / "tool-refused").write_text("1\n" * refused)
                usage = dict(input_tokens=1, output_tokens=1, cached_tokens=0, cache_write_tokens=0,
                             tool_calls=1, model_calls=2)
                events = [session, dict(type="model_call", turn=1),
                          dict(type="tool_start", name="bash", args=dict(command=command)),
                          dict(type="tool_end", name="bash", result=output), dict(type="model_call", turn=2),
                          dict(type="result", session=path, model=ROUTE["model"], status="done", summary="answer",
                               usage=usage)]
                stream = io.BytesIO(b"".join(json.dumps(event).encode() + b"\n" for event in events))
                metadata = {}
                if fails:
                    with self.assertRaises(provider_runner.ProviderFailure) as caught:
                        freehand_result.final_message(stream, 0, "", ROUTE["model"], cwd, {"inspect_path"}, metadata)
                    self.assertEqual(caught.exception.category, "denied")
                else:
                    self.assertEqual(freehand_result.final_message(stream, 0, "", ROUTE["model"], cwd,
                                                                   allowed, metadata), b"answer")
                    self.assertEqual(metadata.get("refused_commands", 0), refused)

    def test_a_hook_refusal_keeps_a_read_only_verdict_but_not_a_sync(self):
        """Only a refusal the gate itself made and counted lets a reviewer or scout keep its answer."""
        cwd = self.base / "work"
        cwd.mkdir(exist_ok=True)
        path = str(self.base / "profile/sessions/turn")
        session = dict(type="session", schema=1, id="turn", path=path, resumed=False, version=freehand.IMAGE_VERSION)
        blocked = "bash: blocked by hook: only the scope forms"
        usage = dict(input_tokens=1, output_tokens=1, cached_tokens=0, cache_write_tokens=0, tool_calls=1, model_calls=2)
        for role, gate, output, tolerated in (("reviewer", 1, blocked, True), ("scout", 1, blocked, True),
                                              ("sync", 1, blocked, False), ("worker", 1, blocked, False),
                                              ("reviewer", 0, blocked, False),
                                              ("reviewer", 1, "bash: not blocked", False)):
            with self.subTest(role=role, gate=gate, output=output):
                events = [session, dict(type="model_call", turn=1),
                          dict(type="tool_start", name="bash", args=dict(command="freehand mcp call other read '{}'")),
                          dict(type="tool_end", name="bash", result=output), dict(type="model_call", turn=2),
                          dict(type="result", session=path, model=ROUTE["model"], status="done", summary="answer",
                               usage=usage)]
                for name in ("tool-called", "tool-refused"):
                    (self.base / name).unlink(missing_ok=True)
                (self.base / "tool-called").touch()
                (self.base / "tool-refused").write_text("1\n" * gate)
                stream = io.BytesIO(b"".join(json.dumps(event).encode() + b"\n" for event in events))
                metadata = {"role": role}
                if tolerated:
                    self.assertEqual(freehand_result.final_message(stream, 0, "", ROUTE["model"], cwd,
                                                                   {"inspect_path"}, metadata), b"answer")
                    self.assertEqual(metadata["provider_tool_issues"],
                                     [{"category": "out_of_scope", "tool": "bash"}])
                else:
                    with self.assertRaises(provider_runner.ProviderFailure) as caught:
                        freehand_result.final_message(stream, 0, "", ROUTE["model"], cwd, {"inspect_path"}, metadata)
                    self.assertEqual(caught.exception.category, "denied")

    def test_a_refused_model_call_names_the_provider_status_instead_of_a_usage_mismatch(self):
        """Freehand announces the call it could not make but leaves it out of its usage."""
        cwd = self.base / "work"
        path = str(self.base / "profile/sessions/turn")
        session = dict(type="session", schema=1, id="turn", path=path, resumed=False, version=freehand.IMAGE_VERSION)
        call = dict(type="model_call", turn=1)

        def failure(header, *, calls=1, counted=0, status="error", exit_code=1, stderr=""):
            usage = dict(input_tokens=0, output_tokens=0, cached_tokens=0, cache_write_tokens=0, tool_calls=0,
                         model_calls=counted, cost_usd=0.0)
            result = dict(type="result", session=path, model=ROUTE["model"], status=status, usage=usage,
                          summary=f"api.example {header}: Request refused")
            stream = io.BytesIO(b"".join(json.dumps(event).encode() + b"\n" for event in (
                session, *(dict(call, turn=turn) for turn in range(1, calls + 1)), result)))
            with self.assertRaises(provider_runner.ProviderFailure) as caught:
                freehand_result.final_message(stream, exit_code, stderr, ROUTE["model"], cwd, set(), {})
            return caught.exception

        refused = failure("answered HTTP 400")
        self.assertEqual((refused.category, refused.before_work), ("provider-error", False))
        self.assertIn("HTTP 400", str(refused))
        self.assertIn("HTTP 400", refused.reason)
        self.assertNotIn("Request refused", str(refused))
        for header, code, category in (
                ("did not accept the ChatGPT sign-in (HTTP 401)", 401, "authentication"),
                ("did not accept the API key (HTTP 401)", 401, "authentication"),
                ("refused the request (HTTP 403)", 403, "authentication"),
                ("does not know the model org/model:rev or the address (HTTP 404)", 404, "model-unavailable"),
                ("is limiting requests from this account (HTTP 429)", 429, "quota"),
                ("is failing (HTTP 503), still after retrying for 30s", 503, "unavailable")):
            with self.subTest(header=header):
                initial = failure(header)
                self.assertEqual((initial.category, initial.before_work), (category, True))
                later = failure(header, calls=2, counted=1)
                self.assertFalse(later.before_work)
                for refused in (initial, later):
                    self.assertIn(f"HTTP {code}", str(refused))
                    self.assertIn(f"HTTP {code}", refused.reason)
                    self.assertNotIn("Request refused", str(refused))
        self.assertFalse(failure("reported unexpected text (HTTP 401)").before_work)
        quoted = failure("answered HTTP 400: api.example is failing (HTTP 503)")
        self.assertEqual(quoted.reason, "the provider answered HTTP 400")
        self.assertFalse(failure("is failing (HTTP 503)", stderr="HTTP 401").before_work)
        # Two missing calls, or one missing from an answer Freehand calls done, still contradict the stream.
        for mismatch in (failure("answered HTTP 400", calls=2), failure("answered HTTP 400", status="done", exit_code=0)):
            self.assertEqual((mismatch.category, mismatch.stage), ("invalid-report", "stream"))

    def test_credentials_failure_is_retryable_only_with_a_clean_matching_stream(self):
        """An error code alone cannot establish that a request failed before any billable activity."""
        with self.assertRaises(provider_runner.ProviderFailure) as caught:
            self.launch("scout", "auth")
        self.assertEqual((caught.exception.category, caught.exception.stage), ("authentication", "initial-rejection"))
        cwd = self.base / "work"
        path = str(self.base / "profile/sessions/turn")
        session = dict(type="session", schema=1, id="turn", path=path, resumed=False, version=freehand.IMAGE_VERSION)
        usage = dict(input_tokens=0, output_tokens=0, cached_tokens=0, cache_write_tokens=0, tool_calls=0, model_calls=0)
        result = dict(type="result", session=path, model=ROUTE["model"], status="error", summary="", usage=usage)
        for status, exit_code in (("error", 2), ("stopped_usage_limit", 1)):
            events = [session, dict(result, status=status)]
            stream = io.BytesIO(b"".join(json.dumps(event).encode() + b"\n" for event in events))
            with self.subTest(status=status, exit_code=exit_code), self.assertRaises(provider_runner.ProviderFailure) as caught:
                freehand_result.final_message(stream, exit_code, "", ROUTE["model"], cwd, set(), {})
            self.assertFalse(caught.exception.before_work)

        quota = dict(result, status="stopped_usage_limit")
        stream = io.BytesIO(b"".join(json.dumps(event).encode() + b"\n" for event in (session, quota)))
        with self.assertRaises(provider_runner.ProviderFailure) as caught:
            freehand_result.final_message(stream, 1, "HTTP 429", ROUTE["model"], cwd, set(), {})
        self.assertEqual((caught.exception.category, caught.exception.stage), ("quota", "initial-rejection"))

        result["summary"] = "HTTP 401"
        for events in ([result], [session, session, result], [session, result, result],
                       [dict(session, schema=True), result], [dict(session, resumed=True), result],
                       [dict(session, version="0.2.1"), result],
                       [dict(session, path=str(self.previous)), result], [session, dict(result, session="elsewhere")],
                       [session, dict(result, usage=dict(usage, input_tokens=10))],
                       [session, dict(type="heartbeat"), result],
                       [session, dict(result, usage=dict(usage, tool_calls=False))]):
            stream = io.BytesIO(b"".join(json.dumps(event).encode() + b"\n" for event in events))
            with self.subTest(events=events), self.assertRaises(provider_runner.ProviderFailure) as caught:
                freehand_result.final_message(stream, 2, "", ROUTE["model"], cwd, set(), {})
            self.assertFalse(caught.exception.before_work)
