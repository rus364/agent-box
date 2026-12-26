"""Tests for tolerant answer recovery, unknown event handling and safe stream diagnostics."""
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

from agent_box import (
    agy_launch, agy_result, answer_recovery, config, freehand, freehand_launch, freehand_result,
    mcode_launch, mcode_result, provider_runner as runner, role_tools, workflow,
)
from agent_box.config import Config
from workflow_fixtures import WorkflowCase, candidate, routing_session


AGY_MODEL = "gemini-4-neon-low"
MCODE_MODEL = {"modelId": "fixture"}
FREEHAND_MODEL = "gpt-5-fixture"
PROVIDERS = ("codex", "claude", "mcode", "agy", "freehand")
REPORT = "Finished answer text."


def _jsonl(rows):
    return "".join(json.dumps(row) + "\n" for row in rows).encode("utf-8")


def _mcode_identity(rows):
    return {key: rows[0][key] for key in ("schemaVersion", "runId", "sessionId", "turnId")}


def _renumbered(rows):
    return [dict(row, sequence=number) for number, row in enumerate(rows, 1)]


def _mcode_rows(text, *, extra_events=(), drop_started=False, tool_refusal=False, error_event=False):
    identity = dict(schemaVersion=1, runId="run", sessionId="session", turnId="turn")
    usage = dict(inputTokens=10, outputTokens=5, totalTokens=15)
    item = dict(id="a", type="agent_message")
    body = []
    if error_event:
        body.append(dict(type="item.started", item=dict(id="e", type="reasoning")))
        body.append(dict(type="item.completed", item=dict(id="e", type="reasoning", content="retry")))
    if tool_refusal:
        body.append(dict(type="item.started", item=dict(id="t", type="tool_call",
                                                        toolCall=dict(name="task", arguments={"p": "secret"}, status=1))))
        body.append(dict(type="item.completed", item=dict(id="t", type="tool_call",
                                                          toolCall=dict(name="task", arguments={"p": "secret"}, status=2))))
    body.extend(extra_events)
    if not drop_started:
        body.append(dict(type="item.started", item=item))
    body.append(dict(type="item.completed", item=dict(item, content=text)))
    result = dict(identity, type="exec.result", status="succeeded", model=MCODE_MODEL, requestedModel=MCODE_MODEL,
                  output=text, usage=usage, usageIncomplete=False)
    rows = [dict(type="exec.started"), dict(type="session.started"), dict(type="turn.started"),
            *body, dict(type="turn.completed", model=MCODE_MODEL, usage=usage),
            dict(type="exec.completed", result=result)]
    return [dict(identity, sequence=i, **row) for i, row in enumerate(rows, 1)]


def _agy_rows(text, cwd, *, agent=None, extra_steps=(), extra_events=(), drop_user=False, tool_refusal=False,
              recovered_error=False):
    init = dict(model=AGY_MODEL, cwd=str(cwd))
    if agent:
        init["agent"] = agent
    frames = [dict(event="init", conversation_id="turn", init=init)]
    if not drop_user:
        frames.append(dict(event="step_update", step_update=dict(conversation_id="turn", step_type="user_input",
                                                                 state="DONE")))
    if recovered_error:
        frames.append(dict(event="step_update", step_update=dict(conversation_id="turn", step_type="error_message",
                                                                 step_index=1, state="ERROR")))
    if tool_refusal:
        frames.append(dict(event="step_update", step_update=dict(conversation_id="turn", step_type="tool",
                                                                 step_index=2, state="ERROR",
                                                                 tool_name="invoke_subagent")))
    for step in extra_steps:
        frames.append(dict(event="step_update", step_update=dict(conversation_id="turn", **step)))
    frames.extend(extra_events)
    frames.append(dict(event="step_update", step_update=dict(conversation_id="turn", step_type="agent_response",
                                                             step_index=9, state="DONE", text_delta=text)))
    frames.append(dict(event="result", result=dict(conversation_id="turn", status="SUCCESS", response=text,
                                                   num_turns=1, usage=dict(input_tokens=1, output_tokens=1,
                                                                           thinking_tokens=0, cache_read_tokens=0,
                                                                           total_tokens=2))))
    return frames


def _freehand_rows(text, private, *, extra_events=(), drop_call=False, tool_refusal=False, recovered_error=False):
    session_path = str(private / "profile" / "sessions" / "sess1")
    rows = [dict(type="session", schema=1, resumed=False, version=freehand.IMAGE_VERSION,
                 id="sess1", path=session_path)]
    if not drop_call:
        rows.append(dict(type="model_call", turn=1))
    if recovered_error:
        rows.append(dict(type="context_edit", summary="retried"))
    if tool_refusal:
        rows.append(dict(type="tool_start", name="bash", args={"command": "freehand mcp call other read"}))
        rows.append(dict(type="tool_end", name="bash", result="bash: blocked by hook: refused"))
    rows.extend(extra_events)
    usage = dict(model_calls=1, tool_calls=1 if tool_refusal else 0,
                 input_tokens=1, output_tokens=1, cached_tokens=0, cache_write_tokens=0, cost_usd=0.0)
    rows.append(dict(type="result", status="done", summary=text, session=session_path,
                     model=FREEHAND_MODEL, usage=usage))
    return rows


def _codex_rows(text, *, extra_events=(), recovered_error=False, tool_refusal=False, drop_started=False):
    rows = [dict(type="thread.started")]
    if not drop_started:
        rows.append(dict(type="turn.started"))
    if recovered_error:
        rows.append(dict(type="error", message="transient"))
    if tool_refusal:
        rows.append(dict(type="item.completed", item=dict(type="mcp_tool_call", server="other", tool="bad",
                                                          id="t1", status="failed", arguments={"secret": "val"})))
    rows.extend(extra_events)
    rows.append(dict(type="item.completed", item=dict(type="agent_message", text=text)))
    rows.append(dict(type="turn.completed", usage=dict(input_tokens=1, output_tokens=1, total_tokens=2)))
    return rows


def _claude_rows(text, *, extra_events=(), recovered_error=False, tool_refusal=False, malformed_denial=False):
    rows = [dict(type="system", subtype="init")]
    if recovered_error:
        rows.append(dict(type="assistant", message=dict(content=[dict(type="text", text="partial retry")])))
    rows.extend(extra_events)
    result = dict(type="result", subtype="success", is_error=False, result=text,
                  usage=dict(input_tokens=1, output_tokens=1))
    if tool_refusal:
        result["permission_denials"] = [dict(tool_name="Bash", tool_input={"cmd": "secret"})]
    if malformed_denial:
        result["permission_denials"] = ["bad-entry"]
    rows.append(result)
    return rows


class AnswerRecoveryExtractorTests(unittest.TestCase):
    def test_extractors_recover_terminal_success_and_clear_on_later_failure(self):
        """Each provider extractor returns text and terminal proof while tolerating junk lines."""
        junk = b"not json\n[]\n42\n"
        # codex: completed agent_message + turn.completed; later turn.failed/error clears success.
        codex_ok = io.BytesIO(junk + _jsonl(_codex_rows(REPORT)))
        self.assertEqual(answer_recovery.recover("codex", codex_ok), (REPORT, True))
        for tail in (dict(type="turn.failed", error={"message": "boom"}), dict(type="error", message="boom")):
            stream = io.BytesIO(_jsonl([*_codex_rows(REPORT), tail]))
            self.assertEqual(answer_recovery.recover("codex", stream), (REPORT, False))
        # claude: stream-json and pretty-printed single envelope.
        claude_stream = io.BytesIO(junk + _jsonl(_claude_rows(REPORT)))
        self.assertEqual(answer_recovery.recover("claude", claude_stream), (REPORT, True))
        pretty = json.dumps(dict(type="result", subtype="success", is_error=False, result=REPORT), indent=2).encode()
        self.assertEqual(answer_recovery.recover("claude", io.BytesIO(pretty)), (REPORT, True))
        claude_err = io.BytesIO(_jsonl([*_claude_rows(REPORT),
                                        dict(type="result", subtype="error_during_execution", is_error=True, result="")]))
        self.assertEqual(answer_recovery.recover("claude", claude_err), (REPORT, False))
        # mcode: exec.completed succeeded; before that, last completed agent_message.
        mcode_ok = io.BytesIO(junk + _jsonl(_mcode_rows(REPORT)))
        self.assertEqual(answer_recovery.recover("mcode", mcode_ok), (REPORT, True))
        mcode_partial = io.BytesIO(_jsonl(_mcode_rows("partial")[:-2]))
        self.assertEqual(answer_recovery.recover("mcode", mcode_partial), ("partial", False))
        # agy: result SUCCESS; before that, accumulated agent_response text.
        agy_ok = io.BytesIO(junk + _jsonl(_agy_rows(REPORT, "/tmp")))
        self.assertEqual(answer_recovery.recover("agy", agy_ok), (REPORT, True))
        agy_partial = io.BytesIO(_jsonl([
            dict(event="step_update", step_update=dict(step_type="agent_response", text_delta="part ")),
            dict(event="step_update", step_update=dict(step_type="agent_response", text_delta="two")),
        ]))
        self.assertEqual(answer_recovery.recover("agy", agy_partial), ("part two", False))
        # freehand: result done; before that, accumulated text events.
        fh_ok = io.BytesIO(junk + _jsonl(_freehand_rows(REPORT, Path("/tmp"))))
        self.assertEqual(answer_recovery.recover("freehand", fh_ok), (REPORT, True))
        fh_partial = io.BytesIO(_jsonl([dict(type="text", delta="fh "), dict(type="text", delta="part")]))
        self.assertEqual(answer_recovery.recover("freehand", fh_partial), ("fh part", False))

    def test_explicit_terminal_failures_keep_their_text_without_claiming_success(self):
        """A failed terminal event must never pass as a finished answer, yet its text is the last answer."""
        for failure in ({"error": "boom"}, {"finished_reason": "error"}, {"finished_reason": "print_timeout"}):
            with self.subTest(agy=failure):
                rows = _agy_rows(REPORT, "/tmp")
                rows[-1]["result"].update(failure)
                self.assertEqual(answer_recovery.recover("agy", io.BytesIO(_jsonl(rows))), (REPORT, False))
        # Freehand's summary of a failed turn is its error message; the agent's own text is the answer.
        failed = _freehand_rows(REPORT, Path("/tmp"))
        failed[-1].update(status="error", summary="HTTP 429 quota")
        failed.insert(-1, dict(type="text", delta="fh answer"))
        self.assertEqual(answer_recovery.recover("freehand", io.BytesIO(_jsonl(failed))), ("fh answer", False))
        del failed[-2]
        self.assertEqual(answer_recovery.recover("freehand", io.BytesIO(_jsonl(failed))), ("HTTP 429 quota", False))

    def test_extractor_respects_response_limit_and_never_raises(self):
        """Oversized text is bounded and marked unsuccessful; bad streams never raise."""
        huge = "x" * (runner.RESPONSE_LIMIT + 100)
        stream = io.BytesIO(_jsonl([dict(type="result", subtype="success", is_error=False, result=huge)]))
        text, ok = answer_recovery.recover("claude", stream)
        self.assertFalse(ok)
        self.assertEqual(len(text.encode("utf-8")), runner.RESPONSE_LIMIT)
        self.assertEqual(answer_recovery.recover("unknown", io.BytesIO(b"hi")), (None, False))
        self.assertEqual(answer_recovery.recover("codex", None), (None, False))


class StreamShapeAndUnknownEventTests(unittest.TestCase):
    def test_stream_failure_records_type_and_sorted_keys_without_values_or_secrets(self):
        """Every stream failure records bounded structural metadata and never leaks values."""
        secret = "TOP_SECRET_VALUE"
        many_keys = {f"k{i:02d}": secret for i in range(40)}
        bad_event = dict(event="init", conversation_id="turn", init=dict(model="wrong", cwd="/x", secret=secret),
                         **many_keys)
        meta = {}
        with self.assertRaises(runner.ProviderFailure) as caught:
            agy_result.final_message(io.BytesIO(_jsonl([bad_event])), 0, "", AGY_MODEL, "/expected", set(), meta)
        shape = caught.exception.stream_failure
        self.assertEqual(shape["type"], "init")
        self.assertEqual(shape["fields"], sorted(shape["fields"][:-1]) + [shape["fields"][-1]])
        self.assertIn("...(+", shape["fields"][-1])
        self.assertNotIn(secret, json.dumps(shape))

        # Tool-like unknown step in strict mode records step_type and sorted field names.
        bad_step = dict(step_type="future_tool", state="DONE", tool_name=secret, extra_field=secret)
        with self.assertRaises(runner.ProviderFailure) as caught:
            agy_result.final_message(io.BytesIO(_jsonl(_agy_rows("ok", "/p", agent="scope", extra_steps=[bad_step]))),
                                     0, "", AGY_MODEL, "/p", set(), {})
        shape = caught.exception.stream_failure
        self.assertEqual(shape["type"], "step_update")
        self.assertEqual(shape["step_type"], "future_tool")
        self.assertIn("tool_name", shape["step_fields"])
        self.assertNotIn(secret, json.dumps(shape))

    def test_unknown_non_tool_events_and_items_skip_with_diagnostic_for_strict_roles(self):
        """Unknown informational events/steps never fail strict roles; tool-like ones still do."""
        # agy
        meta = {}
        agy_stream = _agy_rows("done", "/p", agent="scope",
                               extra_steps=[dict(step_type="future_note", state="DONE")],
                               extra_events=[dict(event="telemetry", payload="ignored")])
        self.assertEqual(agy_result.final_message(io.BytesIO(_jsonl(agy_stream)), 0, "", AGY_MODEL, "/p",
                                                  set(), meta), b"done")
        self.assertEqual(meta["unknown_events"], [{"type": "step_update", "nested": "future_note"},
                                                  {"type": "telemetry"}])
        # mcode
        meta = {}
        mcode_stream = _mcode_rows("done", extra_events=[
            dict(type="telemetry.ping"),
            dict(type="item.started", item=dict(id="w", type="future_note")),
            dict(type="item.completed", item=dict(id="w", type="future_note", content="x")),
        ])
        self.assertEqual(mcode_result.final_message(io.BytesIO(_jsonl(mcode_stream)), 0, MCODE_MODEL,
                                                    set(), meta), b"done")
        self.assertIn({"type": "telemetry.ping"}, meta["unknown_events"])
        self.assertIn({"type": "item.started", "nested": "future_note"}, meta["unknown_events"])
        tool_like = _mcode_rows("done", extra_events=[
            dict(type="item.started", item=dict(id="w", type="future_tool", toolCall={"name": "bash"})),
        ])
        with self.assertRaises(runner.ProviderFailure):
            mcode_result.final_message(io.BytesIO(_jsonl(tool_like)), 0, MCODE_MODEL, set(), {})
        # freehand
        with tempfile.TemporaryDirectory() as tmp:
            private = Path(tmp)
            meta = {}
            fh_stream = _freehand_rows("done", private, extra_events=[
                dict(type="transport_fallback"), dict(type="retry", status=503),
                dict(type="compaction_start"), dict(type="compaction_failed"), dict(type="heartbeat"),
            ])
            self.assertEqual(freehand_result.final_message(
                io.BytesIO(_jsonl(fh_stream)), 0, "", FREEHAND_MODEL, private / "work", set(), meta), b"done")
            self.assertEqual(meta["unknown_events"], [{"type": "heartbeat"}])
            for kind in ("mystery", "retry"):
                fh_tool_like = _freehand_rows("done", private, extra_events=[dict(type=kind, tool_call={"x": 1})])
                with self.subTest(kind=kind), self.assertRaises(runner.ProviderFailure):
                    freehand_result.final_message(
                        io.BytesIO(_jsonl(fh_tool_like)), 0, "", FREEHAND_MODEL, private / "work", set(), {})
        # codex
        codex_stream = _codex_rows("done", extra_events=[
            dict(type="future.event"),
            dict(type="item.completed", item=dict(type="future_note")),
        ])
        counters = runner.codex_usage(io.BytesIO(_jsonl(codex_stream)), scope_tools={"mcp__scope__inspect_path"})
        self.assertFalse(counters.get("scope_failed"))
        self.assertEqual(counters["unknown_events"], [{"type": "future.event"},
                                                      {"type": "item.completed", "nested": "future_note"}])
        codex_tool_like = _codex_rows("done", extra_events=[
            dict(type="item.completed", item=dict(type="future_tool", tool="bash")),
        ])
        # Codex adds item kinds between releases, such as tool_call in 0.180. Only its scope calls are evidence.
        counters = runner.codex_usage(io.BytesIO(_jsonl(codex_tool_like)), scope_tools={"mcp__scope__inspect_path"})
        self.assertFalse(counters.get("scope_failed"))
        known = _codex_rows("done", extra_events=[dict(type="item.completed", item=dict(type="tool_call", tool="exec"))])
        self.assertNotIn("unknown_events", runner.codex_usage(io.BytesIO(_jsonl(known)), scope_tools=set()))
        # claude stream-json
        meta = {}
        claude_stream = _claude_rows("done", extra_events=[dict(type="future_ping")])
        self.assertTrue(runner.claude_stream_result(io.BytesIO(_jsonl(claude_stream)), metadata=meta))
        self.assertEqual(meta["unknown_events"], [{"type": "future_ping"}])

    def test_unknown_events_at_the_end_of_a_stream_keep_a_strict_answer(self):
        """A CLI may append an informational event; a known type, a second result or tool metadata still fails."""
        # agy: after the terminal result.
        meta = {}
        agy_stream = [*_agy_rows("done", "/p", agent="scope"), dict(event="telemetry", payload="ignored")]
        self.assertEqual(agy_result.final_message(io.BytesIO(_jsonl(agy_stream)), 0, "", AGY_MODEL, "/p",
                                                  set(), meta), b"done")
        self.assertEqual(meta["unknown_events"], [{"type": "telemetry"}])
        for trailing in (dict(event="step_update", step_update=dict(conversation_id="turn", step_type="system_message")),
                         dict(event="result", result=dict(conversation_id="turn", status="SUCCESS", response="again")),
                         dict(event="telemetry", tool_name="bash")):
            with self.subTest(agy=trailing), self.assertRaises(runner.ProviderFailure):
                agy_result.final_message(io.BytesIO(_jsonl([*_agy_rows("done", "/p", agent="scope"), trailing])),
                                         0, "", AGY_MODEL, "/p", set(), {})
        # mcode: between turn.completed and exec.completed, and after the terminal result.
        base = _mcode_rows("done")
        ping = dict(_mcode_identity(base), type="telemetry.ping")
        for rows in (_renumbered([*base[:-1], ping, base[-1]]), _renumbered([*base, ping])):
            meta = {}
            self.assertEqual(mcode_result.final_message(io.BytesIO(_jsonl(rows)), 0, MCODE_MODEL, set(), meta), b"done")
            self.assertEqual(meta["unknown_events"], [{"type": "telemetry.ping"}])
        for position, trailing in ((-1, dict(type="item.completed", item=dict(id="b", type="agent_message",
                                                                             content="late"))),
                                   (-1, dict(type="telemetry.ping", toolCall={"name": "bash"})),
                                   (len(base), dict(type="exec.completed", result=base[-1]["result"])),
                                   (len(base), dict(type="telemetry.ping", toolCall={"name": "bash"}))):
            rows = _renumbered([*base[:position], dict(_mcode_identity(base), **trailing), *base[position:]])
            with self.subTest(mcode=trailing), self.assertRaises(runner.ProviderFailure):
                mcode_result.final_message(io.BytesIO(_jsonl(rows)), 0, MCODE_MODEL, set(), {})
        # The identity and sequence checks still apply to an unknown event after the result.
        for broken in (dict(ping, runId="other"), dict(ping, sequence=len(base) + 2)):
            rows = _renumbered([*base, ping])
            rows[-1] = broken
            with self.subTest(mcode=broken), self.assertRaises(runner.ProviderFailure):
                mcode_result.final_message(io.BytesIO(_jsonl(rows)), 0, MCODE_MODEL, set(), {})
        # freehand: after the terminal result.
        with tempfile.TemporaryDirectory() as tmp:
            private = Path(tmp)
            meta = {}
            fh_stream = [*_freehand_rows("done", private), dict(type="heartbeat")]
            self.assertEqual(freehand_result.final_message(
                io.BytesIO(_jsonl(fh_stream)), 0, "", FREEHAND_MODEL, private / "work", set(), meta), b"done")
            self.assertEqual(meta["unknown_events"], [{"type": "heartbeat"}])
            for trailing in (dict(type="text", delta="late"), dict(type="result", status="done", summary="again"),
                             dict(type="compaction"), dict(type="retry"), dict(type="heartbeat", tool_call={"x": 1})):
                with self.subTest(freehand=trailing), self.assertRaises(runner.ProviderFailure):
                    freehand_result.final_message(
                        io.BytesIO(_jsonl([*_freehand_rows("done", private), trailing])),
                        0, "", FREEHAND_MODEL, private / "work", set(), {})

    def test_agy_ordinary_mode_treats_unpaired_or_active_tools_as_diagnostics(self):
        """DONE without ACTIVE and lingering ACTIVE commands warn without denying ordinary workers."""
        unpaired = dict(step_type="tool", step_index=2, state="DONE", tool_name="run_command")
        background = dict(step_type="tool", step_index=3, state="ACTIVE", tool_name="run_command")
        meta = {}
        data = _jsonl(_agy_rows("ok", "/p", extra_steps=[unpaired, background]))
        self.assertEqual(agy_result.final_message(io.BytesIO(data), 0, "", AGY_MODEL, "/p", None,
                                                  meta, ordinary=True), b"ok")
        self.assertEqual(meta["provider_tool_issues"], [{"category": "operation_incomplete"}])
        # Denied child tool and MCP call stay out_of_scope + denied.
        for name in ("invoke_subagent", "call_mcp_tool"):
            meta = {}
            bad = _jsonl(_agy_rows("ok", "/p", extra_steps=[dict(step_type="tool", step_index=4,
                                                                 state="DONE", tool_name=name)]))
            with self.assertRaises(runner.ProviderFailure) as caught:
                agy_result.final_message(io.BytesIO(bad), 0, "", AGY_MODEL, "/p", None, meta, ordinary=True)
            self.assertEqual(caught.exception.category, "denied")
            self.assertEqual(meta["provider_tool_issues"], [{"category": "out_of_scope", "tool": name}])


class FreehandExitStatusTests(unittest.TestCase):
    def test_empty_tool_reply_with_exit_zero_line_confirms_for_every_role(self):
        """Freehand 0.2.0 appends [exit 0, 0.2s] even to empty replies. Non-zero status still fails."""
        args = {"entry": "empty-dir"}
        digest = role_tools.call_digest("inspect_path", args)
        for role in ("worker", "scout", "reviewer", "sync"):
            with self.subTest(role=role):
                receipt = io.BytesIO((json.dumps([digest, ""]) + "\n").encode())
                self.assertTrue(freehand_result._confirmed(receipt, "inspect_path", args, "[exit 0, 0.2s]"))
                receipt = io.BytesIO((json.dumps([digest, ""]) + "\n").encode())
                self.assertTrue(freehand_result._confirmed(receipt, "inspect_path", args, "[exit 0, 0.2s]\n"))
                receipt = io.BytesIO((json.dumps([digest, ""]) + "\n").encode())
                self.assertFalse(freehand_result._confirmed(receipt, "inspect_path", args, "[exit 1, 0.2s]\n"))
                receipt = io.BytesIO((json.dumps([digest, "content"]) + "\n").encode())
                self.assertFalse(freehand_result._confirmed(receipt, "inspect_path", args, "content\n[exit 1, 0.2s]\n"))
                # Only one trailing status line is stripped.
                receipt = io.BytesIO((json.dumps([digest, "[exit 0, 0.1s]"]) + "\n").encode())
                self.assertTrue(freehand_result._confirmed(
                    receipt, "inspect_path", args, "[exit 0, 0.1s]\n[exit 0, 0.2s]\n"))


class RunnerRecoveryMatrixTests(unittest.TestCase):
    def _run_case(self, provider, role, case, *, timeout=False, interrupt=False, exit_code=0,
                  secret=None, partial=False, tmp=None):
        ctx = tempfile.TemporaryDirectory() if tmp is None else None
        try:
            base = Path(ctx.name if ctx is not None else tmp)
            root = base / "repo"
            root.mkdir(exist_ok=True)
            state = base / "state"

            def managed(route, r, api_config, private, env, work_root, read_paths, **kwargs):
                if provider == "mcode":
                    expected = MCODE_MODEL
                elif provider == "agy":
                    expected = AGY_MODEL
                else:
                    expected = FREEHAND_MODEL
                allowed = role_tools.names(r) if r in ("reviewer", "sync") else None
                if provider == "freehand":
                    allowed = {t["name"] for t in role_tools.tools(r)}
                return [provider], env, private if provider == "freehand" else work_root, expected, allowed, base / "no-fail"

            def launch(command, **kwargs):
                cwd = Path(kwargs["cwd"])
                text = f"{REPORT} {secret}" if secret else REPORT
                if partial:
                    if provider == "codex":
                        rows = [dict(type="thread.started"), dict(type="turn.started"),
                                dict(type="item.completed", item=dict(type="agent_message", text=text))]
                    elif provider == "claude":
                        rows = [dict(type="assistant", message=dict(content=[dict(type="text", text=text)]))]
                    elif provider == "mcode":
                        rows = _mcode_rows(text)[:-2]
                    elif provider == "agy":
                        rows = [dict(event="step_update", step_update=dict(step_type="agent_response", text_delta=text))]
                    else:
                        rows = [dict(type="text", delta=text)]
                elif provider == "codex":
                    rows = _codex_rows(
                        text,
                        extra_events=[dict(type="future.event")] if case == "unknown" else (),
                        recovered_error=case == "recovered_error",
                        drop_started=case == "missing_step",
                        tool_refusal=case == "tool_refusal",
                    )
                elif provider == "claude":
                    rows = _claude_rows(
                        text,
                        extra_events=[dict(type="future_event")] if case == "unknown" else (),
                        recovered_error=case == "recovered_error",
                        tool_refusal=case == "tool_refusal",
                        malformed_denial=case == "tool_refusal",
                    )
                elif provider == "mcode":
                    rows = _mcode_rows(
                        text,
                        extra_events=[dict(type="future.event")] if case == "unknown" else (),
                        error_event=case == "recovered_error",
                        drop_started=case == "missing_step",
                        tool_refusal=case == "tool_refusal",
                    )
                elif provider == "agy":
                    rows = _agy_rows(
                        text, cwd,
                        agent="scope" if role in ("reviewer", "sync") else None,
                        extra_events=[dict(event="future_event")] if case == "unknown" else (),
                        recovered_error=case == "recovered_error",
                        drop_user=case == "missing_step",
                        tool_refusal=case == "tool_refusal",
                    )
                else:
                    private = cwd.parent
                    rows = _freehand_rows(
                        text, private,
                        extra_events=[dict(type="future_event")] if case == "unknown" else (),
                        recovered_error=case == "recovered_error",
                        drop_call=case == "missing_step",
                        tool_refusal=case == "tool_refusal",
                    )
                if role == "sync":
                    text_sync = "Sync: UNCHANGED"
                    rows = [json.loads(line.replace(REPORT, text_sync)) for line in _jsonl(rows).decode().splitlines()]
                kwargs["stdout"].buffer.write(_jsonl(rows))
                kwargs["stdout"].flush()
                proc = Mock(returncode=-15 if interrupt else exit_code)
                if timeout:
                    proc.communicate.side_effect = runner.subprocess.TimeoutExpired(provider, 1)
                else:
                    proc.communicate.return_value = ("", "")
                return proc

            model = {"codex": "gpt-fixture", "claude": "claude-fixture", "mcode": "minimax/MiniMax-M3",
                     "agy": AGY_MODEL, "freehand": FREEHAND_MODEL}[provider]
            route = dict(provider=provider, model=model, effort="default")
            if role == "reviewer":
                route["assignment"] = {"required_reads": {"pages": ["a"], "changes": False}}
            env = {"OPENAI_API_KEY": secret} if secret else {}
            diagnostics = {}
            with (patch.dict("os.environ", env, clear=False),
                  patch.object(config, "effective_config", return_value=Config()),
                  patch.object(runner, "WORKFLOW_STATE", state),
                  patch.object(agy_launch, "managed", side_effect=managed),
                  patch.object(mcode_launch, "managed", side_effect=managed),
                  patch.object(freehand_launch, "managed", side_effect=managed),
                  patch.object(runner, "_claude_stream_communicate",
                               side_effect=lambda proc, out, p, t: proc.communicate(p, timeout=t)),
                  patch.object(runner.subprocess, "Popen", side_effect=launch)):
                try:
                    result = runner.run(route, role, root, "brief", diagnostics=diagnostics)
                    return result, diagnostics, None, state
                except runner.ProviderFailure as exc:
                    return None, diagnostics, exc, state
        finally:
            if ctx is not None:
                ctx.cleanup()

    def test_worker_and_scout_keep_answer_with_warning_across_all_providers(self):
        """Table matrix: stream oddities warn and keep finished worker/scout answers for every CLI."""
        cases = ("unknown", "recovered_error", "missing_step", "tool_refusal")
        for provider in PROVIDERS:
            for role in ("worker", "scout"):
                for case in cases:
                    with self.subTest(provider=provider, role=role, case=case):
                        result, diag, exc, _ = self._run_case(provider, role, case)
                        self.assertIsNone(exc, f"unexpected failure for {provider}/{role}/{case}: {exc}")
                        self.assertEqual(result, REPORT)
                        if case in ("unknown", "tool_refusal") or (
                                case == "missing_step" and provider in ("mcode", "agy", "freehand")) or (
                                case == "recovered_error" and provider == "agy"):
                            self.assertTrue(diag.get("warnings"), f"missing warning for {provider}/{role}/{case}")
                            self.assertIn("working tree", diag["warnings"][0])

    def test_reviewer_and_sync_remain_strict_on_missing_step_and_tool_refusal(self):
        """Reviewer and sync still reject missing evidence and tool refusals across providers."""
        for provider in ("mcode", "agy", "freehand"):
            for role in ("reviewer", "sync"):
                for case in ("missing_step", "tool_refusal"):
                    with self.subTest(provider=provider, role=role, case=case):
                        result, _, exc, _ = self._run_case(provider, role, case)
                        self.assertIsNotNone(exc, f"{provider}/{role}/{case} must stay strict")
                        self.assertIsNone(result)

    def test_complete_answer_on_timeout_returns_report_with_warning(self):
        """A complete terminal success written before timeout returns as a report, without fallback."""
        for provider in PROVIDERS:
            with self.subTest(provider=provider):
                result, diag, exc, _ = self._run_case(provider, "worker", "normal", timeout=True)
                self.assertIsNone(exc)
                self.assertEqual(result, REPORT)
                self.assertTrue(diag.get("warnings"))
                self.assertIn("category=timeout", diag["warnings"][0])

    def test_an_answer_recovered_at_the_limit_keeps_every_stream_warning(self):
        """The coordinator needs the same warnings whether the answer came in time or at the limit."""
        for provider in PROVIDERS:
            for case, expected in (("unknown", "Skipped stream events"), ("tool_refusal", "tool_issues=")):
                if (provider, case) == ("codex", "tool_refusal"):
                    continue  # Ordinary Codex workers record no tool refusals at any time.
                with self.subTest(provider=provider, case=case):
                    result, diag, exc, _ = self._run_case(provider, "worker", case, timeout=True)
                    self.assertIsNone(exc)
                    self.assertEqual(result, REPORT)
                    self.assertIn(expected, " ".join(diag["warnings"]))

    def test_later_work_or_a_failed_turn_cancels_an_earlier_success(self):
        """Text from before the last failure or activity must not pass as the finished answer."""
        later = _claude_rows(REPORT) + [dict(type="assistant", message=dict(content=[dict(type="text", text="more")]))]
        failed = [dict(row, type="turn.failed") if row["type"] == "turn.completed" else row for row in _mcode_rows(REPORT)]
        for provider, rows in (("claude", later), ("mcode", failed)):
            with self.subTest(provider=provider):
                self.assertFalse(answer_recovery.recover(provider, io.BytesIO(_jsonl(rows))).succeeded)

    def test_partial_text_on_timeout_and_interrupt_saves_redacted_last_answer_path(self):
        """Without terminal success, timeout and interrupt fail and record redacted last_answer_path."""
        secret = "sk-test-secret-123456"
        for provider in PROVIDERS:
            for kind in ("timeout", "interrupt"):
                with self.subTest(provider=provider, kind=kind), tempfile.TemporaryDirectory() as tmp:
                    _, _, exc, state = self._run_case(
                        provider, "worker", "normal", timeout=kind == "timeout",
                        interrupt=kind == "interrupt", secret=secret, partial=True, tmp=tmp)
                    self.assertIsNotNone(exc)
                    answer_path = exc.diagnostic.get("last_answer_path")
                    self.assertTrue(answer_path)
                    self.assertIn(answer_path, str(exc))
                    saved = Path(answer_path).read_text(encoding="utf-8")
                    self.assertIn(REPORT, saved)
                    self.assertNotIn(secret, saved)
                    self.assertEqual(exc.diagnostic["category"], "timeout" if kind == "timeout" else "interrupted")
                    # Confidential failure JSON keeps no raw stream bytes.
                    failure_json = json.loads((state / exc.diagnostic["artifact"]).read_text())
                    self.assertEqual(failure_json["streams"], {})

    def test_nonzero_exit_never_recovers_report(self):
        """A non-zero exit code without our own time limit still fails and saves last_answer_path."""
        _, _, exc, _ = self._run_case("mcode", "worker", "normal", exit_code=1)
        self.assertIsNotNone(exc)
        self.assertTrue(exc.diagnostic.get("last_answer_path"))


class WorkflowDelegateWarningTests(WorkflowCase):
    def test_delegate_includes_warnings_in_json_and_reference_output(self):
        """workflow delegate surfaces runner warnings in both inline JSON and --output reference."""
        self.config.workflow.worker.models = [candidate("codex", "worker-model", "high")]
        warning = "Recovered finished answer after stream warning (category=timeout; reason=timeout); check the effects in the working tree."

        def fake_run(route, *args, diagnostics, **kwargs):
            diagnostics["warnings"] = [warning]
            return "done " * 1200

        with routing_session("claude"), patch.object(workflow, "run", side_effect=fake_run):
            inline = self.run_workflow("delegate", "1", "--role", "worker", "--brief", str(self.review_brief),
                                       "--managed")
            self.assertEqual(inline["warnings"], [warning])
            ref = self.run_workflow("delegate", "1", "--role", "worker", "--brief", str(self.review_brief),
                                    "--managed", "--output", "reference")
            self.assertIn("response_text", ref)
            self.assertEqual(ref["warnings"], [warning])
