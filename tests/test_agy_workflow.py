import fcntl
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from agent_box import agy, agy_launch, agy_result, external_launch, paths, provider_runner, workflow
from agent_box.config import Config
from agent_box.routing import select
from test_external_config import agy_config


USAGE = dict(input_tokens=0, output_tokens=0, thinking_tokens=0, cache_read_tokens=0, total_tokens=0)
ROUTE = dict(provider="agy", model="gemini-4-neon-low", effort="default")


def events(*, model=ROUTE["model"], steps=(), result=None):
    frames = [dict(event="init", conversation_id="turn", init=dict(model=model, cwd="/private/work", agent="scope")),
              dict(event="step_update", step_update=dict(conversation_id="turn", step_type="user_input", state="DONE"))]
    frames.extend(dict(event="step_update", step_update=dict(conversation_id="turn", **step)) for step in steps)
    frames.append(dict(event="result", result=dict(result or {}, conversation_id="turn")))
    return io.BytesIO("".join(json.dumps(frame) + "\n" for frame in frames).encode())


class AntigravityResultTests(unittest.TestCase):
    def test_only_one_bound_terminal_reply_can_establish_success(self):
        """A wrong-model, plain or repeated answer cannot attest to the assigned turn."""
        valid = dict(status="SUCCESS", response="Final\n", num_turns=1,
                     usage=USAGE | dict(thinking_tokens=7, cache_read_tokens=2, auth_token="secret"))
        steps = [dict(step_type="agent_response", state="DONE", step_index=1, text_delta="Final\n")]
        meta = {}
        self.assertEqual(agy_result.final_message(events(steps=steps, result=valid), 0, "", ROUTE["model"],
                                                  "/private/work", set(), meta), b"Final\n")
        self.assertEqual(meta["usage"]["reasoning_output_tokens"], 7)
        self.assertEqual(meta["usage"]["cached_input_tokens"], 2)
        self.assertNotIn("auth_token", meta["usage"])
        replayed = events(steps=steps, result=valid).getvalue()
        for stream in (events(model="another-model", steps=steps, result=valid), io.BytesIO(b"Final\n"),
                       io.BytesIO(replayed + replayed.splitlines()[-1] + b"\n")):
            with self.assertRaises(provider_runner.ProviderFailure) as failure:
                agy_result.final_message(stream, 0, "", ROUTE["model"], "/private/work", set(), {})
            self.assertFalse(failure.exception.before_work)

    def test_only_a_clean_early_error_can_precede_a_completed_success(self):
        """A recovered error step and informational steps allow completion; unrecovered or tool errors fail."""
        early_error = dict(step_type="error_message", step_index=1, state="DONE", duration_seconds=0)
        active = dict(step_type="agent_response", step_index=2, state="ACTIVE", text_delta="OK")
        done = dict(active, state="DONE", text_delta="\n", usage=USAGE | {"output_tokens": 1})
        tool = dict(step_type="tool", step_index=3, state="ACTIVE", tool_name="call_mcp_tool",
                    tool_info=dict(name="call_mcp_tool", parameters=dict(ServerName="scope", ToolName="read_file",
                                                                          Arguments={})))
        tool_done = dict(tool, state="DONE")
        terminal = dict(status="SUCCESS", response="OK\n", num_turns=1, usage=done["usage"])

        def read(steps, result=terminal, exit_code=0):
            return agy_result.final_message(events(steps=steps, result=result), exit_code, "", ROUTE["model"],
                                            "/private/work", {"read_file"}, {})

        for label, steps in (
            ("early error", [early_error, active, done]),
            ("usage before recovery", [dict(early_error, usage=done["usage"]), active, done]),
            ("partial text before recovery", [dict(early_error, text_delta="partial"), active, done]),
            ("error after response activity", [active, early_error, done]),
            ("error after tool activity", [tool, tool_done, early_error, active, done]),
            ("error step without a final state", [dict(early_error, state="ERROR"), active, done]),
            ("unknown informational step", [dict(step_type="system_message", state="DONE", step_index=1),
                                            dict(step_type="future_info", state="DONE"), active, done]),
        ):
            with self.subTest(recovered=label):
                self.assertEqual(read(steps), b"OK\n")
        for label, steps in (
            ("no response", [early_error]),
            ("error after last response", [active, done, early_error]),
            ("open error after last response", [active, done, dict(early_error, state="ACTIVE")]),
            ("incomplete response", [early_error, active]),
            ("wrong completion index", [early_error, active, dict(done, step_index=3)]),
            ("response error", [early_error, dict(active, state="ERROR"), done]),
            ("unfinished tool", [early_error, tool, done]),
            ("failed tool", [early_error, dict(tool, state="ERROR"), done]),
            ("child", [early_error, dict(tool, step_type="subagent"), done]),
            ("unknown step with tool_name", [dict(step_type="future_tool", state="DONE", tool_name="x"), active, done]),
            ("unknown step with tool_info", [dict(step_type="future_tool", state="DONE", tool_info={}), active, done]),
        ):
            with self.subTest(label=label), self.assertRaises(provider_runner.ProviderFailure) as failure:
                read(steps)
            self.assertFalse(failure.exception.before_work)
        with self.assertRaises(provider_runner.ProviderFailure) as failure:
            read([early_error, active, done], dict(terminal, status="ERROR"), exit_code=1)
        self.assertFalse(failure.exception.before_work)

    def test_refused_scoped_read_keeps_a_complete_response(self):
        """A completed read refusal has no effects, and the CLI can still finish its turn."""
        params = dict(ServerName="scope", ToolName="inspect_path", Arguments={"entry": "private"})
        info = dict(name="call_mcp_tool", parameters=params)
        start = dict(step_type="tool", state="ACTIVE", step_index=1, tool_name="call_mcp_tool", tool_info=info)
        answer = dict(step_type="agent_response", state="DONE", step_index=2)
        terminal = dict(status="SUCCESS", response="Report", num_turns=1, usage=USAGE)
        metadata = {}
        data = events(steps=[start, dict(start, state="ERROR"), answer], result=terminal)
        self.assertEqual(agy_result.final_message(data, 0, "", ROUTE["model"], "/private/work",
                                                  {"inspect_path"}, metadata), b"Report")
        self.assertEqual(metadata["provider_tool_issues"], [{"category": "operation_failed", "tool": "inspect_path"}])

    def test_tracker_failure_and_unfinished_tracker_step_keep_safe_evidence(self):
        """Terminal success can coexist with a failed allowed MCP operation."""
        params = dict(ServerName="scope", ToolName="tracker", Arguments={"task": "private-test-id"})
        info = dict(name="call_mcp_tool", parameters=params)
        start = dict(step_type="tool", state="ACTIVE", step_index=1, tool_name="call_mcp_tool", tool_info=info)
        answer = dict(step_type="agent_response", state="DONE", step_index=2)
        terminal = dict(status="SUCCESS", response="Sync: UPDATED", num_turns=1, usage=USAGE)
        for tail, category in (([], "operation_incomplete"),
                               ([dict(start, state="ERROR")], "operation_failed"),
                               ([dict(start, state="DONE", tool_info=dict(info, output={"isError": True}))],
                                "operation_failed")):
            with self.subTest(category=category):
                metadata, reports = {}, []
                stream = events(steps=[start, *tail, answer], result=terminal)
                with self.assertRaises(provider_runner.ProviderFailure):
                    agy_result.final_message(stream, 0, "", ROUTE["model"], "/private/work", {"tracker"},
                                             metadata, on_denied_report=reports.append)
                self.assertEqual(metadata["provider_tool_issues"], [{"category": category, "tool": "tracker"}])
                self.assertEqual(reports, ["Sync: UPDATED"])
                self.assertNotIn("private-test-id", repr(metadata))

    def test_out_of_role_tool_steps_keep_only_short_tool_identifiers(self):
        """A denied MCP or native call identifies the tool without storing its parameters."""
        terminal = dict(status="SUCCESS", response="Sync: UNCHANGED", num_turns=1, usage=USAGE)
        for wrapper, name, expected in (
                ("call_mcp_tool", "missing.tool", {"tool": "missing.tool"}),
                ("call_mcp_tool", "hidden\nargument", {}),
                ("call_mcp_tool", "x" * 65, {}),
                ("run_command", None, {"tool": "run_command"})):
            with self.subTest(wrapper=wrapper, name=name):
                params = dict(ServerName="scope", ToolName=name, Arguments={"task": "private tracker contents"})
                step = dict(step_type="tool", state="ERROR", step_index=1, tool_name=wrapper,
                            tool_info=dict(name=wrapper, parameters=params))
                metadata = {}
                with self.assertRaises(provider_runner.ProviderFailure) as caught:
                    agy_result.final_message(events(steps=[step], result=terminal), 0, "", ROUTE["model"],
                                             "/private/work", {"tracker"}, metadata)
                self.assertEqual(caught.exception.category, "denied")
                self.assertEqual(metadata["provider_tool_issues"], [{"category": "out_of_scope", **expected}])
                self.assertNotIn("private tracker contents", repr(metadata))

    def test_a_refused_tool_does_not_discard_a_read_only_answer(self):
        """A reviewer may try a tool it lacks. Only a completed or open call can have had effects."""
        terminal = dict(status="SUCCESS", response="Verdict: PASS", num_turns=1, usage=USAGE)
        answer = dict(step_type="agent_response", state="DONE", step_index=2)
        start = dict(step_type="tool", state="ACTIVE", step_index=1, tool_name="view_file",
                     tool_info=dict(name="view_file", parameters={"path": "private"}))
        malformed = dict(start, tool_name="call_mcp_tool", tool_info=dict(name="call_mcp_tool", parameters="private"))
        for role, steps, accepted in (("reviewer", [start, dict(start, state="ERROR")], True),
                                      ("scout", [dict(start, state="ERROR")], True),
                                      ("reviewer", [malformed, dict(malformed, state="ERROR")], True),
                                      ("reviewer", [start, dict(start, state="DONE")], False),
                                      ("reviewer", [start], False),
                                      # A refusal must not close or replace another call that is still open.
                                      ("reviewer", [start, dict(start, tool_name="run_command", state="ERROR")], False),
                                      ("reviewer", [start, dict(start, tool_name="run_command"), dict(start, state="ERROR")], False),
                                      ("reviewer", [dict(start, step_type="subagent", state="ERROR")], False),
                                      ("sync", [start, dict(start, state="ERROR")], False)):
            with self.subTest(role=role, steps=[step["state"] for step in steps], accepted=accepted):
                metadata = {"role": role}
                def read():
                    return agy_result.final_message(events(steps=[*steps, answer], result=terminal), 0, "", ROUTE["model"],
                                                    "/private/work", {"inspect_path"}, metadata)
                if accepted:
                    self.assertEqual(read(), b"Verdict: PASS")
                else:
                    with self.assertRaises(provider_runner.ProviderFailure):
                        read()
                self.assertEqual(metadata["provider_tool_issues"][0],
                                 {"category": "out_of_scope", "tool": steps[0]["tool_name"]})

    def test_terminal_denials_keep_only_bounded_tool_identifiers(self):
        """A terminal refusal identifies the attempted tool without exposing its arguments."""
        names = ["mcp__scope__tracker", "inspect_path", "save_file", "private-tool", "unsafe\nname"]
        denials = [dict(tool_name=name, tool_input={"task": "private tracker contents"}) for name in names]
        denials += [denials[0]] * (20 - len(denials)) + [{"tool_name": "ignored-tool"}]
        terminal = dict(status="SUCCESS", response="Sync: UNCHANGED", num_turns=1, usage=USAGE,
                        permission_denials=denials)
        answer = dict(step_type="agent_response", state="DONE", step_index=1)
        metadata = {}
        self.assertEqual(agy_result.final_message(events(steps=[answer], result=terminal), 0, "", ROUTE["model"],
                                                  "/private/work", {"inspect_path", "tracker"}, metadata),
                         b"Sync: UNCHANGED")
        self.assertEqual(metadata["provider_tool_issues"], [
            {"category": "permission_denied", "tool": "tracker"},
            {"category": "permission_denied", "tool": "inspect_path"},
            {"category": "out_of_scope", "tool": "save_file"},
            {"category": "out_of_scope", "tool": "private-tool"},
            {"category": "out_of_scope"},
        ])
        self.assertNotIn("private tracker contents", repr(metadata))

    def test_json_envelope_reads_structured_output_and_rejects_errors(self):
        """JSON support preserves generated data and still honors the terminal status."""
        report = dict(status="SUCCESS", response="", structured_output={"result": "value"}, num_turns=1)
        self.assertEqual(json.loads(provider_runner.parse_result("agy", 0, json.dumps(report), "")),
                         {"result": "value"})
        with self.assertRaises(provider_runner.ProviderFailure):
            provider_runner.parse_result("agy", 0, json.dumps(dict(report, status="ERROR")), "")
        denied = dict(report, permission_denials=[{"tool_name": "mcp__scope__inspect_path"}])
        metadata = {}
        self.assertEqual(json.loads(provider_runner.parse_result("agy", 0, json.dumps(denied), "", metadata=metadata)),
                         {"result": "value"})
        self.assertEqual(metadata["provider_tool_issues"], [{"category": "permission_denied", "tool": "inspect_path"}])

    def test_only_matching_first_request_rejections_can_retry(self):
        """Code and status alone cannot authorize a retry after output or tool activity."""
        for code, status, category in ((401, "UNAUTHENTICATED", "authentication"), (404, "NOT_FOUND", "model-unavailable"),
                                       (429, "RESOURCE_EXHAUSTED", "quota"), (500, "INTERNAL", "unavailable"),
                                       (500, "UNAVAILABLE", "provider-error"), (502, "BAD_GATEWAY", "provider-error"),
                                       (504, "DEADLINE_EXCEEDED", "provider-error"), (503, "UNAVAILABLE", "unavailable"),
                                       (503, "INTERNAL", "provider-error")):
            detail = f"agent executor error: generating and executing: Error {code}, Message: Test, Status: {status}, Details: []"
            result = dict(status="ERROR", response="", error=detail, num_turns=1, usage=USAGE, finished_reason="error")
            diagnostic = "AGY_ERROR: " + json.dumps(dict(error_code=code, status=status, code_kind="http", short_error=detail))
            first_error = dict(state="DONE", step_type="error_message", step_index=1)
            for label, step, stderr, expected in (
                ("matched", first_error, diagnostic, category != "provider-error"),
                ("missing", first_error, "", False),
                ("wrong message", first_error, diagnostic.replace("Test", "Other"), False),
                ("wrong status", first_error, diagnostic.replace(f'"status": "{status}"', '"status": "OTHER"'), False),
                ("duplicate", first_error, f"{diagnostic}\n{diagnostic}", False),
                ("partial output", dict(first_error, text_delta="partial"), diagnostic, False),
                ("reported usage", dict(first_error, usage=USAGE | {"output_tokens": 1}), diagnostic, False),
            ):
                with self.subTest(code=code, status=status, evidence=label), self.assertRaises(provider_runner.ProviderFailure) as failure:
                    agy_result.final_message(events(steps=[step], result=result), 3, stderr, ROUTE["model"],
                                             "/private/work", set(), {})
                self.assertEqual(failure.exception.before_work, expected)
                if label == "matched":
                    self.assertEqual(failure.exception.category, category)

    def test_an_exhausted_subscription_window_is_a_quota_failure_at_any_point(self):
        """The CLI words this refusal differently; as provider-error it hid the reset and stopped fallback."""
        error = ("Individual quota reached. Please upgrade your subscription to increase your limits. "
                 "Resets in 1h55m46s.")
        diagnostic = "error: " + error + "\nAGY_ERROR: " + json.dumps(dict(
            short_error=f"RESOURCE_EXHAUSTED (code 429): {error}", status="RESOURCE_EXHAUSTED", error_code=429,
            code_kind="http", retryable=True, error_id="fixture"))
        first_error = dict(state="DONE", step_type="error_message", step_index=1)
        used = USAGE | {"output_tokens": 1}
        for label, turns, usage, stderr, category, before_work in (
                ("before work", 1, USAGE, diagnostic, "quota", True),
                ("after activity", 1, used, diagnostic, "quota", False),
                ("later turn", 3, used, diagnostic, "quota", False),
                ("no evidence", 1, USAGE, "", "provider-error", False),
                ("other text", 1, USAGE, diagnostic.replace("(code 429): Individual", "(code 429): Other"),
                 "provider-error", False)):
            result = dict(status="ERROR", response="", error=error, num_turns=turns, usage=usage, finished_reason="error")
            with self.subTest(label), self.assertRaises(provider_runner.ProviderFailure) as failure:
                agy_result.final_message(events(steps=[first_error], result=result), 3, stderr, ROUTE["model"],
                                         "/private/work", set(), {})
            self.assertEqual((failure.exception.category, failure.exception.before_work), (category, before_work))

    def test_an_unknown_event_rules_out_a_pre_work_restart(self):
        """A stream the parser cannot fully read proves the CLI ran, so no restart skips the dirty-tree check."""
        detail = ("agent executor error: generating and executing: Error 429, Message: Test, "
                  "Status: RESOURCE_EXHAUSTED, Details: []")
        result = dict(status="ERROR", response="", error=detail, num_turns=1, usage=USAGE, finished_reason="error")
        diagnostic = "AGY_ERROR: " + json.dumps(dict(error_code=429, status="RESOURCE_EXHAUSTED", code_kind="http",
                                                       short_error=detail))
        first_error = dict(state="DONE", step_type="error_message", step_index=1)
        unknown_step = dict(step_type="future_info", state="DONE", step_index=2)
        unknown_event = json.dumps(dict(event="telemetry", payload="ignored")).encode() + b"\n"
        clean = events(steps=[first_error], result=result).getvalue().splitlines(keepends=True)
        with self.assertRaises(provider_runner.ProviderFailure) as failure:
            agy_result.final_message(io.BytesIO(b"".join(clean)), 3, diagnostic, ROUTE["model"], "/private/work",
                                     set(), {})
        self.assertEqual((failure.exception.category, failure.exception.before_work), ("quota", True))
        for label, data in (("unknown step after the error",
                             events(steps=[first_error, unknown_step], result=result).getvalue()),
                            ("unknown step before the error",
                             events(steps=[unknown_step, first_error], result=result).getvalue()),
                            ("unknown event", b"".join([*clean[:2], unknown_event, *clean[2:]])),
                            ("unknown event after the result", b"".join([*clean, unknown_event]))):
            with self.subTest(label=label), self.assertRaises(provider_runner.ProviderFailure) as failure:
                agy_result.final_message(io.BytesIO(data), 3, diagnostic, ROUTE["model"], "/private/work", set(), {})
            self.assertEqual((failure.exception.category, failure.exception.before_work), ("quota", False))

    def test_reviewer_outage_after_activity_keeps_its_category_without_a_restart(self):
        """A read-only reviewer can fall back on a late outage; only a proven first rejection restarts."""
        detail = "agent executor error: generating and executing: Error 504, Message: Test, Status: DEADLINE_EXCEEDED, Details: []"
        result = dict(status="ERROR", response="", error=detail, num_turns=3, usage=USAGE, finished_reason="error")
        for role, category in (("reviewer", "unavailable"), ("worker", "provider-error")):
            with self.subTest(role=role), self.assertRaises(provider_runner.ProviderFailure) as failure:
                agy_result.final_message(events(result=result), 1, "", ROUTE["model"], "/private/work", set(),
                                         {"role": role})
            self.assertEqual((failure.exception.category, failure.exception.before_work), (category, False))

    def test_local_model_and_effort_rejections_require_zero_usage(self):
        """CLI selection failures carry no conversation, tool call or model request."""
        for detail, category in (
            ("model unknown is not recognized as a known model or custom model in settings", "model-unavailable"),
            ("--model gemini-4-neon-low conflicts with --effort=high", "unsupported"),
            ("--effort=high is not supported for model gemini-fixture", "unsupported"),
        ):
            result = dict(conversation_id="", status="ERROR", response="", num_turns=0, usage=USAGE,
                          finished_reason="error", error=f"invalid model selection (--model \"id\" --effort \"high\"): {detail}")
            for total in (0, 1):
                stream = io.BytesIO(json.dumps(dict(event="result", result=dict(result, usage=USAGE | {
                    "total_tokens": total,
                }))).encode())
                with self.assertRaises(provider_runner.ProviderFailure) as failure:
                    agy_result.final_message(stream, 1, "", ROUTE["model"], "/private/work", set(), {})
                self.assertEqual((failure.exception.category, failure.exception.before_work), (category, total == 0))

    def test_system_message_steps_without_tool_metadata_are_ignored(self):
        """PreInvocation hooks emit informational system_message steps; ones carrying tool fields still fail."""
        system = dict(step_type="system_message", step_index=1, state="DONE", text_delta="notice")
        answer = dict(step_type="agent_response", step_index=2, state="DONE")
        stream = events(steps=[system, answer], result=dict(status="SUCCESS", response="done", num_turns=1))
        self.assertEqual(agy_result.final_message(stream, 0, "", ROUTE["model"], "/private/work", set(), {}), b"done")
        for extra in ({"tool_name": "call_mcp_tool"}, {"tool_info": {}}):
            with self.subTest(extra=extra):
                bad = events(steps=[dict(system, **extra), answer],
                             result=dict(status="SUCCESS", response="done", num_turns=1))
                with self.assertRaisesRegex(provider_runner.ProviderFailure, "unrecognized Antigravity step"):
                    agy_result.final_message(bad, 0, "", ROUTE["model"], "/private/work", set(), {})


FAKE_AGY = r'''
import json, os, pathlib, stat, subprocess, sys, time

if sys.argv[1:] == ["--version"]:
    print("1.5.30")
    sys.exit()
home = pathlib.Path(os.environ["HOME"])
assert pathlib.Path.cwd() == home / "work"
profile = home / ".gemini"
native = profile / "antigravity-cli"
settings = json.loads((native / "settings.json").read_text())
assert settings["permissions"]["allow"] == ["mcp(scope/*)"]
assert "command(*)" in settings["permissions"]["deny"]
assert not {"GOOGLE_API_KEY", "GOOGLE_APPLICATION_CREDENTIALS", "ANTHROPIC_API_KEY", "UNRELATED_SETTING",
            "ANTIGRAVITY_CONVERSATION_ID", "DBUS_SESSION_BUS_ADDRESS"} & os.environ.keys()
model = "gemini-4-neon-low"
expected_key = "fixture-gemini-key"
if settings.get("customModelsConfig"):
    model = "agent-box-external"
    expected_key = "private-agy-key"
    assert settings["customModelsConfig"] == {"customModels": {
        model: {"modelName": "gemini-api://actor", "label": model},
    }}
    assert os.environ["GOOGLE_GEMINI_BASE_URL"] == "https://api.example/gateway"
    assert os.environ["AGY_CLI_FORCE_FILE_TOKEN_STORAGE"] == "1"
    assert not list(native.glob("*oauth*"))
    assert sys.argv[10:] == ["--effort", "low"]
    assert expected_key not in str(sys.argv) and expected_key not in str(settings)
else:
    assert "GOOGLE_GEMINI_BASE_URL" not in os.environ
if sys.argv[1:] == ["login", "--status"]:
    assert "GEMINI_API_KEY" not in os.environ and "modelProvider" not in settings
    token = native / "antigravity-oauth-token"
    assert token.read_text() == "fixture-oauth-token"
    assert stat.S_IMODE(token.stat().st_mode) == 0o600
    token.write_text("refreshed-disposable-copy")
    sys.exit()
assert sys.argv[1:10] == ["--input-format", "stream-json", "--output-format", "stream-json",
                         "--disable-slash-commands", "--model", model, "--agent", "scope"]
assert sys.argv[10:] in ([], ["--effort", "low"])
if settings.get("modelProvider") == "gemini":
    assert os.environ["GEMINI_API_KEY"] == expected_key
lines = sys.stdin.readlines()
assert len(lines) == 1
request, = map(json.loads, lines)
assert request["event"] == "user"
action = request["message"]["content"].splitlines()[-1]
if action == "transport":
    assert os.environ["SSL_CERT_FILE"].endswith("/trust/workflow.pem")
    assert os.environ["NODE_EXTRA_CA_CERTS"].endswith("/trust/node.pem")
    assert os.environ["HTTPS_PROXY"] == "http://agent.example:3128"
def emit(event, payload, **fields):
    print(json.dumps(dict({event: payload}, event=event, **fields)), flush=True)
def step(kind, state, index=2, **fields):
    emit("step_update", dict(conversation_id="test", step_type=kind, state=state, step_index=index, **fields))
started_model = "actor" if action == "wrong-alias" else model
emit("init", dict(model=started_model, cwd=os.getcwd(), agent="scope", tools=["run_command"]), conversation_id="test")
step("user_input", "DONE", index=0)
if action in ("allowed", "outside", "outside-read"):
    scope = json.loads((profile/"config/mcp_config.json").read_text())["mcpServers"]["scope"]
    instructions = (profile/"config/agents/scope.md").read_text()
    assert "excludeDefaultComponents: true" in instructions
    assert ("edit_file: " in instructions) == (action != "outside-read")
    if action == "outside-read":
        name, args = "inspect_path", dict(entry="/agent-box-unassigned.txt")
    else:
        name = "save_file"
        args = dict(entry="allowed.txt" if action == "allowed" else "../outside.txt", text="written")
    info = dict(name="call_mcp_tool", parameters=dict(ServerName="scope", ToolName=name, Arguments=args))
    step("tool", "ACTIVE", tool_name="call_mcp_tool", tool_info=info)
    query = dict(jsonrpc="2.0", id=1, method="tools/call", params=dict(name=name, arguments=args))
    completed = subprocess.run([scope["command"], *scope["args"]], input=json.dumps(query) + "\n",
                               text=True, capture_output=True, check=True)
    refused = json.loads(completed.stdout)["result"].get("isError", False)
    assert refused is (action == "outside")
    step("tool", "DONE", tool_name="call_mcp_tool", tool_info=info)
elif action == "child":
    step("subagent", "ERROR", tool_name="invoke_subagent")
elif action in ("rejected", "internal-error", "unavailable", "unavailable-after-tool", "print-timeout", "resumed", "timeout"):
    step("error_message", "DONE", index=1)
    if action == "timeout":
        time.sleep(30)
    if action != "resumed":
        code, status = {"rejected": (429, "RESOURCE_EXHAUSTED"), "internal-error": (500, "INTERNAL")}.get(
            action, (503, "UNAVAILABLE"))
        error = f"agent executor error: generating and executing: Error {code}, Message: Test, Status: {status}, Details: []"
        if action == "unavailable-after-tool":
            info = dict(name="call_mcp_tool", parameters=dict(ServerName="scope", ToolName="inspect_path", Arguments={}))
            for state in ("ACTIVE", "DONE"):
                step("tool", state, tool_name="call_mcp_tool", tool_info=info)
        print("AGY_ERROR: " + json.dumps(dict(error_code=code, code_kind="http", status=status, short_error=error)),
              file=sys.stderr)
        usage = dict(input_tokens=0, output_tokens=0, thinking_tokens=0, cache_read_tokens=0, total_tokens=0)
        emit("result", dict(conversation_id="test", status="ERROR", response="", error=error,
                            finished_reason="print_timeout" if action == "print-timeout" else "error",
                            num_turns=1, usage=usage))
        sys.exit(3 if action == "internal-error" else 1)
    step("agent_response", "ACTIVE")
output = "final " + os.environ.get("GEMINI_API_KEY", "")
step("agent_response", "DONE", text_delta=output)
emit("result", dict(conversation_id="test", status="SUCCESS", response=output, num_turns=1))
'''


class AntigravityManagedTests(unittest.TestCase):
    def setUp(self):
        self.base = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.repo = self.base / "repo"
        self.repo.mkdir()
        self.native = self.base / ".gemini"
        self.settings = paths.agy_settings_path(self.native)
        self.settings.parent.mkdir(parents=True)
        self.settings.write_text(json.dumps({"modelProvider": "gemini", "customModelsConfig": {"customModels": {
            "fixture": {"modelName": "gemini-api://actor", "label": "fixture"},
        }}}))
        binary = self.base / "agy"
        binary.write_text(f"#!{sys.executable}\n" + FAKE_AGY)
        binary.chmod(0o700)
        self.enterContext(patch.object(paths, "CONTAINER_AGY_ROOT", self.native))
        self.enterContext(patch.object(agy, "in_managed_workspace", return_value=False))
        self.enterContext(patch.dict(os.environ, dict(
            PATH=str(self.base) + os.pathsep + os.defpath, GEMINI_API_KEY="fixture-gemini-key",
            GOOGLE_API_KEY="other-key", GOOGLE_GEMINI_BASE_URL="https://example.invalid",
            GOOGLE_APPLICATION_CREDENTIALS="/fixture/adc.json",
            ANTHROPIC_API_KEY="other-provider-key", ANTIGRAVITY_CONVERSATION_ID="parent",
            DBUS_SESSION_BUS_ADDRESS="fixture-session")))
        self.route = dict(ROUTE, assignment={"writes": ["allowed.txt"]})

    def test_named_agy_uses_private_billing_and_rejects_a_wrong_result_alias(self):
        """The named route never opens native billing and only accepts its configured CLI alias."""
        config = agy_config()
        self.settings.write_text(json.dumps({"modelProvider": "unsupported-live-profile", "customModelsConfig": {
            "customModels": {"actor": {"modelName": "gemini-api://native-actor", "label": "Native actor"}},
        }}))
        token = paths.agy_oauth_paths(self.native)[0]
        token.write_text("native-oauth-token")
        route = dict(self.route, model="actor", api_provider="lab")
        diagnostics = {}
        with patch("agent_box.config.effective_config", return_value=config):
            provider_runner.preflight(route)
            self.assertEqual(provider_runner.run(route, "scout", self.repo, "named", timeout=10,
                                                 diagnostics=diagnostics), "final <redacted credential>")
            for action, category in (("wrong-alias", "invalid-report"), ("child", "denied")):
                with self.subTest(action=action, role="scout"):
                    scout_diag = {}
                    self.assertEqual(provider_runner.run(route, "scout", self.repo, action, timeout=10,
                                                         diagnostics=scout_diag), "final <redacted credential>")
                    self.assertIn(f"category={category}", scout_diag["warnings"][0])
                with self.subTest(action=action, role="reviewer"), self.assertRaises(provider_runner.ProviderFailure) as failure:
                    provider_runner.run(
                        dict(route, assignment={"required_reads": {"pages": [], "changes": False}}),
                        "reviewer", self.repo, action, timeout=10)
                self.assertEqual(failure.exception.category, category)
                self.assertFalse(failure.exception.before_work)
        self.assertEqual(token.read_text(), "native-oauth-token")
        self.assertIn("unsupported-live-profile", self.settings.read_text())
        self.assertNotIn("private-agy-key", json.dumps(diagnostics))

    def test_native_alias_refuses_managed_launch_before_a_model_request(self):
        """Manual selections, including built-in-looking IDs, are checked against the pinned billing read."""
        for alias in ("fixture", ROUTE["model"]):
            self.settings.write_text(json.dumps({"modelProvider": "gemini", "customModelsConfig": {"customModels": {
                alias: {"modelName": "gemini-api://actor", "label": "fixture"},
            }}}))
            with (self.subTest(alias=alias), patch.object(agy_launch, "_read_file", wraps=agy_launch._read_file) as read,
                  self.assertRaisesRegex(provider_runner.ProviderFailure, "named agy@NAME route") as failure):
                provider_runner.run(dict(self.route, model=alias), "scout", self.repo, "no prompt", timeout=10)
            self.assertEqual(read.call_count, 1)
            self.assertEqual((failure.exception.category, failure.exception.stage), ("unsupported", "preflight"))
            self.assertIsNone(failure.exception.diagnostic["exit_code"])

    def test_scout_keeps_its_report_after_a_refused_outside_read(self):
        """The scoped agent can finish without disclosing the unassigned path in its diagnostics."""
        diagnostics = {}
        report = provider_runner.run(ROUTE, "scout", self.repo, "outside-read", diagnostics=diagnostics, timeout=10)
        self.assertEqual(report, "final <redacted credential>")
        self.assertEqual(diagnostics["tool_diagnostics"], [
            {"tool": "inspect_path", "code": "path_outside_scope", "path": "outside the checkout"}])

    def test_scope_server_shares_exclusive_worker_lock_and_enforces_paths(self):
        """The private CLI may write its grant through MCP while an out-of-scope write invalidates the answer."""
        with (self.base / "writer-lock").open("w") as lock:
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
            options = dict(timeout=10, work_fds=(lock.fileno(),))
            self.assertEqual(provider_runner.run(self.route, "worker", self.repo, "Glück\nallowed", **options),
                             "final <redacted credential>")
            self.assertEqual((self.repo / "allowed.txt").read_text(), "written")
            outside_diag = {}
            self.assertEqual(provider_runner.run(self.route, "worker", self.repo, "outside",
                                                 diagnostics=outside_diag, **options), "final <redacted credential>")
            self.assertIn("category=denied", outside_diag["warnings"][0])
            self.assertFalse((self.base / "outside.txt").exists())

    def test_child_denial_and_timeout_cannot_fall_back(self):
        """Exit zero after a child dispatch warns for scouts and rejects strict roles; timeout fails."""
        scout_diag = {}
        self.assertEqual(provider_runner.run(self.route, "scout", self.repo, "child", timeout=0.5,
                                             diagnostics=scout_diag), "final <redacted credential>")
        self.assertIn("category=denied", scout_diag["warnings"][0])
        with self.assertRaises(provider_runner.ProviderFailure) as failure:
            provider_runner.run(self.route, "scout", self.repo, "timeout", timeout=0.5)
        self.assertEqual((failure.exception.category, failure.exception.before_work), ("timeout", False))

    def test_only_confirmed_initial_http_rejections_switch_providers(self):
        """An internal retry, tool activity or a timeout cannot authorize fallback."""
        config = Config().workflow
        config.scout.models = [ROUTE, dict(provider="codex", model="gpt-5.5", effort="default")]
        selected = select(config, "scout", None)
        for prompt, category, outcome in (
            ("rejected", "quota", "fallback"), ("internal-error", "unavailable", "fallback"),
            ("unavailable", "unavailable", "fallback"), ("resumed", None, "success"),
            ("unavailable-after-tool", "unavailable", "failure"), ("print-timeout", "timeout", "failure"),
            ("timeout", "timeout", "failure"),
        ):
            with self.subTest(prompt=prompt):
                providers = ["agy", "codex"] if outcome == "fallback" else ["agy"]

                def run(route, *args, **kwargs):
                    if route["provider"] == "agy":
                        kwargs["timeout"] = 0.5 if prompt == "timeout" else 10
                        return provider_runner.run(route, *args, **kwargs)
                    return "fallback"

                with patch.object(workflow, "run", side_effect=run) as launch:
                    if outcome == "failure":
                        with self.assertRaises(workflow.ProviderFailures) as failure:
                            workflow.execute(config, selected, "scout", self.repo, prompt)
                        self.assertEqual(failure.exception.failures[0]["category"], category)
                        self.assertEqual(failure.exception.failures[0]["stage"], "execution")
                    else:
                        reply = workflow.execute(config, selected, "scout", self.repo, prompt)
                        self.assertEqual(reply["route"]["provider"], providers[-1])
                        self.assertEqual([record["category"] for record in reply["failures"]],
                                         [category] if category else [])
                self.assertEqual([call.args[0]["provider"] for call in launch.call_args_list], providers)
                self.assertTrue(all(call.args[0]["scope_required"] for call in launch.call_args_list))

    def test_missing_gemini_key_cannot_select_the_oauth_account(self):
        """Explicit Gemini billing must fail before the prompt without its own key."""
        with patch.dict(os.environ, {"GEMINI_API_KEY": ""}), self.assertRaises(provider_runner.ProviderFailure) as failure:
            provider_runner.run(self.route, "scout", self.repo, "no prompt", timeout=10)
        self.assertEqual((failure.exception.category, failure.exception.before_work), ("authentication", True))

    def test_unsupported_initial_rejection_requires_correction_without_fallback(self):
        """An initial model and effort conflict needs a settings change, with the same stop rule for every role."""
        config = Config().workflow
        selected = dict(self.route, fallbacks=[dict(provider="codex", model="gpt-5.5", effort="default")])
        for role in ("worker", "scout", "reviewer", "sync"):
            error = provider_runner.ProviderFailure("model and effort combination rejected", "unsupported",
                                                    stage="initial-rejection")
            failure_type = workflow.NoSyncProvider if role == "sync" else workflow.ProviderFailures
            with (self.subTest(role=role), patch.object(workflow, "run", side_effect=error) as run,
                  self.assertRaisesRegex(failure_type, f"Managed {role} failed before work started.*"
                                         "Correct the candidate settings") as failure):
                workflow.execute(config, selected, role, self.repo, "brief")
            run.assert_called_once()
            self.assertEqual(failure.exception.failures[0]["category"], "unsupported")

    def test_managed_gemini_uses_explicit_assignments_and_restored_grants(self):
        """Only the built-in key reaches the isolated role, even when its parent uses a named endpoint."""
        parent = self.base / "named-parent"
        parent.mkdir()
        original = {name: value for name, value in os.environ.items() if name != agy.API_KEY_ENV}
        named = agy_config()
        for bundled, saved, grants, prefix, restored, success in (
            (False, "fixture-gemini-key", (), {}, {}, True),
            (False, "stale-key", (), {"AGENT_BOX_ENV_GEMINI_API_KEY": "fixture-gemini-key"}, {}, True),
            (False, None, (), {}, {}, False),
            (False, "fixture-gemini-key", (), {"AGENT_BOX_ENV_GEMINI_API_KEY": ""}, {}, False),
            (True, None, (), {}, {agy.API_KEY_ENV: "fixture-gemini-key"}, False),
            (True, None, (agy.API_KEY_ENV,), {}, {agy.API_KEY_ENV: "fixture-gemini-key"}, True),
        ):
            config = Config()
            config._agy_state_mounted = True
            config._env_forward = grants
            config.box.env.set = {"UNRELATED_SETTING": "private", agy.API_URL_ENV: "https://wrong.example"}
            if saved is not None:
                config.box.env.set[agy.API_KEY_ENV] = saved
            _, env = external_launch.prepare(["agy"], "lab", "agy", named, parent, original | restored)
            with (self.subTest(bundled=bundled, saved=saved, grants=grants, prefix=prefix),
                  patch("agent_box.config.effective_config", return_value=config),
                  patch.object(agy, "in_managed_workspace", return_value=bundled),
                  patch.object(agy, "INSTALL_ROOT", self.base),
                  patch.object(agy, "check_local_image_mounts"),
                  patch.object(agy, "state_mounted", return_value=True),
                  patch.dict(os.environ, env | prefix, clear=True)):
                diagnostics = {}
                if success:
                    result = provider_runner.run(self.route, "scout", self.repo, "probe", timeout=10,
                                                 diagnostics=diagnostics)
                    self.assertEqual(result, "final <redacted credential>")
                else:
                    with self.assertRaises(provider_runner.ProviderFailure) as failure:
                        provider_runner.run(self.route, "scout", self.repo, "probe", timeout=10,
                                            diagnostics=diagnostics)
                    self.assertEqual((failure.exception.category, failure.exception.before_work),
                                     ("authentication", True))
                self.assertNotIn("fixture-gemini-key", json.dumps(diagnostics))

    def test_oauth_is_copied_without_modifying_native_files(self):
        """A provider refresh in the disposable profile must leave native files intact."""
        self.settings.write_text("{}")
        token, _ = paths.agy_oauth_paths(self.native)
        token.write_text("fixture-oauth-token")
        self.assertEqual(provider_runner.run(self.route, "scout", self.repo, "oauth", timeout=10), "final ")
        self.assertEqual(token.read_text(), "fixture-oauth-token")
        with tempfile.NamedTemporaryFile(dir=self.base) as outside:
            token.unlink()
            token.symlink_to(outside.name)
            with self.assertRaises(provider_runner.ProviderFailure) as failure:
                provider_runner.run(self.route, "scout", self.repo, "oauth", timeout=10)
            self.assertEqual(failure.exception.category, "configuration")

    def test_managed_oauth_preflight_and_turn_use_the_same_transport(self):
        """A private version probe, login check and turn must retain caller-relative trust roots."""
        self.settings.write_text("{}")
        paths.agy_oauth_paths(self.native)[0].write_text("fixture-oauth-token")
        config = Config()
        config.agents.proxy.enabled = True
        config.agents.proxy.url = "http://agent.example:3128"
        config.box.env.set = {"SSL_CERT_FILE": "stale.pem", "NODE_EXTRA_CA_CERTS": "trust/node.pem",
                              "UNRELATED_SETTING": "private"}
        with (patch("agent_box.config.effective_config", return_value=config),
              patch.dict(os.environ, AGENT_BOX_ENV_SSL_CERT_FILE="trust/workflow.pem",
                         AGENT_BOX_ENV_HTTPS_PROXY="http://overlay.example"),
              patch.object(agy_launch, "_probe", wraps=agy_launch._probe) as probe):
            provider_runner.preflight(self.route)
            self.assertEqual(provider_runner.run(self.route, "scout", self.repo, "transport", timeout=10), "final ")
        self.assertEqual([call.args[0][1] for call in probe.call_args_list], ["--version", "--version", "login"])
        for call in probe.call_args_list:
            _, env, _ = call.args
            self.assertEqual(env["SSL_CERT_FILE"], str(Path.cwd() / "trust/workflow.pem"))
            self.assertEqual(env["NODE_EXTRA_CA_CERTS"], str(Path.cwd() / "trust/node.pem"))
            self.assertEqual(env["HTTPS_PROXY"], "http://agent.example:3128")
            self.assertNotIn("UNRELATED_SETTING", env)

    def test_mixed_candidate_list_keeps_scope_after_reserve_filter(self):
        """An exhausted Antigravity candidate cannot relax another CLI's review grants."""
        config = Config().workflow
        config.review.models = [ROUTE, dict(provider="codex", model="gpt-5.5", effort="default"),
                                dict(provider="claude", model="claude-sonnet-4-6", effort="default")]
        window = dict(reset_at=20, remaining=0, models=[])
        selected = select(config, "reviewer", None, {"agy": {"windows": [window]}}, now=10)
        self.assertEqual(selected["provider"], "codex")
        self.assertTrue(selected["scope_required"])
        self.assertEqual(workflow.session_provider(), "agy")
        with patch.dict(os.environ, {"CODEX_THREAD_ID": "nested"}):
            self.assertIsNone(workflow.session_provider())
        with patch.object(workflow, "run", side_effect=provider_runner.ProviderFailure("late", "quota")) as run:
            with self.assertRaises(workflow.ProviderFailures):
                workflow.execute(config, selected, "reviewer", self.repo, "review")
            self.assertEqual([call.args[0]["provider"] for call in run.call_args_list], ["codex", "claude"])
            self.assertTrue(all(call.args[0]["scope_required"] for call in run.call_args_list))
        with patch.object(workflow, "run", side_effect=[
            provider_runner.ProviderFailure("initial rejection", "quota", stage="initial-rejection"), {"verdict": "PASS"}
        ]) as run:
            reply = workflow.execute(config, selected, "reviewer", self.repo, "review")
            self.assertEqual(reply["route"]["provider"], "claude")
            self.assertTrue(all(call.args[0]["scope_required"] for call in run.call_args_list))

    def test_ordinary_worker_runs_in_checkout_with_tool_env_and_denies_delegation(self):
        """Without --write-path, agy workers mirror real-home entries except .gemini and keep tool env."""
        config = agy_config()
        route = dict(ROUTE, model="actor", api_provider="lab")
        real_home = self.base / "real-home"
        real_home.mkdir()
        (real_home / ".cargo").mkdir()
        (real_home / ".config").mkdir()
        (real_home / "work").mkdir()
        (real_home / ".gitconfig").write_text("[user]\nname = Test\n")
        (real_home / "dotlink").symlink_to(real_home / ".gitconfig")
        real_gemini = real_home / ".gemini"
        real_gemini.mkdir()
        (real_gemini / "sentinel").write_text("private-real-gemini")
        private = self.base / "private"
        private.mkdir()
        original = {
            "PATH": str(self.base) + os.pathsep + os.defpath,
            "CARGO_HOME": str(self.base / "cargo"),
            "MISE_DATA_DIR": str(self.base / "mise"),
            "UV_CACHE_DIR": str(self.base / "uv"),
            "FOO_TOOL_HOME": str(self.base / "foo"),
            "GIT_AUTHOR_NAME": "Test Author",
            "GOOGLE_API_KEY": "ambient-secret",
            "DBUS_SESSION_BUS_ADDRESS": "ambient-dbus",
            "ANTIGRAVITY_CONVERSATION_ID": "parent",
            "REQUEST_METHOD": "GET",
            "MCODE_TOKEN": "other-provider",
        }
        redactions = set()
        with patch.object(paths, "HOST_HOME", real_home):
            command, env, cwd, model, allowed, failed = agy_launch.managed(
                route, "worker", config, private, original, self.repo, (), redactions=redactions)
        self.assertEqual(cwd, self.repo)
        self.assertIsNone(allowed)
        self.assertIsNone(failed)
        self.assertNotIn("--agent", command)
        self.assertEqual(env["HOME"], str(private))
        for name in (".cargo", ".config", "work", ".gitconfig", "dotlink"):
            linked = private / name
            self.assertTrue(linked.is_symlink(), f"{name} should be symlinked")
            self.assertEqual(Path(os.readlink(linked)), real_home / name)
        profile = private / paths.CONTAINER_AGY_ROOT.name
        self.assertTrue(profile.is_dir())
        self.assertFalse(profile.is_symlink())
        self.assertFalse((profile / "sentinel").exists())
        self.assertEqual(env["PATH"], str(self.base) + os.pathsep + os.defpath)
        self.assertEqual(env["CARGO_HOME"], str(self.base / "cargo"))
        self.assertEqual(env["MISE_DATA_DIR"], str(self.base / "mise"))
        self.assertEqual(env["UV_CACHE_DIR"], str(self.base / "uv"))
        self.assertEqual(env["FOO_TOOL_HOME"], str(self.base / "foo"))
        self.assertEqual(env["GIT_AUTHOR_NAME"], "Test Author")
        for stripped in ("GOOGLE_API_KEY", "DBUS_SESSION_BUS_ADDRESS", "ANTIGRAVITY_CONVERSATION_ID",
                         "REQUEST_METHOD", "MCODE_TOKEN"):
            self.assertNotIn(stripped, env)
        # agy starts its command shell with umask 0. New project files must keep the user's mask.
        shell = subprocess.run([env["SHELL"], "-c", "umask; echo ${BASH_ENV:-unset}; bash -c umask"],
                               env=env, umask=0, text=True, capture_output=True, check=True).stdout.split()
        current = os.umask(0o022)
        os.umask(current)
        self.assertEqual([int(shell[0], 8), shell[1], int(shell[2], 8)], [current, "unset", current])
        self.assertIn("private-agy-key", redactions)
        permissions = json.loads(paths.agy_settings_path(profile).read_text())["permissions"]
        self.assertEqual(permissions["allow"], ["command(*)", "read_file(*)", "write_file(*)"])
        for blocked in ("invoke_subagent(*)", "swarm(*)", "run_workflow(*)", "read_url(*)", "execute_url(*)", "mcp(*)"):
            self.assertIn(blocked, permissions["deny"])
        self.assertEqual(json.loads(paths.agy_mcp_path(profile).read_text()), {"mcpServers": {}})
        self.assertFalse((paths.agy_config_dir(profile) / "agents/scope.md").exists())
        # The wrap-up notice must reach a worker with ordinary tools too.
        self.assertIn("PreInvocation", json.loads(paths.agy_hooks_path(profile).read_text())["agent-box-time"])

    def test_ordinary_worker_stream_accepts_no_scope_agent_and_blocks_delegation_or_mcp(self):
        """Ordinary Antigravity workers run tools without --agent scope and still fail on child or MCP calls."""
        def stream_for(steps, result=None):
            frames = [dict(event="init", conversation_id="turn", init=dict(model=ROUTE["model"], cwd=str(self.repo))),
                      dict(event="step_update", step_update=dict(conversation_id="turn", step_type="user_input", state="DONE"))]
            frames.extend(dict(event="step_update", step_update=dict(conversation_id="turn", **step)) for step in steps)
            frames.append(dict(event="result", result=dict(result or {}, conversation_id="turn")))
            return io.BytesIO("".join(json.dumps(frame) + "\n" for frame in frames).encode())

        valid = dict(status="SUCCESS", response="Done\n", num_turns=1, usage=USAGE | {"total_tokens": 9})
        steps = [
            dict(step_type="tool", state="ACTIVE", step_index=1, tool_name="run_command"),
            dict(step_type="tool", state="ERROR", step_index=1, tool_name="run_command"),
            dict(step_type="tool", state="ACTIVE", step_index=2, tool_name="edit_file"),
            dict(step_type="tool", state="DONE", step_index=2, tool_name="edit_file"),
            dict(step_type="agent_response", state="DONE", step_index=3, text_delta="Done\n"),
        ]
        meta = {}
        self.assertEqual(agy_result.final_message(stream_for(steps, valid), 0, "", ROUTE["model"],
                                                  self.repo, None, meta, ordinary=True), b"Done\n")
        self.assertEqual(meta["usage"]["total_tokens"], 9)
        self.assertIn({"category": "operation_failed"}, meta["provider_tool_issues"])
        for forbidden in (
            dict(step_type="subagent", state="ERROR", step_index=1, tool_name="invoke_subagent"),
            dict(step_type="tool", state="ACTIVE", step_index=1, tool_name="invoke_subagent"),
            dict(step_type="tool", state="ACTIVE", step_index=1, tool_name="call_mcp_tool"),
            dict(step_type="tool", state="ACTIVE", step_index=1, tool_name="mcp__other__tool"),
        ):
            with self.subTest(forbidden=forbidden), self.assertRaises(provider_runner.ProviderFailure) as caught:
                agy_result.final_message(stream_for([forbidden], valid), 0, "", ROUTE["model"],
                                         self.repo, None, {}, ordinary=True)
            self.assertEqual(caught.exception.category, "denied")
            self.assertFalse(caught.exception.before_work)
        active_meta = {}
        active_steps = [dict(step_type="tool", state="ACTIVE", step_index=1, tool_name="run_command"),
                        dict(step_type="agent_response", state="DONE", step_index=2, text_delta="Done\n")]
        self.assertEqual(agy_result.final_message(stream_for(active_steps, valid), 0, "", ROUTE["model"],
                                                  self.repo, None, active_meta, ordinary=True), b"Done\n")
        self.assertEqual(active_meta["provider_tool_issues"], [{"category": "operation_incomplete"}])
