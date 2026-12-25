"""MiniMax role, account and stream boundaries."""
import hashlib
import io
import json
import os
from pathlib import Path
from shutil import which
import tempfile
import unittest
from unittest.mock import Mock, patch

from agent_box import (api_models, config, external_launch, mcode_account, mcode_bridge, mcode_launch,
                       mcode_result, role_tools, provider_runner, workflow)
from agent_box import review_navigation as nav
from agent_box.errors import AgentBoxError
from agent_box.external_config import MCODE_FORMATS, parse_connections
from agent_box.launch_options import parse_spec
from workflow_fixtures import WorkflowCase, candidate, routing_session


def connection(protocol="openai-completions"):
    return parse_connections({"fixture": {"enabled": True, "api_key": "private-test-key",
        "models": {"org/model": {"context_window": 8192, "max_output_tokens": 512}},
        "mcode": {"url": "https://example.invalid/v1", "api_format": protocol, "default_model": "org/model"}}})


def events(model, text):
    identity = dict(schemaVersion=1, runId="run", sessionId="session", turnId="turn")
    usage = dict(inputTokens=12, outputTokens=4, totalTokens=16, secret="private")
    item = dict(id="a", type="agent_message")
    result = dict(identity, type="exec.result", status="succeeded", model=model, requestedModel=model,
                  output=text, usage=usage, usageIncomplete=False)
    rows = [dict(type=kind) for kind in ("exec.started", "session.started", "turn.started")]
    rows.extend([dict(type="item.started", item=item), dict(type="item.completed", item=dict(item, content=text)),
                 dict(type="turn.completed", model=model, usage=usage), dict(type="exec.completed", result=result)])
    return [dict(identity, sequence=i, **row) for i, row in enumerate(rows, 1)]


def stream(rows):
    return b"".join(json.dumps(row).encode() + b"\n" for row in rows)


def numbered(data: bytes) -> bytes:
    return b"".join(f"{i}\t".encode() + line for i, line in enumerate(data.splitlines(keepends=True), 1))


class MiniMaxTests(unittest.TestCase):
    def test_denied_turn_retains_only_confirmed_terminal_usage(self):
        """Failed and forbidden tools can incur cost even if the CLI emits a success message."""
        model = {"modelId": "fixture"}
        for name, status in (("task", 2), ("inspect", 3)):
            rows = events(model, "Verdict: PASS")
            for item in rows[3:5]:
                item["item"] = dict(type="tool_call", id="a", toolCall=dict(name=name, status=status))
            for change in ({}, {"usageIncomplete": True}, {"usage": {"inputTokens": 100}}):
                rows[-1]["result"]["usageIncomplete"] = False
                rows[-1]["result"].update(change)
                meta = {}
                with self.assertRaises(provider_runner.ProviderFailure) as caught:
                    mcode_result.final_message(io.BytesIO(stream(rows)), 0, model, {"inspect"}, meta)
                self.assertEqual(caught.exception.category, "denied")
                if change:
                    self.assertIsNone(meta.get("usage"))
                else:
                    self.assertEqual((meta["usage"]["input_tokens"], meta["usage"]["output_tokens"]), (12, 4))
                    self.assertEqual(meta["usage"]["total_tokens"], 16)
                self.assertNotIn("private", str(meta))

    def test_boolean_and_number_do_not_confirm_each_others_usage(self):
        """Equal Python values can represent contradictory JSON counters in either event."""
        model = {"modelId": "fixture"}
        for name in ("inputTokens", "outputTokens", "totalTokens", "cacheReadTokens", "cacheWriteTokens"):
            for first, last in ((True, 1), (1, True), (False, 0), (0, False), (True, 1.0)):
                rows = events(model, "ok")
                rows[-2]["usage"] = {**rows[-2]["usage"], name: first}
                rows[-1]["result"]["usage"][name] = last
                meta = {}
                with self.subTest(name=name, first=first, last=last):
                    with self.assertRaisesRegex(provider_runner.ProviderFailure, "inconsistent MiniMax turn"):
                        mcode_result.final_message(io.BytesIO(stream(rows)), 0, model, set(), meta)
                    self.assertIsNone(meta["usage"])

    def test_cache_tokens_are_separate_from_uncached_input_and_the_reported_total(self):
        """MiniMax includes both cache counters in the total but can omit either on a cold turn."""
        model = {"modelId": "fixture"}
        for raw, expected in [({}, (None, None)), (dict(cacheReadTokens=99, cacheWriteTokens=127), (99, 127)),
                              (dict(cacheReadTokens=0), (0, None)), (dict(cacheWriteTokens=True), (None, None))]:
            rows = events(model, "ok")
            rows[-2]["usage"].update(inputTokens=13, totalTokens=243, **raw)
            meta = {}
            mcode_result.final_message(io.BytesIO(stream(rows)), 0, model, set(), meta)
            usage = meta["usage"]
            self.assertEqual((usage["cached_input_tokens"], usage["cache_write_input_tokens"]), expected)
            self.assertEqual((usage["input_tokens"], usage["total_tokens"]), (13, 243))

    def test_total_tokens_preserves_the_complete_cli_report_without_guessing(self):
        """The reported total can include other counters. Missing or unsafe values stay unknown."""
        model = {"modelId": "fixture"}
        for value, expected in ((28, 28), (0, 0), (True, None), ("private", None), (-1, None), (10**16, None),
                                (None, None)):
            rows = events(model, "ok")
            usage = rows[-1]["result"]["usage"]
            if value is None:
                del usage["totalTokens"]
            else:
                usage["totalTokens"] = value
            meta = {}
            with self.subTest(value=value):
                mcode_result.final_message(io.BytesIO(stream(rows)), 0, model, set(), meta)
                self.assertEqual(meta["usage"]["total_tokens"], expected)
                self.assertNotIn("private", str(meta))
                rows[-2]["usageIncomplete"] = True
                mcode_result.final_message(io.BytesIO(stream(rows)), 0, model, set(), meta)
                self.assertIsNone(meta["usage"])

    def test_explicit_worker_paths_survive_every_managed_candidate_order(self):
        """A preflight fallback cannot gain a shell or workspace-wide native edits."""
        grants = {"writes": ["docs"]}
        routes = [candidate("mcode", "minimax/MiniMax-M3", "default"),
                  candidate("codex", "fixture", "high"), candidate("claude", "fixture", "high")]
        for first in routes:
            for second in routes:
                if first is second:
                    continue
                selected = dict(first, fallbacks=[second])
                refusal = provider_runner.ProviderFailure("missing", "authentication", stage="preflight")
                with patch.object(workflow, "run", side_effect=[refusal, "ok"]) as run:
                    workflow.execute(config.Config().workflow, selected, "worker", ".", "go", assignment=grants)
                for launch in run.call_args_list:
                    route = launch.args[0]
                    self.assertEqual(route.get("assignment"), grants)
                    self.assertIn("mcp__scope__save_file", launch.args[3])
                    self.assertIn("mcp__scope__edit_file", launch.args[3])
                    if route["provider"] == "mcode":
                        continue
                    command = provider_runner.build_command(route, "worker", ".", None)
                    if route["provider"] == "codex":
                        self.assertEqual(command[command.index("--sandbox") + 1], "read-only")
                        self.assertNotIn("sandbox_workspace_write.network_access=true", command)
                    else:
                        self.assertEqual(command[command.index("--tools") + 1], "")
                        self.assertEqual(set(command[command.index("--allowedTools") + 1].split(",")),
                                         role_tools.names("worker"))

    def test_denied_tools_replacement_and_incomplete_turns_cannot_claim_success(self):
        """The provider can exit zero after a denied tool and even print a plausible verdict."""
        model = {"modelId": "fixture"}
        rows = events(model, "Verdict: PASS")
        meta = {}
        self.assertEqual(mcode_result.final_message(io.BytesIO(stream(rows)), 0, model, set(), meta), b"Verdict: PASS")
        self.assertEqual(meta["usage"]["input_tokens"], 12)
        self.assertNotIn("private", str(meta))
        for i, change in [(0, {"schemaVersion": True}), (0, {"schemaVersion": 2}),
                          (2, {"sequence": 4}), (3, {"turnId": "other"}),
                          (3, {"item": dict(id="a", type="tool_call", toolCall=dict(name="task"))}),
                          (5, {"type": "turn.failed"}), (6, {"result": dict(rows[-1]["result"], model={})}),
                          (6, {"result": dict(rows[-1]["result"], output="other")})]:
            broken = rows.copy()
            broken[i] = dict(rows[i], **change)
            with self.subTest(change=change), self.assertRaises(provider_runner.ProviderFailure):
                mcode_result.final_message(io.BytesIO(stream(broken)), 0, model, set(), {})
        for data, code in [(stream(rows), 1), (stream(rows[:-1]), 0), (stream(rows) + b"bad", 0)]:
            with self.assertRaises(provider_runner.ProviderFailure):
                mcode_result.final_message(io.BytesIO(data), code, model, set(), {})

    def test_only_confirmed_minimax_builtin_refusals_preserve_the_report(self):
        """A refused grep cannot erase a sync, while an executed or unfinished built-in is unsafe."""
        model = {"modelId": "fixture"}
        for status in (3, 2, 1, None):
            with self.subTest(status=status):
                rows = events(model, "Sync: UNCHANGED")
                item = dict(id="grep", type="tool_call", toolCall=dict(name="grep", status=1, arguments="private"))
                calls = [dict(rows[3], item=item)]
                if status is not None:
                    calls.append(dict(rows[4], item=dict(item, toolCall=dict(name="grep", status=status))))
                rows[3:3] = calls
                data = io.BytesIO(stream([dict(row, sequence=i) for i, row in enumerate(rows, 1)]))
                meta = {}
                if status == 3:
                    self.assertEqual(mcode_result.final_message(data, 0, model, set(), meta), b"Sync: UNCHANGED")
                    issues = [{"category": "permission_denied", "tool": "grep"}]
                    self.assertEqual(meta["provider_tool_issues"], issues)
                    self.assertEqual(provider_runner.tool_issue_fields(issues), issues)
                else:
                    with self.assertRaises(provider_runner.ProviderFailure) as caught:
                        mcode_result.final_message(data, 0, model, set(), meta)
                    self.assertEqual(caught.exception.category, "denied")
                    # An unfinished built-in call is open as well as out of scope.
                    self.assertEqual({"category": "operation_incomplete"} in meta["provider_tool_issues"],
                                     status is None)
                self.assertNotIn("private", repr(meta))

    def test_a_refused_scope_name_does_not_discard_a_read_only_answer(self):
        """The scope server refuses a name it does not offer, so a reviewer can go on without it."""
        model = {"modelId": "fixture"}
        for role, name, status, accepted in (("reviewer", "mcp__scope__missing", 3, True), ("scout", "mcp__scope__missing", 3, True),
                                             ("reviewer", "mcp__scope__missing", 2, False), ("reviewer", "mcp__scope__missing", None, False),
                                             ("reviewer", "mcp__other__read", 3, False), ("sync", "mcp__scope__missing", 3, False)):
            with self.subTest(role=role, name=name, status=status):
                rows = events(model, "Verdict: PASS")
                item = dict(id="tool", type="tool_call", toolCall=dict(name=name, status=1))
                calls = [dict(rows[3], item=item)]
                if status is not None:
                    calls.append(dict(rows[4], item=dict(item, toolCall=dict(name=name, status=status))))
                rows[3:3] = calls
                data = io.BytesIO(stream([dict(row, sequence=i) for i, row in enumerate(rows, 1)]))
                metadata = {"role": role}
                if accepted:
                    self.assertEqual(mcode_result.final_message(data, 0, model, {"mcp__scope__inspect_path"}, metadata), b"Verdict: PASS")
                else:
                    with self.assertRaises(provider_runner.ProviderFailure):
                        mcode_result.final_message(data, 0, model, {"mcp__scope__inspect_path"}, metadata)
                self.assertEqual(metadata["provider_tool_issues"][0]["category"], "out_of_scope")
                self.assertEqual({"category": "operation_incomplete"} in metadata["provider_tool_issues"], status is None)

    def test_successful_sync_envelope_does_not_erase_safe_failed_tool_evidence(self):
        """Exit zero still preserves a denial, using tool identifiers without recording tool arguments."""
        model = {"modelId": "fixture"}
        for name, status, category, reason, reported in (
                ("mcp__scope__tracker", 3, "operation_failed", "scoped tool operation failed", "tracker"),
                ("mcp__scope__tracker", None, "operation_incomplete", "scoped tool operation incomplete", "tracker"),
                ("ungranted.tool", 3, "out_of_scope", "tool outside role scope", "ungranted.tool"),
                ("secret\nargument", 3, "out_of_scope", "tool outside role scope", None),
                ("secret-" + "x" * 64, 3, "out_of_scope", "tool outside role scope", None)):
            with self.subTest(name=name, category=category):
                rows = events(model, "Sync: UPDATED")
                seed = rows[3]
                tool = dict(id="tool", type="tool_call", toolCall=dict(name=name, arguments="secret-input"))
                rows.insert(3, dict(seed, item=tool))
                if status is not None:
                    rows.insert(4, dict(seed, type="item.completed",
                                        item=dict(tool, toolCall=dict(tool["toolCall"], status=status))))
                for index, row in enumerate(rows, 1):
                    row["sequence"] = index
                metadata = {}
                reports = []
                with self.assertRaises(provider_runner.ProviderFailure) as caught:
                    mcode_result.final_message(io.BytesIO(stream(rows)), 0, model, {"mcp__scope__tracker"},
                                               metadata, on_denied_report=reports.append)
                self.assertEqual(caught.exception.category, "denied")
                self.assertEqual(caught.exception.reason, reason)
                self.assertFalse(caught.exception.before_work)
                self.assertEqual(reports, ["Sync: UPDATED"])
                expected = {"category": category}
                if reported:
                    expected["tool"] = reported
                self.assertEqual(metadata["provider_tool_issues"], [expected])
                self.assertNotIn("secret", str(metadata))

    def test_upstream_status_is_diagnostic_only_even_on_an_empty_turn(self):
        """Runtime strings may include upstream text. They never establish safe replay."""
        model = {"modelId": "fixture"}
        for code, category in ((401, "authentication"), (429, "quota"), (404, "model-unavailable"), (500, "unavailable"),
                               (408, "timeout")):
            rows = events(model, "")[:3]
            error = dict(category="runtime", message=f"BYOK provider custom_provider:lab upstream error: {code} secret")
            identity = {k: v for k, v in rows[0].items() if k not in ("type", "sequence")}
            result = dict(identity, type="exec.result", status="failed", error=error)
            rows.extend([dict(identity, sequence=4, type="turn.failed", status="failed", error=error),
                         dict(identity, sequence=5, type="exec.completed", result=result)])
            with self.assertRaises(provider_runner.ProviderFailure) as caught:
                mcode_result.final_message(io.BytesIO(stream(rows)), 4, model, set(), {})
            self.assertEqual(caught.exception.category, category)
            self.assertFalse(caught.exception.before_work)
            self.assertNotIn("secret", str(caught.exception))

    def test_external_launch_keeps_wrapper_and_original_account(self):
        """Bridge flags precede the CLI and a nested built-in run restores its account."""
        for protocol in MCODE_FORMATS:
            conf = config.Config()
            conf.agents.external_apis = connection(protocol)
            with self.subTest(protocol=protocol), tempfile.TemporaryDirectory() as tmp:
                original = {"MINIMAX_DATA_DIR": "/original", "MINIMAX_API_KEY": "parent"}
                command = mcode_bridge.command(["mcode", "exec", "--effort", "high"], {})
                argv, env = external_launch.prepare(command, "fixture", "mcode", conf, tmp, original)
                self.assertEqual(argv[:len(command)-2], command[:-2])
                self.assertIn("custom_provider:agentbox/org/model", argv)
                self.assertNotIn("private-test-key", str(argv))
                profile = Path(env["MINIMAX_DATA_DIR"])
                self.assertEqual(profile.parent, Path(tmp))
                doc = json.loads((profile / "config.yaml").read_text())
                entry = doc["custom_provider"]["agentbox"]
                self.assertEqual(entry["api"], protocol)
                self.assertEqual(entry["options"]["apiKey"], "${AGENT_BOX_EXTERNAL_API_KEY}")
                self.assertEqual(entry["models"]["org/model"]["limit"]["output"], 512)
                self.assertEqual(external_launch.builtin_environment(env), original)
                self.assertNotIn("private-test-key", str(doc))

    def test_concrete_key_provider_cannot_replace_the_requested_model_or_billing_source(self):
        """MiniMax reports minimax_api on a completed key request but minimax on the request."""
        model = dict(providerId="minimax", providerKind="minimax-api-key", modelId="MiniMax-M3")
        rows = events(model, "text")
        actual = dict(providerId="minimax_api", modelId="MiniMax-M3")
        rows[-2]["model"] = rows[-1]["result"]["model"] = actual
        self.assertEqual(mcode_result.final_message(io.BytesIO(stream(rows)), 0, model, set(), {}), b"text")
        for changed in (dict(actual, modelId="other"), dict(actual, providerId="minimax")):
            rows[-2]["model"] = rows[-1]["result"]["model"] = changed
            with self.assertRaises(provider_runner.ProviderFailure):
                mcode_result.final_message(io.BytesIO(stream(rows)), 0, model, set(), {})

    def test_mini_coordinator_inherits_codex_marker_but_cannot_dispatch_native_codex(self):
        """The MiniMax tool broker survives in Bash together with an outer Codex marker."""
        with patch.dict(os.environ, {"CODEX_THREAD_ID": "outer", "__MAVIS_MCODE_TOOLS_BROKER_ENDPOINT": "local"}):
            self.assertEqual(workflow.session_provider(), "mcode")
            with self.assertRaises(AgentBoxError):
                workflow.native_session_provider("codex")

    def test_model_and_effort_checks_precede_dispatch(self):
        """M3 refuses effort selection even though M4 accepts it with the same account."""
        for model, effort in (("minimax/MiniMax-M3", "high"), ("minimax/MiniMax-M4#none-thinking", "default"),
                              ("minimax/unknown", "default")):
            with self.assertRaises(provider_runner.ProviderFailure):
                provider_runner.check_settings(candidate("mcode", model, effort))
        provider_runner.check_settings(candidate("mcode", "minimax/MiniMax-M4#thinking", "high"))
        self.assertEqual(config.model_entry({"provider": "mcode"})["effort"], "default")

    @staticmethod
    def scoped_sync_calls(root, calls, source="1"):
        requests = [dict(id=i, method="tools/call", params=dict(name=tool, arguments=args))
                    for i, (tool, args) in enumerate(calls)]
        inp, out = io.StringIO("".join(json.dumps(request) + "\n" for request in requests)), io.StringIO()
        scope = dict(role="sync", root=str(root), launcher=["agent-box"], protected=[], environment={},
                     assignment={"parent": "", "source": source}, failed=str(root / "tool-failed"))
        with patch.multiple(role_tools.sys, stdin=inp, stdout=out):
            role_tools.serve(scope)
        return [json.loads(line)["result"] for line in out.getvalue().splitlines()]

    def test_request_hints_do_not_block_a_corrected_tracker_write(self):
        """A mistaken lookup or protocol check cannot spoil a later verified update."""
        with tempfile.TemporaryDirectory() as tmp, patch.object(role_tools.subprocess, "run") as run:
            root = Path(tmp)
            update = dict(action="update", task="1", text="saved", revision="r")
            get = dict(action="get", task="1", canonical_id=True)
            comment = dict(action="comment", task="1", text="verified")
            run.side_effect = [Mock(returncode=1, stderr='{"category":"not-found","error":"private"}'),
                               Mock(returncode=0, stdout='{"id":"1"}'), Mock(returncode=0, stdout='{"id":"1"}'),
                               Mock(returncode=0, stdout='{"id":"1","description":"saved"}'),
                               Mock(returncode=0, stdout='{"id":"73"}')]
            calls = [("history", {"commit": "refs/heads/main"}), ("tracker", dict(action="get")),
                     ("tracker", dict(action="get", task="typo")), ("tracker", update), ("tracker", get),
                     ("tracker", dict(update, revision="")), ("tracker", update), ("tracker", comment),
                     ("tracker", get), ("tracker", comment)]
            replies = self.scoped_sync_calls(root, calls)
            self.assertFalse(any(reply.get("isError") for reply in replies))
            self.assertEqual(replies[2]["content"][0]["text"], "Not found")
            self.assertEqual([call.args[0][2] for call in run.call_args_list],
                             ["get", "get", "update", "get", "comment"])
            self.assertEqual(role_tools.sync_evidence(root, str),
                             {"confirmed_updates": [{"task": "1", "comment": "73"}]})
            self.assertFalse((root / "tool-failed").exists())
            self.assertEqual(role_tools.read_diagnostics(root), [])

    def test_unresolved_dispatch_blocks_the_next_write_without_overwriting_the_target(self):
        """A not-found reply without proof of refusal still leaves the first write unresolved."""
        with tempfile.TemporaryDirectory() as tmp, patch.object(role_tools.subprocess, "run") as run:
            root = Path(tmp)
            (root / "tracker-read").touch()
            run.return_value = Mock(returncode=1, stderr='{"category":"not-found","error":"private"}')
            update = dict(action="update", task="1", text="secret", revision="r")
            replies = self.scoped_sync_calls(root, [("tracker", update), ("tracker", dict(update, task="2"))])
            self.assertTrue(all(reply.get("isError") for reply in replies))
            self.assertEqual(role_tools.read_diagnostics(root)[-1]["code"], "prior_denial_blocked_write")
            self.assertEqual(role_tools.sync_evidence(root, str)["unconfirmed_write"], {"action": "update", "task": "1"})
            run.assert_called_once()

    def test_tracker_rejections_name_the_blocking_requirement(self):
        """Empty input and missing write obligations are distinguishable before any mutation."""
        for code, markers, fields in (
                ("empty_text", (), {"text": " \n"}),
                ("missing_tracker_read", (), {}),
                ("missing_revision", ("tracker-read",), {"revision": ""}),
                ("unverified_update", ("tracker-read",), {"action": "comment"}),
                ("pending_journal", ("tracker-read", "journal"), {}),
                ("pending_read_blocked_write", ("pending-read-1",), {})):
            with self.subTest(code=code), tempfile.TemporaryDirectory() as tmp, \
                    patch.object(role_tools.subprocess, "run") as run:
                root = Path(tmp)
                for marker in markers:
                    if marker == "journal":
                        marker += "-" + hashlib.sha256(b"1").hexdigest()
                    (root / marker).touch()
                args = dict(action="update", task="1", text="private text", revision="rev") | fields
                reply, = self.scoped_sync_calls(root, [("tracker", args)])
                self.assertFalse(reply.get("isError"))
                self.assertFalse((root / "tool-failed").exists())
                self.assertFalse((root / "tracker-pending").exists())
                self.assertEqual(reply["content"][0]["text"], role_tools.DIAGNOSTIC_MESSAGES[code])
                self.assertEqual(role_tools.read_diagnostics(root), [])
                run.assert_not_called()

    def test_failed_tracker_read_records_the_action_without_the_task_argument(self):
        """A failed read may contain a typed reference that resembles a private tracker ID."""
        with tempfile.TemporaryDirectory() as tmp, patch.object(role_tools.subprocess, "run") as run:
            root = Path(tmp)
            run.return_value = Mock(returncode=1, stderr="private error")
            reply, = self.scoped_sync_calls(root, [("tracker", {"action": "get", "task": "APP-42"})])
            self.assertFalse(reply.get("isError", False))
            row, = role_tools.read_diagnostics(root)
            self.assertEqual((row["code"], row["action"]), ("tracker_read_failed", "get"))
            private = (root / "tool-diagnostics.jsonl").read_text()
            for secret in ("APP-42", "private error"):
                self.assertNotIn(secret, private)

    def test_failed_tracker_search_warns_clears_on_retry_and_does_not_block_writes(self):
        """A failed search tells the agent to retry once and continue without blocking writes, while get stays strict."""
        with tempfile.TemporaryDirectory() as tmp, patch.object(role_tools.subprocess, "run") as run:
            root = Path(tmp)
            (root / "tracker-read").touch()
            run.side_effect = [
                role_tools.subprocess.TimeoutExpired(["agent-box"], role_tools.TRACKER_CALL_TIMEOUT_SECONDS),
                Mock(returncode=0, stdout='{"id":"1","description":"updated","unchanged":true}', stderr=""),
                Mock(returncode=0, stdout="[]", stderr=""),
                Mock(returncode=1, stderr="private get failure"),
            ]
            search = {"action": "search", "task": "secret-query", "include_done": True}
            update = {"action": "update", "task": "1", "revision": "rev", "text": "updated"}
            get_call = {"action": "get", "task": "2"}
            failed_search, write_reply, retry_search, failed_get, blocked_write = self.scoped_sync_calls(root, [
                ("tracker", search),
                ("tracker", update),
                ("tracker", search),
                ("tracker", get_call),
                ("tracker", update),
            ])
            self.assertFalse(failed_search.get("isError", False))
            self.assertFalse((root / "tool-failed").exists())
            self.assertEqual(failed_search["content"][0]["text"],
                             role_tools.DIAGNOSTIC_MESSAGES["tracker_search_failed"])
            self.assertEqual(run.call_args_list[0].kwargs["timeout"], role_tools.TRACKER_CALL_TIMEOUT_SECONDS)
            # The write succeeded despite the unresolved search marker.
            self.assertIn('"unchanged":true', write_reply["content"][0]["text"])
            # The retry cleared the search marker.
            self.assertEqual(retry_search["content"][0]["text"], "[]")
            self.assertFalse(list(root.glob("pending-search-*")))
            # A failed get still leaves pending-read-* and blocks subsequent writes.
            self.assertEqual(failed_get["content"][0]["text"], role_tools.DIAGNOSTIC_MESSAGES["tracker_read_failed"])
            self.assertEqual(blocked_write["content"][0]["text"],
                             role_tools.DIAGNOSTIC_MESSAGES["pending_read_blocked_write"])
            self.assertTrue(list(root.glob("pending-read-*")))
            diagnostics = role_tools.read_diagnostics(root)
            self.assertEqual([(row["code"], row["action"]) for row in diagnostics],
                             [("tracker_search_failed", "search"), ("tracker_read_failed", "get")])
            self.assertNotIn("secret-query", (root / "tool-diagnostics.jsonl").read_text())

    def test_freehand_tracker_calls_end_before_its_fixed_client_limit(self):
        """Freehand's own 120-second cutoff leaves no receipt, which would reject the whole sync report."""
        for freehand, limit in ((True, role_tools.FREEHAND_TRACKER_CALL_TIMEOUT_SECONDS),
                                (False, role_tools.TRACKER_CALL_TIMEOUT_SECONDS)):
            for action in ("search", "get", "comments"):
                with (self.subTest(freehand=freehand, action=action), tempfile.TemporaryDirectory() as tmp,
                      patch.object(role_tools.subprocess, "run", return_value=Mock(
                          returncode=0, stdout="[]" if action != "get" else '{"id":"1"}')) as run):
                    root = Path(tmp)
                    settings = {"role": "sync", "failed": str(root / "tool-failed"), "freehand": freehand,
                                "assignment": {"parent": "", "source": "1"}, "environment": {},
                                "launcher": ["agent-box"]}
                    role_tools.tracker(root, settings, {"action": action, "task": "1"})
                    self.assertEqual(run.call_args.kwargs["timeout"], limit)
        self.assertLess(role_tools.FREEHAND_TRACKER_CALL_TIMEOUT_SECONDS, 120)

    def test_scope_refusals_hide_protected_and_malformed_paths_and_report_move_destination(self):
        """Denied operations reveal only a safe checkout-relative path or a fixed marker."""
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            root = base / "checkout"
            root.mkdir()
            evidence = base / "evidence"
            evidence.mkdir()
            source = root / "source.txt"
            source.write_text("source contents")
            protected = root / "private-directory"
            nonprintable = "docs/private\nargument"
            long_path = "docs/" + "é" * 81
            calls = [
                ("inspect_path", {"entry": str(root / ".git/private-ref")}, "protected path"),
                ("inspect_path", {"entry": str(protected / "private-entry")}, "protected path"),
                ("inspect_path", {"entry": "../private-neighbor"}, "protected path"),
                ("save_file", {"entry": ".agent-box.json", "text": "private body"}, "protected path"),
                ("save_file", {"entry": str(evidence / "page.txt"), "text": "private body"}, "outside the checkout"),
                ("save_file", {"entry": "docs/café.txt", "text": "private body"}, "docs/café.txt"),
                ("edit_file", {"entry": "docs/café.txt", "old": "private", "new": "edit"}, "docs/café.txt"),
                ("edit_file", {"entry": ".agent-box.json", "old": "private", "new": "edit"}, "protected path"),
                ("save_file", {"entry": nonprintable, "text": "private body"}, "invalid path"),
                ("save_file", {"entry": long_path, "text": "private body"}, "invalid path"),
                ("move_file", {"entry": "source.txt", "destination": "docs/denied.txt"}, "docs/denied.txt"),
            ]
            requests = "\n".join(json.dumps(dict(id=i, method="tools/call", params=dict(name=name, arguments=args)))
                                 for i, (name, args, _) in enumerate(calls))
            scope = dict(role="worker", root=str(root), paths=[str(evidence)],
                         protected=[str(protected), str(base / "private-neighbor")],
                         evidence_protected=[], failed=str(base / "tool-failed"), assignment={"writes": ["source.txt"]})
            replies = io.StringIO()
            with patch.multiple(role_tools.sys, stdin=io.StringIO(requests), stdout=replies):
                role_tools.serve(scope)
            self.assertEqual([bool(json.loads(line)["result"].get("isError")) for line in replies.getvalue().splitlines()],
                             [name != "inspect_path" for name, _, _ in calls])
            self.assertEqual(source.read_text(), "source contents")
            rows = role_tools.read_diagnostics(base)
            self.assertEqual([(row["tool"], row["code"], row["path"]) for row in rows],
                             [(name, "path_outside_scope", path) for name, _, path in calls])
            private = (base / "tool-diagnostics.jsonl").read_text()
            for hidden in (str(base), "private", ".agent-box.json", "source contents", "é" * 81):
                self.assertNotIn(hidden, private)

    def test_scope_diagnostic_reader_rejects_links_and_untrusted_fields(self):
        """Even a malformed diagnostic file cannot expose arbitrary text or block on a FIFO."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            log = root / "tool-diagnostics.jsonl"
            log.symlink_to(root / "private")
            self.assertEqual(role_tools.read_diagnostics(root), [])
            log.unlink()
            os.mkfifo(log)
            self.assertEqual(role_tools.read_diagnostics(root), [])
            log.unlink()
            log.write_text("invalid line\n" + json.dumps({
                "tool": "tracker", "task": "APP-123", "action": "get", "text": "hidden",
                "code": "tracker_read_failed", "message": "Tracker read failed. Retry the same read before proceeding.",
            }) + "\n" + json.dumps({"tool": "tracker", "code": "tool_error", "message": "secret"}) + "\n")
            row, = role_tools.read_diagnostics(root)
            self.assertEqual(set(row), {"tool", "action", "code", "message"})
            replies = self.scoped_sync_calls(root, [("save_file", {"entry": "private"})] * 60)
            self.assertTrue(all(reply["isError"] for reply in replies))
            self.assertEqual(len(log.read_text().splitlines()), 50)
            self.assertEqual(len(role_tools.read_diagnostics(root, limit=2)), 2)

    def test_sync_utf8_survives_a_non_utf8_parent_at_both_pipe_boundaries(self):
        """A successful reread is insufficient when the tool already corrupted the text."""
        import subprocess
        import sys
        from agent_box import runtime
        message = "Проверка 🐍"
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            helper = base / "helper.py"
            helper.write_text("""import json, sys
from pathlib import Path
target = Path('saved')
if sys.argv[2] == 'update':
    target.write_bytes(sys.stdin.read().encode('utf-8'))
print(json.dumps(dict(id='1', description=target.read_bytes().decode('utf-8') if target.exists() else ''), ensure_ascii=False))
""")
            python = [sys.executable, "-X", "utf8=0", "-I", "-S", str(helper)]
            with patch.dict(os.environ, LC_ALL="C"), patch.object(runtime, "helper", return_value=python):
                server, failed = role_tools.server({"assignment": {"parent": "", "source": "1"}}, "sync", base, base, [])
            payload = ""
            for i, action in enumerate(("get", "update", "get", "comment")):
                params = dict(name="tracker", arguments=dict(action=action, task="1", text=message, revision="r"))
                payload += json.dumps(dict(id=i, method="tools/call", params=params), ensure_ascii=False) + "\n"
            result = subprocess.check_output([server["command"], "-X", "utf8=0", *server["args"]],
                                             env={"LC_ALL": "C"}, cwd=base, input=payload.encode())
            self.assertEqual((base / "saved").read_bytes(), message.encode())
            self.assertFalse(failed.exists())
            self.assertIn(message, json.loads(result.splitlines()[2])["result"]["content"][0]["text"])
            self.assertFalse(list(base.glob("journal-*")))

    def test_sync_only_delivers_the_complete_text_on_stdin(self):
        """Long descriptions never become shell commands and cannot select tracker lifecycle operations."""
        tmp = self.enterContext(tempfile.TemporaryDirectory())
        settings = dict(launcher=["agent-box"], environment={}, assignment={"parent": "42"}, failed=str(Path(tmp) / "failed"))
        args = dict(action="update", task="1", text="é" * 20827, revision="r")
        with patch.object(role_tools.subprocess, "run") as run:
            run.return_value.returncode = 0
            role_tools.tracker(".", settings, args)
            self.assertEqual(run.call_args.args[0], ["agent-box", "tracker", "update", "1", "--revision=r",
                                                    "--description-file", "-"])
            self.assertEqual(run.call_args.kwargs["input"], args["text"])
            self.assertEqual(run.call_args.kwargs["env"]["AGENT_BOX_SYNC_PARENT"], "42")
            with self.assertRaises(ValueError):
                role_tools.tracker(".", settings, dict(args, action="state"))
            run.assert_called_once()

    def test_sync_search_uses_literal_substrings_without_relaxing_task_ids(self):
        """Searching for an option must not enable it or prevent a later verified write."""
        from agent_box.tracker import cli
        with tempfile.TemporaryDirectory() as tmp, patch.object(role_tools.subprocess, "run") as run:
            settings = dict(launcher=["agent-box"], environment={}, assignment={"parent": "1"},
                            failed=str(Path(tmp) / "failed"))
            run.return_value = Mock(returncode=0, stdout="[]")
            for term in ("", "--no-notify", "--include-done", "--", "two words"):
                for done in (True, False):
                    result = role_tools.tracker(".", settings, dict(action="search", task=term, include_done=done))
                    args = cli.parser().parse_args(run.call_args.args[0][2:])
                    self.assertEqual((result, args.query, args.include_done), ("[]", term, done))
            run.reset_mock()
            for action in ("update", "comment", "comments"):
                for term in ("", "--help"):
                    with self.assertRaises(ValueError):
                        role_tools.tracker(".", settings, dict(action=action, task=term, text="note", revision="r"))
            run.assert_not_called()

    def test_sync_get_passes_option_like_titles_literally_and_recovers_with_comments(self):
        """Titles may look like switches. A fuller read must still clear only the corresponding failure."""
        from agent_box.tracker import cli
        with tempfile.TemporaryDirectory() as tmp, patch.object(role_tools.subprocess, "run") as run:
            settings = dict(launcher=["agent-box"], environment={}, assignment={"parent": "1", "source": "1"},
                            failed=str(Path(tmp) / "failed"))
            for title in ("- Rotate staging keys", "--canonical-id", "--comments", "--no-comments", "--", "--help"):
                run.side_effect = [Mock(returncode=1), Mock(returncode=0, stdout='{"id":"1"}')]
                for comments in (False, True):
                    result = role_tools.tracker(".", settings, dict(action="get", task=title, comments=comments))
                    args = cli.parser().parse_args(run.call_args.args[0][2:])
                    self.assertEqual((args.task, args.canonical_id, args.comments), (title, False, comments))
                    self.assertEqual("Retry" in result, not comments)
                    self.assertEqual(bool(list(Path(tmp).glob("pending-read-*"))), not comments)
            self.assertTrue((Path(tmp) / "tracker-read").exists())

    def test_retried_tracker_read_clears_only_its_own_failure(self):
        """A verified retry permits reconciliation, but another task cannot confirm this write."""
        with tempfile.TemporaryDirectory() as tmp, patch.object(role_tools.subprocess, "run") as run:
            settings = dict(launcher=["agent-box"], environment={}, assignment={"parent": "1"},
                            failed=str(Path(tmp) / "failed"))
            args = dict(action="get", task="1")
            run.side_effect = [Mock(returncode=1), Mock(returncode=0, stdout="other"),
                               Mock(returncode=0, stdout="verified"), Mock(returncode=1)]
            self.assertIn("Retry", role_tools.tracker(".", settings, args))
            role_tools.tracker(".", settings, dict(args, task="2"))
            self.assertTrue(list(Path(tmp).glob("pending-read-*")))
            for action in ("comment", "update"):
                with self.assertRaises(role_tools.TrackerCheck):
                    role_tools.tracker(".", settings, dict(args, action=action, text="premature", revision="r"))
            self.assertEqual(run.call_count, 2)
            self.assertEqual(role_tools.tracker(".", settings, args), "verified")
            self.assertFalse(list(Path(tmp).glob("pending-read-*")))
            with self.assertRaises(ValueError):
                role_tools.tracker(".", settings, dict(args, action="comment", text="note"))

    def test_sync_needs_confirmation_and_a_separate_journal_for_each_task(self):
        """A comment on the source cannot confirm a different task or an unsaved description."""
        with tempfile.TemporaryDirectory() as tmp, patch.object(role_tools.subprocess, "run") as run:
            root = Path(tmp)
            settings = dict(launcher=["agent-box"], environment={}, assignment={"parent": "1", "source": "1"},
                            failed=str(root / "failed"))
            def call(action, task, body="saved"):
                run.return_value = Mock(returncode=0, stdout=json.dumps(dict(id=task, description=body)))
                return role_tools.tracker(root, settings, dict(action=action, task=task, text="saved", revision="r"))

            call("get", "1")
            with self.assertRaises(role_tools.TrackerCheck):
                call("comment", "1")
            run.assert_called_once()
            self.assertFalse((root / "tracker-verified").exists())
            call("update", "1")
            call("update", "2", "not saved")
            self.assertFalse((root / "tracker-verified").exists())
            call("get", "1")
            self.assertTrue((root / "tracker-verified").exists())
            call("comment", "1")
            count = run.call_count
            for task in ("1", "3"):
                with self.assertRaises(role_tools.TrackerCheck):
                    call("comment", task)
            self.assertEqual(run.call_count, count)
            self.assertIn("Sync: ERROR", call("get", "2", "different"))
            self.assertFalse((root / "failed").exists())
            self.assertTrue(list(root.glob("pending-read-*")))
            with self.assertRaises(role_tools.TrackerCheck):
                call("comment", "2")
            self.assertEqual(role_tools.outstanding_updates(root, str), [{"task": "2", "stage": "conflict"}])
            # Neither the update reply nor the first read showed our text.
            # A later read cannot erase that unknown outcome.
            call("get", "2")
            self.assertTrue(list(root.glob("pending-read-*")))
            for action, task in (("comment", "2"), ("update", "3")):
                with self.assertRaises(role_tools.TrackerCheck):
                    call(action, task)

    def test_another_reference_can_show_an_edit_without_revoking_verification(self):
        """A fresh read must expose the changed text and still allow the verified task's journal."""
        with tempfile.TemporaryDirectory() as tmp, patch.object(role_tools.subprocess, "run") as run:
            root = Path(tmp)
            settings = dict(launcher=["agent-box"], environment={}, assignment={"parent": "", "source": "1"},
                            failed=str(root / "failed"))
            def call(action, task, body="saved"):
                run.return_value = Mock(returncode=0, stdout=json.dumps(dict(id="1", description=body)))
                return role_tools.tracker(root, settings, dict(action=action, task=task, text="saved", revision="r"))

            call("get", "#1")
            call("update", "1", "not yet visible")
            call("get", "#1")
            edited = json.loads(call("get", "https://tracker/1", "edited"))
            self.assertEqual(edited["description"], "edited")
            self.assertIn("Confirm your edit", edited["hint"])
            self.assertEqual(role_tools.outstanding_updates(root, str), [{"task": "1", "stage": "verified"}])
            call("comment", "1")
            self.assertEqual(role_tools.sync_evidence(root, str),
                             {"confirmed_updates": [{"task": "1", "comment": "1"}]})

    @staticmethod
    def tracker_cli(adapter):
        from agent_box.tracker import cli

        def launch(cmd, *, env, input, **kwargs):
            stdout, stderr = io.StringIO(), io.StringIO()
            with patch.dict(os.environ, env, clear=True), \
                    patch.object(cli, "context", return_value=(adapter, Mock(project="p"), Path("."))), \
                    patch.object(cli, "_in_git_checkout", return_value=False), \
                    patch.multiple(cli.sys, stdin=io.StringIO(input), stdout=stdout, stderr=stderr):
                code = cli.main(cmd[2:])
            return Mock(returncode=code, stdout=stdout.getvalue(), stderr=stderr.getvalue())

        return launch

    def test_sync_resolves_write_aliases_and_tracks_the_canonical_journal(self):
        """A qualified ID names one issue through update, verification and comment despite bad lookups."""
        from agent_box.tracker.core import Task
        from agent_box.tracker.github import GitHubAdapter

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            task = Task("42", "p", "title", state="Ready", revision="r", description="before")
            github = GitHubAdapter("", "", client=Mock(), repository="owner/repo")
            github.client.graphql.return_value = {"repository": {"issue": None}}
            adapter = Mock()
            adapter.subtree.return_value = ["p"]
            adapter.get.side_effect = lambda ref: task if github.issue_ref(ref) == ("owner/repo", 42) else github.get(ref)
            adapter.context_neighbor.side_effect = github.context_neighbor
            adapter.comments.return_value = []
            adapter.comment.return_value = {"id": "73"}

            def update_task(found, fields):
                found.description = fields["description"]
                return found

            adapter.update.side_effect = update_task
            get = dict(action="get", task="42", canonical_id=True)
            update = dict(action="update", task="42", text="saved", revision="r")
            with patch.object(role_tools.subprocess, "run", side_effect=self.tracker_cli(adapter)):
                replies = self.scoped_sync_calls(root, [
                    ("tracker", get), ("tracker", dict(action="comments", task="#42")),
                    ("tracker", dict(update, task="43"))], source="42")
                self.assertFalse(replies[-1].get("isError"))
                self.assertEqual(replies[-1]["content"][0]["text"], "Not found")
                for reply in replies[1:-1]:
                    self.assertFalse(reply.get("isError"))
                    self.assertIn("exact", reply["content"][0]["text"])
                    self.assertNotIn("42", str(reply))
                self.assertFalse(list(root.glob("pending-read-*")))
                self.assertFalse((root / "tracker-attempted").exists())
                self.assertFalse((root / "tracker-pending").exists())
                replies = self.scoped_sync_calls(root, [
                    ("tracker", get), ("tracker", dict(action="comments", task="42")),
                    ("tracker", dict(update, task="owner/repo#42")), ("tracker", get),
                    ("tracker", dict(action="comment", task="owner/repo#42", text="verified"))], source="42")
            self.assertFalse(any(reply.get("isError") for reply in replies))
            for reply in (replies[2], replies[4]):
                payload = json.loads(reply["content"][0]["text"])
                self.assertEqual((payload["resolved_from"], payload["canonical_id"]), ("owner/repo#42", "42"))
            adapter.comments.assert_called_once_with("42")
            adapter.comment.assert_called_once_with("42", "verified", expected=task)
            adapter.update.assert_called_once()
            self.assertEqual(role_tools.sync_evidence(root, str),
                             {"confirmed_updates": [{"task": "42", "comment": "73"}]})
            self.assertFalse((root / "tool-failed").exists())
            self.assertEqual(role_tools.read_diagnostics(root), [])

    def test_sync_reread_resolves_a_write_refused_before_alias_resolution(self):
        """A transient failure requires a matching reread without permanently blocking canonical writes."""
        from agent_box.tracker.core import Task, TrackerError

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            settings = dict(launcher=["agent-box"], environment={}, assignment={"parent": "", "source": "42"},
                            failed=str(root / "failed"))
            task = Task("42", "p", "title", state="Ready", revision="r", description="saved")
            adapter = Mock()
            adapter.subtree.return_value = ["p"]
            adapter.resolve.return_value = task
            alias = "owner/repo#42"

            def get(reference):
                if reference == alias:
                    raise TrackerError("HTTP 503", "provider", retryable=True)
                return task

            adapter.get.side_effect = get
            read = dict(action="get", task="42", canonical_id=True)
            update = dict(action="update", task="42", revision="r", text="saved")
            with patch.object(role_tools.subprocess, "run", side_effect=self.tracker_cli(adapter)):
                role_tools.tracker(root, settings, read)
                refused = role_tools.tracker(root, settings, dict(update, task=alias))
                self.assertIn("same reference", refused)
                role_tools.tracker(root, settings, read)
                with self.assertRaisesRegex(role_tools.TrackerCheck, "blocked"):
                    role_tools.tracker(root, settings, update)
                resolved = role_tools.tracker(root, settings, dict(action="get", task=alias))
                self.assertEqual(json.loads(resolved)["id"], "42")
                self.assertTrue(json.loads(role_tools.tracker(root, settings, update))["unchanged"])
            self.assertFalse(list(root.glob("pending-read-*")))
            self.assertFalse((root / "tracker-attempted").exists())
            adapter.update.assert_not_called()

    def test_only_vikunja_missing_task_errors_allow_sync_without_a_reread(self):
        """A different 404 or a provider outage still requires a successful retry before writing."""
        from agent_box.tracker import vikunja_api
        from agent_box.tracker.vikunja import VikunjaAdapter

        for status, code in ((404, 4002), (404, 4001), (503, 4002)):
            with self.subTest(status=status, code=code), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                client = Mock(url="https://tracker.invalid")
                client.get.side_effect = vikunja_api.APIError(status, "private", code)
                adapter = VikunjaAdapter(client.url, "", client=client)
                with patch.object(role_tools.subprocess, "run", side_effect=self.tracker_cli(adapter)):
                    replies = self.scoped_sync_calls(root, [
                        ("tracker", dict(action="get", task="43", canonical_id=True)),
                        ("tracker", dict(action="comments", task="43"))])
                self.assertFalse(any(reply.get("isError") for reply in replies))
                self.assertFalse((root / "tool-failed").exists())
                diagnostics = role_tools.read_diagnostics(root)
                if (status, code) == (404, 4002):
                    self.assertEqual([reply["content"][0]["text"] for reply in replies], ["Not found"] * 2)
                    self.assertFalse(list(root.glob("pending-read-*")))
                    self.assertEqual(diagnostics, [])
                else:
                    self.assertEqual(len(list(root.glob("pending-read-*"))), 2)
                    self.assertEqual([row["code"] for row in diagnostics], ["tracker_read_failed"] * 2)

    def test_tracker_input_category_alone_does_not_prove_a_bad_reference(self):
        """The CLI also reports I/O errors as input, so a generic error still requires a retry."""
        with tempfile.TemporaryDirectory() as tmp, patch.object(role_tools.subprocess, "run") as run:
            root = Path(tmp)
            run.return_value = Mock(returncode=2, stderr='{"category":"input","error":"private"}')
            reply, = self.scoped_sync_calls(root, [("tracker", dict(action="comments", task="42"))])
            self.assertIn("Retry", reply["content"][0]["text"])
            self.assertTrue(list(root.glob("pending-read-*")))
            self.assertEqual(role_tools.read_diagnostics(root)[0]["code"], "tracker_read_failed")

    def test_tracker_outside_the_binding_remains_a_scope_violation(self):
        """An unassigned or closed task stays protected even when its spelling is also wrong."""
        from agent_box.tracker.core import Task
        for project, state, reference in (("other", "Ready", "2"), ("p", "Done", "owner/repo#2")):
            with self.subTest(reference=reference), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                (root / "tracker-read").touch()
                adapter = Mock()
                adapter.get.return_value = Task("2", project, "title", state=state, revision="r")
                adapter.subtree.return_value = ["p"]
                with patch.object(role_tools.subprocess, "run", side_effect=self.tracker_cli(adapter)):
                    reply, = self.scoped_sync_calls(root, [
                        ("tracker", dict(action="update", task=reference, text="private", revision="r"))])
                self.assertTrue(reply["isError"])
                self.assertEqual(role_tools.read_diagnostics(root)[0]["code"], "tracker_outside_scope")
                self.assertTrue((root / "tool-failed").exists())
                self.assertFalse((root / "tracker-attempted").exists())
                adapter.update.assert_not_called()

    def test_sync_distinguishes_local_update_refusals_from_lost_adapter_replies(self):
        """Neither identical text nor a refused write may create a pending journal or mask a lost reply."""
        from agent_box.tracker.core import Task, TrackerError
        for text, revision, dispatched in (("same", "r", False), ("new", "old", False),
                                           ("- [x] extra", "r", False), ("new", "r", True)):
            with self.subTest(text=text, revision=revision), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                settings = dict(launcher=["agent-box"], environment={}, assignment={"parent": "", "source": "1"},
                                failed=str(root / "failed"))
                adapter = Mock()
                adapter.get.return_value = Task("1", "p", "title", state="Ready", revision="r", description="same")
                adapter.subtree.return_value = ["p"]
                adapter.update.side_effect = TrackerError("Reply lost")
                with patch.object(role_tools.subprocess, "run", side_effect=self.tracker_cli(adapter)):
                    role_tools.tracker(root, settings, dict(action="get", task="1", canonical_id=True))
                    args = dict(action="update", task="01", revision=revision, text=text)
                    if text == "same":
                        self.assertIs(json.loads(role_tools.tracker(root, settings, args))["unchanged"], True)
                        self.assertFalse((root / "tracker-attempted").exists())
                    elif dispatched:
                        with self.assertRaises(ValueError):
                            role_tools.tracker(root, settings, args)
                    else:
                        self.assertIn("before dispatch", role_tools.tracker(root, settings, args))
                        with self.assertRaises(role_tools.TrackerCheck):
                            role_tools.tracker(root, settings, args)
                        role_tools.tracker(root, settings, dict(action="get", task="1", canonical_id=True))
                        self.assertIn("before dispatch", role_tools.tracker(root, settings, args))
                diagnostics = role_tools.read_diagnostics(root)
                self.assertEqual([row["code"] for row in diagnostics],
                                 [] if dispatched or text == "same" else ["tracker_write_refused", "tracker_write_refused"])
                if diagnostics:
                    self.assertTrue(all(row["action"] == "update" for row in diagnostics))
                    self.assertNotIn('"task"', (root / "tool-diagnostics.jsonl").read_text())
                self.assertEqual(adapter.update.called, dispatched)
                self.assertEqual((root / "tracker-pending").exists(), dispatched)
                self.assertEqual(role_tools.outstanding_updates(root, str), [])

    def test_adapter_reread_can_refuse_a_sync_write_without_an_uncertain_receipt(self):
        """The adapter can observe a concurrent edit after the CLI accepted the revision."""
        from dataclasses import replace
        from agent_box.tracker.core import Task
        from agent_box.tracker.github import GitHubAdapter
        from agent_box.tracker.jira import JiraAdapter
        from agent_box.tracker.vikunja import VikunjaAdapter

        task = Task("1", "p", "title", state="Ready", revision="r", description="same")
        changed = replace(task, revision="edited")
        for kind in (GitHubAdapter, JiraAdapter, VikunjaAdapter):
            with self.subTest(adapter=kind), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                settings = dict(launcher=["agent-box"], environment={}, assignment={"parent": "", "source": "1"},
                                failed=str(root / "failed"))
                client = Mock(url="https://tracker.invalid")
                adapter = kind(client.url, "", client=client)
                adapter.get = Mock(side_effect=[task, task, changed])
                adapter.subtree = Mock(return_value=["p"])
                if kind is GitHubAdapter:
                    adapter.writable = Mock(return_value=({}, {}, {}))
                    adapter.normalize = Mock(return_value=changed)
                elif kind is JiraAdapter:
                    adapter.writable = Mock(return_value=changed)
                with patch.object(role_tools.subprocess, "run", side_effect=self.tracker_cli(adapter)):
                    role_tools.tracker(root, settings, dict(action="get", task="1", canonical_id=True))
                    refused = role_tools.tracker(root, settings, dict(action="update", task="1", revision="r", text="new"))
                    self.assertIn("before dispatch", refused)
                self.assertEqual(client.mock_calls, [])
                self.assertFalse((root / "tracker-pending").exists())

    def test_sync_journals_after_a_checklist_toggle_or_another_description_edit(self):
        """A coordinator can edit a verified task without losing the journal or triggering replay."""
        from dataclasses import replace
        from agent_box.tracker.core import Task

        for edit in ("check", "text", None):
            with self.subTest(edit=edit), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                adapter = Mock()
                adapter.get.return_value = Task("1", "p", "title", description="- [ ] item", revision="r")
                adapter.subtree.return_value = ["p"]
                adapter.comment.return_value = {"id": 7}

                def save(task, fields):
                    adapter.get.return_value = replace(task, **fields, revision=task.revision + "1")
                    return adapter.get.return_value

                adapter.update.side_effect = save
                launch = self.tracker_cli(adapter)
                get = dict(action="get", task="1", canonical_id=True)
                update = dict(action="update", task="1", text="Correction\n- [ ] item", revision="r")
                comment = dict(action="comment", task="1", text="note")
                with patch.object(role_tools.subprocess, "run", side_effect=launch):
                    replies = self.scoped_sync_calls(root, [("tracker", get), ("tracker", update), ("tracker", get)])
                    self.assertFalse(any(reply.get("isError") for reply in replies))
                    if edit == "check":
                        checked = launch(["agent-box", "tracker", "check", "1", "1", "--revision", "r1"],
                                         env={}, input="")
                        self.assertEqual(checked.returncode, 0, checked.stderr)
                        self.assertEqual(adapter.get.return_value.description, "Correction\n- [x] item")
                    elif edit == "text":
                        save(adapter.get.return_value, {"description": "Correction plus another edit"})
                    reply, = self.scoped_sync_calls(root, [("tracker", comment)])
                self.assertFalse(reply.get("isError"))
                result = json.loads(reply["content"][0]["text"])
                self.assertEqual(result["id"], 7)
                if edit:
                    self.assertIn("Confirm your edit is still present", result["hint"])
                else:
                    self.assertNotIn("hint", result)
                adapter.comment.assert_called_once_with("1", "note", expected=adapter.get.return_value)
                self.assertEqual(role_tools.sync_evidence(root, str),
                                 {"confirmed_updates": [{"task": "1", "comment": "7"}]})
                self.assertFalse(list(root.glob("pending-read-*")))
                self.assertEqual(role_tools.read_diagnostics(root), [])

    def test_zero_exit_without_a_comment_id_retains_the_journal_and_blocks_replay(self):
        """A missing receipt cannot clear a verified update, even if the tracker exits successfully."""
        with tempfile.TemporaryDirectory() as tmp, patch.object(role_tools.subprocess, "run") as run:
            root = Path(tmp)
            settings = dict(launcher=["agent-box"], environment={}, assignment={"parent": "", "source": "1"},
                            failed=str(root / "failed"))
            run.return_value = Mock(returncode=0, stdout='{"id":"1","description":"saved"}')
            for action in ("get", "update", "get"):
                role_tools.tracker(root, settings, dict(action=action, task="1", text="saved", revision="r"))
            run.return_value = Mock(returncode=0, stdout="null")
            for failure in (ValueError, role_tools.ScopeRejection):
                with self.assertRaises(failure):
                    role_tools.tracker(root, settings, dict(action="comment", task="1", text="journal"))
            self.assertEqual(run.call_count, 4)
            self.assertEqual(role_tools.outstanding_updates(root, str), [{"task": "1", "stage": "verified"}])
            self.assertEqual(json.loads((root / "tracker-pending").read_text()), {"action": "comment", "task": "1"})

    def test_final_role_prompt_is_bounded_before_any_launch(self):
        """A fitting brief does not entitle the provider to an over-budget assignment."""
        policy = config.Config().workflow
        policy.text_max_bytes = 500
        selected = dict(candidate("mcode", "minimax/MiniMax-M3", "default"), fallbacks=[])
        with patch.object(workflow, "run", return_value="ok") as run:
            with self.assertRaisesRegex(AgentBoxError, "TEXT_LIMIT_EXCEEDED"):
                workflow.execute(policy, selected, "worker", ".", "x" * 500, assignment={"writes": ["."]})
            run.assert_not_called()
            workflow.execute(policy, selected, "worker", ".", "short", assignment={"writes": ["."]})
            self.assertIn("mcp__scope__save_file", run.call_args.args[3])
            workflow.execute(policy, selected, "worker", ".", "short")
            self.assertEqual(run.call_args.args[3], "short")

    def test_ordinary_worker_runs_full_in_checkout_with_user_env_and_denies_delegation(self):
        """Without --write-path, mcode workers run ordinary tools in the checkout with MINIMAX_DATA_DIR isolated."""
        from agent_box import mcode
        conf = config.Config()
        conf.agents.external_apis = connection("openai-completions")
        route = dict(candidate("mcode", "org/model", "high"), api_provider="fixture")
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            repo = base / "repo"
            repo.mkdir()
            private = base / "private"
            private.mkdir()
            real_home = str(base / "home")
            env_in = {"PATH": str(base) + os.pathsep + os.defpath, "HOME": real_home,
                      "XDG_CONFIG_HOME": str(base / "xdg"), "MISE_DATA_DIR": str(base / "mise"),
                      "GIT_AUTHOR_NAME": "Test Author", "OPENAI_API_KEY": "ambient-secret",
                      "MINIMAX_DATA_DIR": str(base / "old-profile")}
            with patch.object(mcode, "managed_binary", return_value=str(base / "mcode")), \
                 patch.object(mcode_launch, "host_binary", return_value=str(base / "mcode")):
                redactions = set()
                command, env, cwd, expected, allowed, failed = mcode_launch.managed(
                    route, "worker", conf, private, env_in, repo, (), redactions=redactions)
            self.assertEqual(cwd, repo)
            self.assertIsNone(allowed)
            self.assertIsNone(failed)
            self.assertEqual(command[command.index("--cwd") + 1], str(repo))
            self.assertEqual(command[command.index("--permission") + 1], "full")
            self.assertEqual(env["HOME"], real_home)
            self.assertEqual(env["MINIMAX_DATA_DIR"], str(private / "profile"))
            self.assertEqual(env["XDG_CONFIG_HOME"], str(base / "xdg"))
            self.assertEqual(env["MISE_DATA_DIR"], str(base / "mise"))
            self.assertEqual(env["GIT_AUTHOR_NAME"], "Test Author")
            self.assertNotIn("OPENAI_API_KEY", env)
            self.assertIn("private-test-key", redactions)
            self.assertEqual(json.loads((private / "profile/mcp.json").read_text()), {"mcpServers": {}})
            # The wrap-up notice must reach a worker with ordinary tools too.
            self.assertIn("PostToolUse", json.loads((private / "profile/hooks.json").read_text())["hooks"])
            denied = {entry["tool_name"] for entry in json.loads((private / "profile/permission.json").read_text())["deny"]}
            for allowed_tool in ("read", "write", "edit", "bash", "grep", "glob"):
                self.assertNotIn(allowed_tool, denied)
            for blocked in ("task", "task_append", "web_fetch", "web_search", "mcp_invoke", "tool_search", "skill"):
                self.assertIn(blocked, denied)

    def test_ordinary_worker_stream_allows_command_recovery_and_denies_delegation_or_mcp(self):
        """Ordinary MiniMax workers recover from failing commands while still blocking child tasks and MCP."""
        model = {"modelId": "fixture"}
        rows = events(model, "Done")
        seed = rows[3]
        for idx, (tool, status) in enumerate((("bash", 3), ("edit", 2))):
            call = dict(id=f"t{idx}", type="tool_call", toolCall=dict(name=tool, status=1))
            rows.insert(3 + idx * 2, dict(seed, item=call))
            rows.insert(4 + idx * 2, dict(seed, type="item.completed", item=dict(call, toolCall=dict(name=tool, status=status))))
        for index, row in enumerate(rows, 1):
            row["sequence"] = index
        meta = {}
        self.assertEqual(mcode_result.final_message(io.BytesIO(stream(rows)), 0, model, None, meta, ordinary=True), b"Done")
        self.assertEqual(meta["usage"]["total_tokens"], 16)
        self.assertIn({"category": "operation_failed"}, meta["provider_tool_issues"])
        for forbidden, status in (("task", 2), ("mcp_invoke", 2), ("mcp__other__tool", 2), ("web_fetch", 2)):
            bad = events(model, "Done")
            item = dict(id="bad", type="tool_call", toolCall=dict(name=forbidden, status=status))
            bad[3:3] = [dict(bad[3], item=item), dict(bad[4], item=item)]
            for index, row in enumerate(bad, 1):
                row["sequence"] = index
            with self.subTest(forbidden=forbidden), self.assertRaises(provider_runner.ProviderFailure) as caught:
                mcode_result.final_message(io.BytesIO(stream(bad)), 0, model, None, {}, ordinary=True)
            self.assertEqual(caught.exception.category, "denied")
            self.assertFalse(caught.exception.before_work)

    def test_discovery_retains_other_cli_efforts_without_disabling_minimax(self):
        """A mixed catalog can publish Codex-only defaults on unused models."""
        from agent_box.external_config import model_effort_error
        for protocol, effort in (("openai-completions", "minimal"), ("google-generative-ai", "xhigh")):
            spec = connection(protocol)["fixture"].to_dict()
            spec["models"]["other"] = {"discovered": {"effort": effort, "supported_efforts": [effort, "high"]}}
            parsed = parse_connections({"fixture": spec})["fixture"]
            self.assertEqual(parsed.codex.models["other"]["effort"], effort)
            self.assertEqual(parsed.mcode.models["other"]["effort"], "default")
            self.assertIsNotNone(model_effort_error(parsed.mcode, "other", "mcode", effort))
            self.assertIsNone(model_effort_error(parsed.mcode, "other", "mcode", "high"))
            spec["models"]["other"]["effort"] = effort
            with self.assertRaisesRegex(AgentBoxError, "default effort"):
                parse_connections({"fixture": spec})

    def test_sync_scope_checks_live_task_before_either_write(self):
        """Neither a sibling tree nor a closed task may receive a sync write."""
        from agent_box.tracker import cli
        from agent_box.tracker.core import Task
        task = Task("1", "p", "child", parent="42", revision="r")
        adapter = Mock()
        adapter.subtree.return_value = ["p"]
        adapter.get.side_effect = lambda ref: task if ref in ("1", "#1") else Task(ref, "p", "parent")
        with patch.object(cli, "context", return_value=(adapter, Mock(project="p"), Path("."))):
            adapter.comment.return_value = {"id": 7}
            with patch.dict(os.environ, AGENT_BOX_SYNC_PARENT="42"), patch.object(cli.sys, "stdin", io.StringIO("note")):
                result = cli.dispatch(cli.parser().parse_args(["comment", "#1", "--file", "-"]))
                self.assertEqual((result["resolved_from"], result["canonical_id"]), ("#1", "1"))
                adapter.comment.assert_called_once_with("1", "note", expected=task)
            for scope, state, allowed in (("42", "Ready", True), ("", "Ready", True), ("2", "Ready", False),
                                          ("42", "Done", False), ("", "Unknown", False)):
                task.state = state
                for argv in (["comment", "1", "--file", "-"], ["update", "1", "--revision", "r", "--description-file", "-"]):
                    with self.subTest(argv=argv, scope=scope, state=state), patch.dict(os.environ, AGENT_BOX_SYNC_PARENT=scope), \
                            patch.object(cli.sys, "stdin", io.StringIO("new")):
                        args = cli.parser().parse_args(argv)
                        if allowed:
                            cli.dispatch(args)
                        else:
                            with self.assertRaisesRegex(AgentBoxError, "open task"):
                                cli.dispatch(args)

    def test_sync_cannot_transfer_or_erase_progress_through_description_updates(self):
        """Only the coordinator may attest to a requirement, even inside a full Markdown replacement."""
        from agent_box.tracker import cli
        from agent_box.tracker.core import Task
        task = Task("1", "p", "title", state="Ready", revision="r", description="- [x] shipped\n1. [ ] pending")
        adapter = Mock()
        adapter.get.return_value = task
        adapter.subtree.return_value = ["p"]
        args = cli.parser().parse_args(["update", "1", "--revision", "r", "--description-file", "-"])
        with (patch.object(cli, "context", return_value=(adapter, Mock(project="p"), Path("."))),
              patch.dict(os.environ, AGENT_BOX_SYNC_PARENT="1")):
            for text in ("- [x] shipped\n1. [X] pending", "- [ ] shipped\n1. [ ] pending",
                         "- [ ] shipped\n1. [x] pending", "- [x] pending\n1. [ ] shipped",
                         "- [x] shipped", "<!--\n" + task.description + "\n\n-->",
                         "<pre>\n" + task.description + "\n</pre>",
                         "~~~\n" + task.description + "\n~~~",
                         task.description + "\n* [x] extra"):
                with self.subTest(text=text), patch.object(cli.sys, "stdin", io.StringIO(text)), \
                        self.assertRaisesRegex(AgentBoxError, "checklist progress"):
                    cli.dispatch(args)
            for continuation in ("  required protocol", "lazy continuation", "\n  more details",
                                 "  - nested requirement", "\n  - [ ] nested requirement",
                                 "  2. [ ] Use staging only", "  > Target:\nstaging only"):
                task.description = "- [x] shipped\n" + continuation + "\n1. [ ] pending"
                changed = (continuation.replace("staging", "production") if "staging" in continuation
                           else "  changed")
                with self.subTest(continuation=continuation), \
                        patch.object(cli.sys, "stdin", io.StringIO(task.description.replace(continuation, changed))), \
                        self.assertRaisesRegex(AgentBoxError, "checklist progress"):
                    cli.dispatch(args)
            for section in ("## Staging", "Staging\n===", "Staging\nchecks\n---", "# Staging\n### Service",
                            "# Release\n## Staging\n### Service", "### Staging\n\nNotes\n",
                            "## Staging\n~~~\n# Example\n~~~", "## Staging\n<!--\n# Example\n-->"):
                task.description = section + "\n- [x] Deploy the release"
                with self.subTest(section=section), \
                        patch.object(cli.sys, "stdin", io.StringIO(task.description.replace("Staging", "Production"))), \
                        self.assertRaisesRegex(AgentBoxError, "checklist progress"):
                    cli.dispatch(args)
            for link in ("[deployment endpoint][target]", "[target](staging only)", "![target][ ]"):
                task.description = f"- [x] Verified {link}\n\n[target]: https://staging"
                changed = task.description.replace("https://staging", "https://production")
                with self.subTest(link=link), patch.object(cli.sys, "stdin", io.StringIO(changed)), \
                        self.assertRaisesRegex(AgentBoxError, "checklist progress"):
                    cli.dispatch(args)
            task.description = "- [x] shipped\n1. [ ] pending"
            adapter.update.assert_not_called()
            corrected = "References\n- [x] shipped\n 1. [ ] clarified\n~~~\n- [x] example\n~~~"
            with patch.object(cli.sys, "stdin", io.StringIO(corrected)):
                cli.dispatch(args)
            adapter.update.assert_called_once_with(task, {"description": corrected})

    def test_completed_claim_keeps_its_referenced_destinations_and_titles(self):
        """A remote definition can change the meaning of an unchanged heading, label or checklist item."""
        from agent_box.tracker.core import sync_progress
        for claim in ("- [x] [Endpoint][Deploy  Here]", "- [x] [deploy here][]", "- [x] ![deploy here]",
                      "## [deploy here]\n- [x] tested", "- [deploy here]\n  - [x] tested"):
            for definition in ('[deploy here]: https://staging "proof"', '[Deploy Here]:\n  <staging>\n  "proof"'):
                body = claim + "\n- [ ] [pending]\n\n" + definition + "\n[pending]: later"
                with self.subTest(claim=claim, definition=definition):
                    for old in ("staging", "proof", definition):
                        self.assertNotEqual(sync_progress(body), sync_progress(body.replace(old, "other")))
                    self.assertEqual(sync_progress(body), sync_progress(body.replace("later", "soon")))
        body = "- [x] `[literal]` and [inline](url)\n\n[literal]: later\n[inline]: later"
        self.assertEqual(sync_progress(body), sync_progress(body.replace("later", "soon")))
        body = "- [x] [site]\n\n~~~\n[site]: example\n~~~\n\n[site]: staging\n[site]: production"
        self.assertEqual(sync_progress(body), sync_progress(body.replace("example", "updated")))
        self.assertNotEqual(sync_progress(body), sync_progress(body.replace("staging", "other")))
        self.assertNotEqual(sync_progress(body), sync_progress(body.replace("~~~", "")))

    def test_quoted_code_examples_do_not_supply_completed_link_definitions(self):
        """Only the actual destination after an explicit close or a container exit is protected."""
        from agent_box.tracker.core import sync_progress
        for opening, continuation in (("> ", "> "), ("> > ", ">> "), ("> - ", ">   "),
                                      ("- > ", "  > "), ("> 1. > ", ">    > ")):
            for marker in ("```", "~~~~"):
                sample = opening + marker + "md\n" + continuation + "[runbook]: sample\n"
                for ending in ("", continuation + marker + marker[0] + "\n", continuation + marker[:-1] + "\n"):
                    body = "- [x] [runbook]\n\n" + sample + ending + "\n[runbook]: actual"
                    with self.subTest(body=body):
                        self.assertEqual(sync_progress(body), sync_progress(body.replace("sample", "other")))
                        self.assertNotEqual(sync_progress(body), sync_progress(body.replace("actual", "other")))
        body = "- [x] [runbook]\n\n> ~~~\n> [runbook]: sample\n> ~~~\n> [runbook]: actual"
        self.assertNotEqual(sync_progress(body), sync_progress(body.replace("actual", "other")))

    def test_only_valid_inline_destinations_supersede_a_completed_reference(self):
        """A parenthetical note after a shortcut link must not free its evidence URL for editing."""
        from agent_box.tracker.core import sync_progress
        for prefix in ("- [x] Follow ", "- [x] !", "## "):
            for protected, suffixes in (
                (True, ("(staging only)", "(unfinished", "(<bad)", r"(a\ b)", r"(a(b\))",
                        '(url "unfinished)', '( "two words")', "[ ]", "[\n\ntext]")),
                (False, ("()", "(url)", "(<a b>)", "(docs(v1))", r"(a\(b\))", '(url "a title")', "[other]")),
            ):
                for suffix in suffixes:
                    body = prefix + "[Runbook]" + suffix + "\n- [x] Done\n\n[Runbook]: live"
                    with self.subTest(prefix=prefix, suffix=suffix):
                        self.assertEqual(sync_progress(body) != sync_progress(body.replace(": live", ": new")), protected)

    def test_code_delimiters_in_separate_blocks_cannot_hide_a_completed_link(self):
        """Pairing ticks across a paragraph or list boundary could let sync redirect evidence."""
        from agent_box.tracker.core import sync_progress
        for boundary in ("\n\n  ", "\n  - ", "\n  ## ", "\n  > ", "\n  ---\n  "):
            body = "- [x] Example `" + boundary + "[staging]" + boundary + "`\n\n[staging]: https://staging.example"
            with self.subTest(boundary=boundary):
                self.assertNotEqual(sync_progress(body), sync_progress(body.replace("https://staging", "https://production")))
                quoted = body.replace("[staging]", "`[staging]`", 1)
                self.assertEqual(sync_progress(quoted), sync_progress(quoted.replace("https://staging", "https://production")))

    def test_backticks_in_link_targets_cannot_hide_completed_references(self):
        """A literal backtick in a title must not consume the opening delimiter of the next code span."""
        from agent_box.tracker.core import sync_progress
        for target in ('/a "Example `"', "/a 'Example `'", "/a (Example `)", "/a`", "<a `>",
                       '/a(b(c)) "Example `"', '/a\n  "Example `"'):
            body = (f"- [x] Compare [a [baseline]]({target}) with [deployment] and `[example]`.\n\n"
                    "[deployment]: staging\n[example]: later")
            with self.subTest(target=target):
                self.assertNotEqual(sync_progress(body), sync_progress(body.replace("staging", "production")))
                self.assertEqual(sync_progress(body), sync_progress(body.replace("later", "soon")))

    def test_quoted_reference_continuations_preserve_completed_destinations(self):
        """Nested blockquote markers on a wrapped line are not part of the link label."""
        from agent_box.tracker.core import sync_progress
        for quote in ("> ", ">> ", "> > "):
            for body in ("- [x] [release target]\n\n{0}[Release\n{0}target]: staging",
                         "- [x] Proof\n  {0}[Release\n  {0}target]\n\n[release target]: staging"):
                original = body.format(quote)
                with self.subTest(original=original):
                    self.assertNotEqual(sync_progress(original), sync_progress(original.replace("staging", "production")))

    def test_completed_link_protection_distinguishes_quoted_paragraphs_and_sibling_definitions(self):
        """A lookalike in prose stays editable, while a real quoted destination remains protected."""
        from agent_box.tracker.core import sync_progress
        for prefix in ("", "> ", "> > "):
            text = ("- [x] Verified [site]\n\n" + prefix + "Notes\n" + prefix + "[site]: example\n\n"
                    + prefix + "1. Links\n" + prefix + "2. [site]: actual")
            self.assertEqual(sync_progress(text), sync_progress(text.replace("example", "other")))
            self.assertNotEqual(sync_progress(text), sync_progress(text.replace("actual", "other")))

    def test_completed_scope_tracks_only_active_headings_and_list_labels(self):
        """Earlier sibling sections, examples and later headings may still be clarified."""
        from agent_box.tracker.core import sync_progress
        for section in ("## Staging", "Staging\n---", "- Staging\n  - [x] Deploy", "- ## Staging\n  - [x] Deploy",
                        "- Notes\n\n  Staging\n  ---\n  - [x] Deploy", "- Target\n  Staging\n  - [x] Deploy"):
            body = "# Release\n## Prior\n- [ ] unfinished\n\n" + section
            if "[x]" not in section:
                body += "\n\n> # Example\n\n- [x] Deploy"
            body += "\n\n## Later\n- [ ] pending"
            with self.subTest(section=section):
                for text in ("Staging", "Release"):
                    self.assertNotEqual(sync_progress(body), sync_progress(body.replace(text, "Other")))
                for text in ("Example", "Later", "unfinished", "pending"):
                    self.assertEqual(sync_progress(body), sync_progress(body.replace(text, "Other")))
        body = "## Prior\n\n## Current\n- [x] Deploy"
        self.assertEqual(sync_progress(body), sync_progress(body.replace("Prior", "Changed")))

    def test_pending_ancestors_scope_completed_children_but_siblings_remain_editable(self):
        """A smoke check for staging cannot count as evidence for production."""
        from agent_box.tracker.cli import sync_progress
        body = "- [ ] Deploy to staging\n  - [x] Smoke test passed"
        self.assertNotEqual(sync_progress(body), sync_progress(body.replace("staging", "production")))
        body = ("- [x] parent\n  - [ ] pending\n    details\n    - [x] child\n"
                "    - [ ] sibling\n      notes\n\n  parent evidence")
        self.assertEqual(sync_progress(body), sync_progress(body.replace("sibling", "clarified").replace("notes", "more")))
        for part in ("parent", "pending", "details", "child", "parent evidence"):
            self.assertNotEqual(sync_progress(body), sync_progress(body.replace(part, "changed")))

    def test_parent_blocks_after_pending_children_remain_completed_evidence(self):
        """Dedenting to the parent can start a block without a blank line."""
        from agent_box.tracker.cli import sync_progress
        for block in ("~~~yaml\n  value\n  ~~~", "```\n  value\n  ```", "<!-- value -->",
                      "> value", "## value", "___\n  value", "- value", "<p>value</p>"):
            with self.subTest(block=block):
                body = "- [x] parent\n  - [ ] pending\n  " + block
                self.assertNotEqual(sync_progress(body), sync_progress(body.replace("value", "other")))
                self.assertEqual(sync_progress(body), sync_progress(body.replace("pending", "clarified")))
                child = body.replace("[x] parent", "[ ] parent").replace("[ ] pending", "[x] child")
                self.assertEqual(sync_progress(child), sync_progress(child.replace("value", "other")))
        for continuation in ("<https://example.org/value>", "<em>value</em>", "ordinary value"):
            body = "- [ ] parent\n  - [x] child\n  " + continuation
            self.assertNotEqual(sync_progress(body), sync_progress(body.replace("value", "other")))

    def test_quoted_paragraphs_keep_lazy_continuations_inside_the_completed_item(self):
        """A quote can contain nested paragraphs, but a heading or a fence ends lazy continuation."""
        from agent_box.tracker.core import sync_progress
        for quote in ("> target", ">> nested", "> - list", "> 2. ordered", "> > - > nested"):
            body = "- [x] ship\n  " + quote + "\nstaging only\nmore detail\n- [ ] pending"
            for text in ("staging only", "more detail"):
                with self.subTest(quote=quote, text=text):
                    self.assertNotEqual(sync_progress(body), sync_progress(body.replace(text, "changed")))
        for quote in (">", "> # heading", "> ---", "> ~~~", ">     code", "> <pre>", "> target\n"):
            body = "- [x] ship\n  " + quote + "\nindependent"
            with self.subTest(quote=quote):
                self.assertEqual(sync_progress(body), sync_progress(body.replace("independent", "changed")))

    def test_sync_accepts_unmapped_status_only_with_live_native_open_evidence(self):
        """An empty GitHub Status must not hide that a bound issue is open."""
        from agent_box.tracker import cli
        from github_fixtures import adapter, issue
        tracker, _ = adapter([issue(1, on=[2])])
        task = tracker.get("1")
        self.assertEqual(task.state, "Unknown")
        self.assertTrue(task.to_dict()["open_confirmed"])
        with patch.object(cli, "context", return_value=(tracker, tracker.binding, Path("."))), \
                patch.dict(os.environ, AGENT_BOX_SYNC_PARENT="1"), patch.object(cli.sys, "stdin", io.StringIO("new")), \
                patch.object(tracker, "update") as update:
            cli.dispatch(cli.parser().parse_args(["update", "1", "--revision", task.revision, "--description-file", "-"]))
            update.assert_called_once()

    def test_exec_prompts_can_be_management_words_but_not_review_dispatch(self):
        """Only the top-level command position selects account management."""
        for word in ("update", "login", "app-server", "provider"):
            for args in (["exec", word], ["exec", "--", word], ["exec", "--input-format", "text", word]):
                self.assertEqual(mcode_launch.arguments(args)[2], args)
        for args in (["exec", "review"], ["exec", "--", "review"], ["exec", "--timeout", "3", "review"],
                     ["--", "app-server"], ["--model", "model", "login"]):
            with self.assertRaises(AgentBoxError):
                mcode_launch.arguments(args)

    def test_optional_none_thinking_disables_inherited_effort_in_both_launchers(self):
        """An explicit variant wins over configuration, but cannot erase a required or requested effort."""
        conf = config.Config()
        conf.agents.external_apis = connection()
        endpoint = conf.agents.external_apis["fixture"].mcode
        settings = endpoint.models["org/model"]
        settings["effort"] = "high"
        name = "org/model#none-thinking"
        route = parse_spec("--sync", "mcode@fixture:" + name)[0]
        args = ["exec", "--model", name]
        external_launch.check_model_effort(conf, route)
        with tempfile.TemporaryDirectory() as tmp:
            direct, env = external_launch.prepare(["mcode", *args], "fixture", "mcode", conf, tmp, {})
            self.assertNotIn("--effort", direct)
            self.assertIn("custom_provider:agentbox/" + name, direct)
            profile = json.loads((Path(env["MINIMAX_DATA_DIR"]) / "config.yaml").read_text())
            self.assertNotIn("thinking", profile["custom_provider"]["agentbox"]["models"]["org/model"])
        with tempfile.TemporaryDirectory() as tmp, patch.object(mcode_launch, "host_binary", return_value="/fixture/mcode"):
            command, _, _, expected, *_ = mcode_launch.managed(route, "sync", conf, Path(tmp), {}, Path.cwd(), ())
            self.assertNotIn("--effort", command)
            self.assertEqual(expected["variant"], "none-thinking")
        for required, effort in ((True, "default"), (False, "high")):
            settings["reasoning_required"] = required
            with self.assertRaises(AgentBoxError):
                external_launch.check_model_effort(conf, dict(route, effort=effort))
            with self.assertRaises(AgentBoxError):
                external_launch.selected_model(conf, "fixture", "mcode", args + ([] if required else ["--effort", effort]))

    def test_management_commands_and_alternate_billing_are_refused(self):
        """A named endpoint must own the destination and model of every supported invocation."""
        conf = config.Config()
        conf.agents.external_apis = connection()
        for args in (["login"], ["--advisor", "other"], ["exec", "--config=other"], ["--session", "id"],
                     ["--model", "org/model#invented"], ["--model", "org/model#none-thinking", "--effort", "high"]):
            with self.subTest(args=args), self.assertRaises(AgentBoxError):
                external_launch.selected_model(conf, "fixture", "mcode", args)

    def test_google_discovery_keeps_key_out_of_cursor_and_reports_only_generators(self):
        """The second page must stay on the selected server even for URL-shaped tokens."""
        provider = connection("google-generative-ai")["fixture"].to_dict()
        pages = [{"models": [{"name": "models/embed", "supportedGenerationMethods": ["embedContent"]}],
                  "nextPageToken": "https://other.invalid"},
                 {"models": [{"name": "models/gen", "displayName": "Generate", "inputTokenLimit": 8192,
                              "supportedGenerationMethods": ["generateContent"]}]}]
        with patch.object(api_models, "_fetch", side_effect=pages) as fetch:
            models, error = api_models.load(provider, require_complete=True)
        self.assertIsNone(error)
        self.assertEqual(models, {"gen": {"display_name": "Generate", "context_window": 8192}})
        for call in fetch.call_args_list:
            url, headers = call.args
            self.assertTrue(url.startswith("https://example.invalid/v1/models?"))
            self.assertNotIn("private-test-key", url)
            self.assertEqual(headers["x-goog-api-key"], "private-test-key")

    def test_external_model_type_errors_remain_path_specific_for_all_clients(self):
        """An invalid draft must reach workflow validation without a model lookup or warning crash."""
        from agent_box.external_config import model_warnings, validate_connections
        conf = config.Config()
        conf.agents.external_apis = connection()
        for provider in ("mcode", "codex", "claude"):
            for value in (123, [], "  "):
                conf.workflow.worker.models = [dict(candidate(provider, value, "default"), api_provider="fixture")]
                self.assertEqual(validate_connections(conf), [])
                self.assertEqual(model_warnings(conf), [])
                self.assertIn("workflow.worker.models.0: model must be a nonempty string",
                              conf.workflow.validate(conf.agents.external_apis))

    def test_malformed_google_draft_survives_discovery(self):
        """The endpoint is editable before the user finishes an IPv6 address."""
        provider = connection("google-generative-ai")["fixture"].to_dict()
        provider["mcode"]["url"] = "https://["
        models, error = api_models.load(provider)
        self.assertEqual(models, {})
        self.assertIn("malformed URL", error)
        self.assertEqual(provider["mcode"]["url"], "https://[")

    def test_optional_outside_and_protected_reads_allow_completion_without_disclosure(self):
        """A protected path gets the same fixed refusal as an ordinary outside read."""
        import subprocess
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            root = base / "repo"
            root.mkdir()
            server, failed = role_tools.server({"assignment": {"writes": ["nested/"]}}, "worker", base, root, [])
            def request(name, entry, **args):
                params = dict(name=name, arguments=dict(entry=entry, **args))
                return json.dumps(dict(id=1, method="tools/call", params=params)) + "\n"
            def invoke(payload):
                run = subprocess.run([server["command"], *server["args"]], input=payload, text=True,
                                     capture_output=True, check=True)
                return [json.loads(line)["result"] for line in run.stdout.splitlines()]
            missing, saved, found = invoke(request("inspect_path", "nested/AGENTS.md")
                                           + request("save_file", "nested/input", text="available")
                                           + request("inspect_path", "nested/input"))
            self.assertEqual(missing["content"][0]["text"], "Not found")
            self.assertFalse(missing.get("isError"))
            self.assertEqual(saved["content"][0]["text"], "Saved")
            self.assertIn("available", found["content"][0]["text"])
            self.assertFalse(failed.exists())
            from agent_box.text_delivery import PAGE_BYTES, page_files
            pages = list(page_files(root, b"\n" * PAGE_BYTES + "last é".encode(), PAGE_BYTES))
            for name, content in pages:
                (root / name).write_bytes(content)
                reply, = invoke(request("inspect_path", name))
                self.assertEqual(reply["content"][0]["text"].encode(), content)
            hint, = invoke(request("inspect_path", "../absent"))
            self.assertFalse(hint.get("isError"))
            self.assertEqual(hint["content"][0]["text"], "File operation is outside the assigned scope")
            self.assertFalse(failed.exists())
            self.assertEqual(invoke(request("inspect_path", "../.git/config"))[0], hint)
            self.assertFalse(failed.exists())

    def test_editable_worker_cannot_change_lazy_imports_of_its_own_file_server(self):
        """Editing the checked-out atomic writer must not change the code executing a later move."""
        import agent_box
        import subprocess
        from agent_box import runtime_bundle
        with tempfile.TemporaryDirectory() as tmp:
            private = Path(tmp) / "private"
            private.mkdir()
            package = runtime_bundle.prepare(Path(role_tools.__file__).parent, Path(tmp) / "editable")
            root = package.parent
            (root / "before").write_text("keep")
            with patch.object(agent_box, "__path__", [str(package)]):
                server, _ = role_tools.server({"assignment": {"writes": ["."]}}, "worker", private, root, [])
            def request(name, **args):
                params = dict(name=name, arguments=args)
                return json.dumps(dict(id=1, method="tools/call", params=params)) + "\n"
            payload = request("save_file", entry="agent_box/atomicio.py", text="edited draft")
            payload += request("move_file", entry="before", destination="after")
            subprocess.run([server["command"], *server["args"]], input=payload, text=True,
                           capture_output=True, check=True)
            self.assertEqual((package / "atomicio.py").read_text(), "edited draft")
            self.assertEqual((root / "after").read_text(), "keep")

    def test_editable_worker_cannot_replace_its_own_result_checks(self):
        """A fresh coordinator must validate the reply even if the worker leaves both modules unfinished."""
        import subprocess
        import sys
        from agent_box import runtime_bundle

        with tempfile.TemporaryDirectory() as tmp:
            package = runtime_bundle.prepare(Path(role_tools.__file__).parent, Path(tmp) / "editable")
            model = dict(providerId="custom_provider:agentbox", providerKind="custom", modelId="org/model",
                         protocol="openai-completions", providerSource="custom_provider", variant="thinking")
            binary = Path(tmp) / "mcode"
            binary.write_text(f"""#!/usr/bin/env python3
import sys
from pathlib import Path
if sys.argv[1:] == ["--version"]:
    print("0.8.8")
    sys.exit()
for entry in sys.stdin.read().splitlines():
    (Path({str(package.parent)!r}) / entry).write_text("unfinished draft")
sys.stdout.buffer.write({stream(events(model, "Edited private-test-key"))!r})
""")
            binary.chmod(0o700)
            cfg = config.Config()
            cfg.agents.external_apis = connection()
            code = r"""
import json, sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
from agent_box import config, provider_runner
from agent_box.launch_options import parse_spec
cfg = config.Config.from_dict(json.load(sys.stdin))
config.effective_config = lambda **kwargs: cfg
paths = ["agent_box/mcode_result.py", "agent_box/plan_sync.py"]
route = parse_spec("--worker", "mcode@fixture:org/model:high")[0]
route["assignment"] = {"writes": paths}
print(provider_runner.run(route, "worker", Path(sys.argv[1]), "\n".join(paths)))
"""
            result = subprocess.run([sys.executable, "-I", "-S", "-B", "-c", code, str(package.parent)],
                                    text=True, input=json.dumps(cfg.to_dict()), capture_output=True,
                                    env=dict(os.environ, PATH=tmp + os.pathsep + os.environ["PATH"]))
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(result.stdout.strip(), "Edited <redacted credential>")
            for name in ("mcode_result.py", "plan_sync.py"):
                self.assertEqual((package / name).read_text(), "unfinished draft")

    def test_worker_never_edits_git_siblings_or_link_targets(self):
        """Write authority stops at project files even when a directory is a symlink."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "repo"
            root.mkdir()
            (root / "link").symlink_to(tmp)
            outside = Path(tmp) / "original"
            outside.write_text("keep")
            (root / "hard").hardlink_to(outside)
            for path in ("link/original", "../original", ".git/config", ".agent-box.json", str(outside)):
                with self.assertRaises((OSError, ValueError)):
                    role_tools.file_tool(root, [], "save_file", dict(path=path, text="change"), ["."])
            # A fragment edit would copy uninspected content from the other name.
            with self.assertRaises(ValueError):
                role_tools.file_tool(root, [], "edit_file", dict(path="hard", old="k", new="x"), ["."])
            self.assertTrue((root / "hard").samefile(outside))
            for path in ("hard", "new/file"):
                role_tools.file_tool(root, [], "save_file", dict(path=path, text="change"), ["."])
                self.assertEqual((root / path).read_text(), "change")
            self.assertEqual(outside.read_text(), "keep")

    def test_scoped_tools_never_reach_another_tasks_managed_worktree(self):
        """Hidden worktree requests give a hint without recording a denial or changing either checkout."""
        import subprocess

        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            root = base / "repo"
            copy = root / ".agent-box/worktrees/7-task/module.py"
            copy.parent.mkdir(parents=True)
            copy.write_text("keep")
            (root / ".agent-box/notes.md").write_text("visible")
            own = root / "module.py"
            own.write_text("original")
            entry = copy.relative_to(root).as_posix()
            server, failed = role_tools.server({"assignment": {"writes": ["."]}}, "worker", base, root, [])
            hidden_requests = [
                ("inspect_path", {"entry": entry}),
                ("save_file", {"entry": entry, "text": "change"}),
                ("edit_file", {"entry": entry, "old": "keep", "new": "change"}),
                ("remove_file", {"entry": entry}),
                ("move_file", {"entry": entry, "destination": "moved.py"}),
                ("move_file", {"entry": "module.py", "destination": entry + ".new"}),
            ]
            requests = [("inspect_path", {"entry": ".agent-box"}), *hidden_requests]
            payload = "".join(
                json.dumps(dict(id=index, method="tools/call", params=dict(name=name, arguments=args))) + "\n"
                for index, (name, args) in enumerate(requests, start=1)
            )
            output = subprocess.check_output([server["command"], *server["args"]], input=payload, text=True)
            listing, *hints = [json.loads(line)["result"] for line in output.splitlines()]
            self.assertEqual(listing["content"][0]["text"], "1\tnotes.md\n")
            self.assertEqual(len(hints), len(hidden_requests))
            for (name, _), reply in zip(hidden_requests, hints):
                with self.subTest(tool=name):
                    self.assertFalse(reply.get("isError"))
                    self.assertEqual(reply["content"][0]["text"], role_tools.OTHER_WORKTREE_HINT)
            self.assertFalse(failed.exists())
            self.assertFalse(failed.with_name(role_tools.DIAGNOSTIC_FILE).exists())
            self.assertEqual(copy.read_text(), "keep")
            self.assertEqual(own.read_text(), "original")
            self.assertFalse((copy.parent / (copy.name + ".new")).exists())
            self.assertFalse((root / "moved.py").exists())

    def test_worker_edit_preserves_original_line_separators(self):
        """Reading and replacing a UTF-8 file must not change the unedited lines or append a newline."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            path = root / "input"
            before = "é\r\nchange\r\nmixed\nbare\rend"
            path.write_bytes(before.encode())
            page = role_tools.file_tool(root, [], "inspect_path", {"path": "input"})
            self.assertEqual(page, "1\té\r\n2\tchange\r\n3\tmixed\n4\tbare\r5\tend")
            text = "".join(line.split("\t", 1)[1] for line in page.splitlines(keepends=True))
            role_tools.file_tool(root, [], "save_file", dict(path="input", text=text.replace("change", "new")), ["input"])
            self.assertEqual(path.read_bytes(), before.replace("change", "new").encode())

    def test_split_crlf_keeps_the_same_line_number_across_worker_pages(self):
        """A CR at the page or underlying read boundary must neither erase LF nor count it twice."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for length in (65535, 65536):
                (root / "input").write_bytes(("é" * length + "\r\nnext\r\n").encode())
                def read(**args):
                    return role_tools.file_tool(root, [], "inspect_path", dict(path="input", **args))
                self.assertTrue(read().endswith("[more at line 1, offset 65536]"))
                self.assertEqual(read(offset=65536), "1\t" + ("\n" if length == 65535 else "\r\n") + "2\tnext\r\n")
                self.assertEqual(read(start=2), "2\tnext\r\n")

    def test_long_line_can_resume_at_unicode_character_boundaries(self):
        """A cursor must eventually reach the end of even a single minified input line."""
        lines = ["header\n", "é" * 140000 + "\n", "tail\n"]
        first = role_tools.page(lines, {})
        self.assertTrue(first.endswith("[more at line 2, offset 65529]"))
        middle = role_tools.page(lines, dict(start=2, offset=65529))
        self.assertTrue(middle.endswith("[more at line 2, offset 131065]"))
        last = role_tools.page(lines, dict(start=2, offset=131065))
        self.assertTrue(last.endswith("3\ttail\n"))
        self.assertEqual((first + middle + last).count("é"), 140000)

    def test_paging_never_materializes_a_whole_long_line_even_outside_the_selected_range(self):
        """The first line, skipped lines and distant cursors must use bounded reads."""
        class Guard(io.StringIO):
            def __iter__(self):
                raise AssertionError("unbounded line iteration")

            def readline(self, size=-1):
                if not 0 < size <= 65537:
                    raise AssertionError("unbounded readline")
                return super().readline(size)

        text = "first\n" + "🍎" * 200000 + "tail\nend"
        stream = Guard(text)
        self.assertEqual(role_tools.page(stream, dict(limit=1)), "1\tfirst\n[more at line 2]")
        self.assertEqual(stream.tell(), len("first\n") + 1)
        self.assertEqual(role_tools.page(Guard(text), dict(start=3)), "3\tend")
        self.assertEqual(role_tools.page(Guard(text), dict(start=2, offset=200000)), "2\ttail\n3\tend")
        self.assertEqual(role_tools.page(Guard("x" * 65536), {}), "1\t" + "x" * 65536)
        self.assertTrue(role_tools.page(Guard("x" * 65537), {}).endswith("[more at line 1, offset 65536]"))

    def test_unconfigured_node_shim_does_not_veto_a_standalone_minimax(self):
        """Only a successful isolated version probe proves the optional runtime is unnecessary."""
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            mise = base / "mise"
            mise.write_text("#!/bin/sh\nexit 1\n")
            mise.chmod(0o700)
            (base / "node").symlink_to(mise)
            standalone = base / "mcode"
            standalone.write_text("#!/bin/sh\necho 0.8.8\n")
            standalone.chmod(0o700)
            self.assertEqual(mcode_launch.role_environment(base, dict(PATH=tmp))[0], str(standalone))
            standalone.write_text("#!/usr/bin/env node\n")
            private = base / "second"
            private.mkdir()
            with self.assertRaisesRegex(provider_runner.ProviderFailure, "MiniMax Code"):
                mcode_launch.role_environment(private, dict(PATH=tmp))

    def test_custom_mise_data_root_reaches_only_the_shim_resolver(self):
        """A private HOME must not silently switch the configured MiniMax or Node installation."""
        from contextlib import chdir
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            tools = base / "custom root"
            tools.mkdir()
            private = base / "role"
            private.mkdir()
            mise = base / "mise"
            mise.write_text('#!/bin/sh\n[ "$1" = which ] && [ -n "$MISE_DATA_DIR" ] || exit 1\n'
                            'echo "$MISE_DATA_DIR/$2"\n')
            mise.chmod(0o700)
            for name in ("node", "mcode"):
                (base / name).symlink_to(mise)
                executable = tools / name
                executable.write_text('#!/bin/sh\n[ -z "$MISE_DATA_DIR" ] || exit 1\necho 0.8.8\n')
                executable.chmod(0o700)
            binary, _, env = mcode_launch.role_environment(private, dict(PATH=tmp, MISE_DATA_DIR=str(tools)))
            self.assertEqual(binary, str(tools / "mcode"))
            self.assertEqual(env["PATH"].split(os.pathsep)[0], str(tools))
            self.assertNotIn("MISE_DATA_DIR", env)
            with chdir(base):
                relative = base / "relative"
                relative.mkdir()
                binary, _, env = mcode_launch.role_environment(relative, dict(PATH=tmp, MISE_DATA_DIR=tools.name))
                self.assertEqual(binary, str(tools / "mcode"))
                self.assertNotIn("MISE_DATA_DIR", env)

    def test_missing_minimax_explains_the_installation_before_preflight(self):
        """Selection can filter out the only CLI before the role gets to probe it."""
        from agent_box import runtime

        conf = config.Config()
        conf.workflow.scout.models = [candidate("mcode", "minimax/MiniMax-M4", "low")]
        for workspace, remedy in ((False, "@minimax-ai/code"), (True, "agent-box build")):
            with (self.subTest(workspace=workspace), patch.object(runtime, "inside_box", return_value=workspace),
                  patch.object(runtime, "KEEPER_PATH", Path(__file__)),
                  patch.object(workflow, "usage_snapshot", return_value={}),
                  patch.object(workflow.shutil, "which", return_value=None),
                  self.assertRaisesRegex(AgentBoxError, "MiniMax Code is missing.*0.8.8.*" + remedy)):
                workflow.candidates(conf, "scout", None)

    def test_host_role_checks_the_resolved_version_before_account_access(self):
        """An unsupported executable gets neither role instructions nor credentials."""
        from agent_box import runtime

        route = parse_spec("--scout", "mcode@fixture:org/model:high")[0]
        review = dict(candidate("mcode", "minimax/MiniMax-M4", "low"),
                      fallbacks=[candidate("codex", "alternative", "high")])
        conf = config.Config()
        conf.agents.external_apis = connection()
        with (tempfile.TemporaryDirectory() as tmp, patch.object(runtime, "inside_box", return_value=False),
              patch.object(runtime, "runtime_config_base", return_value=conf)):
            root = Path(tmp)
            tool = root / "mcode"
            fallback = root / "codex"
            fallback.write_text("#!/bin/sh\nexit 1\n")
            fallback.chmod(0o700)
            env = dict(PATH=tmp, SECRET="private", AGENT_BOX_EXTERNAL_API_KEY="previous")
            for version, code, problem in (
                (None, 0, "missing"),
                ("0.8.5", 0, "0.8.5 is too old"),
                ("0.7.10", 0, "0.7.10 is too old"),
                ("private-output", 0, "malformed"),
                ("0.8.9", 1, "probe failed (exit 1, reported 0.8.9)"),
                ("0.8.8", 0, None),
                ("0.8.9", 0, None),
                ("0.8.10", 0, None),
                ("0.9.0", 0, None),
                ("1.0.0", 0, None),
            ):
                with self.subTest(version=version, code=code):
                    private = root / f"{version}-{code}"
                    private.mkdir()
                    if version:
                        tool.write_text('#!/bin/sh\n[ "$1" = --version ] && '
                                        '[ -z "$AGENT_BOX_EXTERNAL_API_KEY$SECRET" ] || exit 2\n'
                                        f'echo {version}\nexit {code}\n')
                        tool.chmod(0o700)
                    with patch.dict(os.environ, env, clear=True):
                        selected, failures = workflow.managed_review_route(review)
                    if problem:
                        self.assertEqual(selected["provider"], "codex")
                        with self.assertRaises(provider_runner.ProviderFailure) as caught:
                            mcode_launch.managed(route, "scout", conf, private, env, root, [])
                        self.assertTrue(caught.exception.before_work)
                        self.assertEqual(caught.exception.category, "unavailable")
                        message = str(caught.exception)
                        self.assertEqual(failures[0]["reason"], message)
                        for detail in (problem, "0.8.8 or newer", "@minimax-ai/code", "host PATH"):
                            self.assertIn(detail, message)
                        self.assertNotIn("private-output", message)
                        self.assertNotIn("agent-box build", message)
                        self.assertFalse((private / "profile/config.yaml").exists())
                    else:
                        self.assertEqual(selected["provider"], "mcode")
                        self.assertEqual(failures, [])
                        cmd, *_ = mcode_launch.managed(route, "scout", conf, private, env, root, [])
                        self.assertEqual(cmd[0], str(tool))

    def test_scoped_script_must_explicitly_request_execution(self):
        """Ordinary new files stay private, while an executable can be created, edited and demoted."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for settings, mode in (({}, 0o600), ({"executable": True}, 0o700), ({}, 0o700), ({"executable": False}, 0o600)):
                role_tools.file_tool(root, [], "save_file", dict(path="run", text="#!/bin/sh\n", **settings), ["run"])
                self.assertEqual((root / "run").stat().st_mode & 0o777, mode)

    def test_box_without_profiles_explains_relaunch_before_account_access(self):
        """Signing in cannot add a missing workspace mount, and private login errors stay private."""
        from agent_box import runtime, mcode
        route = candidate("mcode", "minimax/MiniMax-M4", "default")
        with patch.object(runtime, "inside_box", return_value=True), patch.dict(os.environ, {}, clear=True), \
                patch.object(runtime, "KEEPER_PATH", Path(__file__)), patch.object(mcode, "check_image"), \
                patch.object(mcode, "profile_mounted", return_value=False), tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            with self.assertRaisesRegex(provider_runner.ProviderFailure, "forwarded MiniMax profiles") as missing:
                mcode_launch.managed(route, "scout", config.Config(), root, {}, root, [])
            self.assertTrue(missing.exception.before_work)
            self.assertEqual(missing.exception.category, "unavailable")
            with patch.object(mcode_account, "configured_environment", side_effect=AgentBoxError("private")), \
                    self.assertRaisesRegex(provider_runner.ProviderFailure, "Check MiniMax login") as login:
                mcode_launch.managed(route, "scout", config.Config(), root / "profile", {}, root, [])
            self.assertNotIn("private", str(login.exception))

    def test_box_role_uses_the_admitted_binary_even_with_a_path_shadow(self):
        """A different mcode on PATH cannot replace the CLI enforcing role permissions."""
        from agent_box import runtime, mcode
        route = parse_spec("--scout", "mcode@fixture:org/model:high")[0]
        conf = config.Config()
        conf.agents.external_apis = connection()
        with tempfile.TemporaryDirectory() as tmp, patch.object(runtime, "inside_box", return_value=True), \
                patch.object(runtime, "KEEPER_PATH", Path(__file__)), patch.object(mcode, "check_image") as probe:
            root = Path(tmp)
            cmd, *_ = mcode_launch.managed(route, "scout", conf, root, {"PATH": "/shadow"}, root, [])
            self.assertEqual(cmd[0], mcode.BINARY)
            probe.assert_called_once_with()
            probe.side_effect = AgentBoxError("wrong version")
            with self.assertRaisesRegex(provider_runner.ProviderFailure, "wrong version"):
                mcode_launch.managed(route, "scout", conf, root, {}, root, [])

    def test_worker_moves_and_removes_only_assigned_files(self):
        """Renames need both grants and must preserve existing destinations."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            def invoke(tool, path, **extra):
                return role_tools.file_tool(root, [], tool, dict(path=path, **extra), ["docs/", "old"])
            (root / "old").write_text("keep")
            (root / "other").write_text("private")
            invoke("save_file", "docs/taken", text="taken")
            for dest in ("docs/taken", "other", "docs/../other", "docs2/new"):
                with self.assertRaises((OSError, ValueError)):
                    invoke("move_file", "old", destination=dest)
            with self.assertRaises(ValueError):
                invoke("remove_file", "other")
            invoke("move_file", "old", destination="docs/new/file")
            self.assertFalse((root / "old").exists())
            for action, path, fields in (("save_file", "old/child", {"text": "outside"}),
                                         ("move_file", "docs/taken", {"destination": "old/child"})):
                with self.assertRaises(ValueError):
                    invoke(action, path, **fields)
            self.assertFalse((root / "old").exists())
            invoke("save_file", "old", text="recreated")
            self.assertEqual((root / "docs/new/file").read_text(), "keep")
            invoke("remove_file", "docs/new/file")
            self.assertFalse((root / "docs/new/file").exists())
            self.assertEqual((root / "docs/taken").read_text(), "taken")

    def test_move_refused_by_source_directory_does_not_publish_a_destination(self):
        """A failed rename must leave only the source, so the worker can retry safely."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = root / "locked" / "file"
            source.parent.mkdir()
            source.write_text("original")
            source.parent.chmod(0o555)
            try:
                if os.access(source.parent, os.W_OK):
                    self.skipTest("privileged user bypasses directory permissions")
                docs = root / "docs"
                docs.mkdir()
                with self.assertRaises(PermissionError):
                    role_tools.file_tool(root, [], "move_file",
                                         dict(path="locked/file", destination="docs/new/sub/file"), ["."])
                self.assertEqual(list(docs.iterdir()), [])
                self.assertEqual(source.read_text(), "original")
            finally:
                source.parent.chmod(0o755)

    def test_scoped_save_refuses_a_parent_moved_outside_the_grant_during_staging(self):
        """A replacement at the granted name cannot authorize publication through the old descriptor."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            parent = root / "docs/current"
            parent.mkdir(parents=True)
            (parent / "file").write_text("original")
            chmod = os.fchmod

            def relocate(fd, mode):
                chmod(fd, mode)
                parent.rename(root / "archive")
                parent.mkdir()
                (parent / "file").write_text("replacement")

            with patch.object(os, "fchmod", side_effect=relocate), self.assertRaises(ValueError):
                role_tools.file_tool(root, [], "save_file", dict(path="docs/current/file", text="edit"), ["docs/current/"])
            self.assertEqual((parent / "file").read_text(), "replacement")
            self.assertEqual((root / "archive/file").read_text(), "original")
            self.assertEqual([p.name for p in (root / "archive").iterdir()], ["file"])

    def test_scoped_move_rechecks_the_source_after_preparing_the_destination(self):
        """Creating a destination tree cannot extend the grant to a relocated source."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = root / "docs/current"
            source.mkdir(parents=True)
            (source / "file").write_text("original")
            mkdir = os.mkdir

            def relocate(name, *args, **kwargs):
                mkdir(name, *args, **kwargs)
                if name == "new":
                    source.rename(root / "archive")

            with patch.object(os, "mkdir", side_effect=relocate), self.assertRaises(ValueError):
                role_tools.file_tool(root, [], "move_file", dict(path="docs/current/file", destination="docs/new/file"),
                                     ["docs/current/", "docs/new/"])
            self.assertEqual((root / "archive/file").read_text(), "original")
            self.assertFalse((root / "docs/new").exists())

    def test_rename_during_mutation_restores_the_file_in_the_relocated_directory(self):
        """Both old and new names must remain intact if a parent moves at the last syscall."""
        from agent_box import atomicio
        for action, fields, moved in (("remove_file", {}, "docs"), ("save_file", {"text": "edit"}, "docs"),
                                      ("edit_file", {"old": "original", "new": "edit"}, "docs"),
                                      ("move_file", {"destination": "dest/new"}, "docs"),
                                      ("move_file", {"destination": "dest/new"}, "dest")):
            with self.subTest(action=action, moved=moved), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                for directory in ("docs", "dest"):
                    (root / directory).mkdir()
                (root / "docs/file").write_text("original")
                rename = atomicio._rename_shared_file

                def relocate(*args, **kwargs):
                    if not (root / "outside").exists():
                        (root / moved).rename(root / "outside")
                        (root / moved).mkdir()
                        (root / moved / "file").write_text("replacement")
                    rename(*args, **kwargs)

                with patch.object(atomicio, "_rename_shared_file", side_effect=relocate), self.assertRaises(ValueError):
                    role_tools.file_tool(root, [], action, dict(path="docs/file", **fields), ["docs/", "dest/"])
                source = "outside" if moved == "docs" else "docs"
                self.assertEqual({str(p.relative_to(root)): p.read_text() for p in root.rglob("*") if p.is_file()},
                                 {source + "/file": "original", moved + "/file": "replacement"})

    def test_concurrent_editor_save_survives_scoped_replacement_removal_or_move(self):
        """A different inode claimed at the final rename belongs back at the live name."""
        from agent_box import atomicio
        for action in ("remove_file", "save_file", "edit_file", "move_file"):
            with self.subTest(action=action), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                (root / "file").write_text("original")
                draft = root / "draft"
                draft.write_text("concurrent")
                rename = atomicio._rename_shared_file

                def publish(*args, **kwargs):
                    if draft.exists():
                        draft.replace(root / "file")
                    rename(*args, **kwargs)

                with patch.object(atomicio, "_rename_shared_file", side_effect=publish), self.assertRaises(ValueError):
                    role_tools.file_tool(root, [], action, dict(path="file", text="edit", old="original", new="edit",
                                                                destination="new/to"), ["file", "new/"])
                self.assertEqual(list(root.iterdir()), [root / "file"])
                self.assertEqual((root / "file").read_text(), "concurrent")

    def test_in_place_edits_survive_scoped_removal_and_replacement_even_with_restored_mtime(self):
        """A pinned inode can change both before and after the name is exchanged."""
        from agent_box import atomicio
        for action in ("save_file", "edit_file", "remove_file"):
            for after in (False, True):
                with self.subTest(action=action, after=after), tempfile.TemporaryDirectory() as tmp:
                    root = Path(tmp)
                    path = root / "file"
                    path.write_bytes(b"original")
                    before = path.stat()
                    rename = atomicio._rename_shared_file
                    with path.open("r+b") as editor:
                        def publish(*args, **kwargs):
                            def edit():
                                editor.write(b"modified")
                                editor.flush()
                                os.utime(editor.fileno(), ns=(before.st_atime_ns, before.st_mtime_ns))
                            if not after and not editor.tell():
                                edit()
                            rename(*args, **kwargs)
                            if after and not editor.tell():
                                edit()
                        with patch.object(atomicio, "_rename_shared_file", side_effect=publish), self.assertRaises(ValueError):
                            args = dict(path="file", text="worker", old="original", new="worker")
                            role_tools.file_tool(root, [], action, args, ["file"])
                    self.assertEqual(path.read_bytes(), b"modified")
                    self.assertTrue(os.path.samestat(path.stat(), before))
                    self.assertEqual(list(root.iterdir()), [path])

    def test_scoped_save_preserves_named_acl_without_granting_its_mask_to_the_group(self):
        """Existing mode bits may express a named reader's mask rather than owning group access."""
        import errno
        import struct
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            path = root / "file"
            path.write_text("before")
            acl = "system.posix_acl_access"
            entries = [(1, 6, 0xffffffff), (2, 4, os.getuid()), (4, 0, 0xffffffff),
                       (16, 4, 0xffffffff), (32, 0, 0xffffffff)]
            data = struct.pack("<I", 2) + b"".join(struct.pack("<HHI", *entry) for entry in entries)
            try:
                os.setxattr(path, acl, data)
                os.setxattr(path, "user.example", b"keep")
            except OSError as exc:
                if exc.errno == errno.EOPNOTSUPP:
                    self.skipTest("fixture filesystem does not support ACLs or extended attributes")
                raise
            before = path.stat()
            def save():
                role_tools.file_tool(root, [], "save_file", dict(path="file", text="worker"), ["file"])
            with patch.object(os, "setxattr", side_effect=PermissionError), self.assertRaises(PermissionError):
                save()
            self.assertTrue(os.path.samestat(path.stat(), before))
            self.assertEqual(path.read_text(), "before")
            save()
            self.assertEqual(path.read_text(), "worker")
            self.assertEqual(path.stat().st_mode, before.st_mode)
            self.assertEqual(os.getxattr(path, acl), data)
            self.assertEqual(os.getxattr(path, "user.example"), b"keep")

    def test_failed_move_does_not_reclaim_a_destination_edit_or_replace_a_second_source_save(self):
        """Only a private staging name can distinguish the two writers during rollback."""
        from agent_box import atomicio
        for conflict in ("source", "destination", "published"):
            with self.subTest(conflict=conflict), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                source, destination = root / "file", root / "to"
                source.write_text("original")
                draft = root / "draft"
                draft.write_text("editor")
                rename = atomicio._rename_shared_file
                def publish(old, new, **kwargs):
                    if old.name == "file" and conflict == "source":
                        draft.replace(source)
                    if new.name == "to" and conflict == "destination":
                        draft.replace(destination)
                    rename(old, new, **kwargs)
                    if old.name == "file" and conflict == "source":
                        source.write_text("later")
                    if new.name == "to" and conflict == "published":
                        draft.replace(destination)

                with patch.object(atomicio, "_rename_shared_file", side_effect=publish), self.assertRaises((OSError, ValueError)):
                    role_tools.file_tool(root, [], "move_file", dict(path="file", destination="to"), ["."])
                if conflict == "source":
                    self.assertEqual(source.read_text(), "later")
                    saved, = root.glob(".agent-box-move-*")
                    self.assertEqual(saved.read_text(), "editor")
                    self.assertFalse(destination.exists())
                else:
                    self.assertEqual(destination.read_text(), "editor")
                    self.assertFalse(list(root.glob(".agent-box-move-*")))
                    if conflict == "destination":
                        self.assertEqual(source.read_text(), "original")

    def test_scoped_save_failure_rolls_back_only_its_own_empty_directories(self):
        """Concurrent additions or replacements survive cleanup, even if the replacement is empty."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            def save():
                role_tools.file_tool(root, [], "save_file", dict(path="docs/new/file", text="text"), ["docs/"])

            with patch("agent_box.atomicio._rename_shared_file", side_effect=PermissionError), self.assertRaises(PermissionError):
                save()
            self.assertFalse((root / "docs").exists())

            def interrupt(*args, **kwargs):
                (root / "docs/new/other").write_text("concurrent")
                (root / "docs/new").rename(root / "docs/renamed")
                (root / "docs/new").mkdir()
                raise PermissionError

            with patch("agent_box.atomicio._rename_shared_file", side_effect=interrupt), self.assertRaises(PermissionError):
                save()
            self.assertEqual(list((root / "docs/new").iterdir()), [])
            self.assertEqual([p.name for p in (root / "docs/renamed").iterdir()], ["other"])
            self.assertEqual((root / "docs/renamed/other").read_text(), "concurrent")

    def test_only_reviewers_can_switch_after_unavailability_during_scoped_execution(self):
        """Read-only review can continue without relaxing retry rules for other roles."""
        selected = candidate("mcode", "minimax/MiniMax-M3", "default")
        selected["fallbacks"] = [candidate("claude", "other", "high")]
        for role in ("worker", "scout", "reviewer", "sync"):
            # Grants are what scope a worker; without them it follows the clean-checkout rule below.
            assignment = {"writes": ["docs/"]} if role == "worker" else {}
            for stage in ("launch", "execution"):
                failure = provider_runner.ProviderFailure("failed", "unavailable", stage=stage)
                with self.subTest(role=role, stage=stage), patch.object(workflow, "run", side_effect=[failure, "ok"]) as run:
                    if stage == "launch" or role == "reviewer":
                        self.assertEqual(workflow.execute(config.Config().workflow, selected, role, ".", "go",
                                                          assignment=assignment)["report"], "ok")
                    else:
                        with self.assertRaises(workflow.ProviderFailures):
                            workflow.execute(config.Config().workflow, selected, role, ".", "go", assignment=assignment)
                        self.assertEqual(run.call_count, 1)

    def test_mixed_routes_keep_the_review_timeout_exception_specific_to_reviewers(self):
        """A denied page read or dirty/granted worker failure stops; an ungranted worker may fall back on clean quota/unavailable."""
        mini = candidate("mcode", "minimax/MiniMax-M3", "default")
        other = candidate("claude", "backup", "high")
        for role, category, assignment, backup, clean, fallback_on_exec in (
                ("scout", "denied", {"pages_only": True}, mini, True, False),
                ("scout", "denied", {"pages_only": True}, other, True, False),
                ("scout", "invalid-report", {}, mini, True, False),
                ("worker", "quota", {}, mini, True, True),
                ("worker", "unavailable", {}, mini, True, True),
                ("worker", "quota", {}, mini, False, False),
                ("worker", "unavailable", {}, mini, False, False),
                ("worker", "quota", {"writes": ["docs/"]}, mini, True, False),
                ("reviewer", "timeout", {}, mini, True, True)):
            route = dict(candidate("codex", "opener", "high"), fallbacks=[backup])
            for stage in ("execution", "initial-rejection"):
                failure = provider_runner.ProviderFailure("failed", category if stage == "execution" else "quota",
                                                           stage=stage)
                with self.subTest(role=role, backup=backup, category=category, clean=clean,
                                  assignment=assignment, stage=stage), \
                        patch.object(workflow.gw, "_worktree_clean", return_value=clean), \
                        patch.object(workflow, "run", side_effect=[failure, "ok"]) as run:
                    args = (config.Config().workflow, route, role, ".", "go", ["."])
                    if stage == "execution" and not fallback_on_exec:
                        with self.assertRaises(workflow.ProviderFailures):
                            workflow.execute(*args, assignment=assignment)
                        run.assert_called_once()
                    else:
                        result = workflow.execute(*args, assignment=assignment)
                        self.assertEqual(result["route"]["provider"], backup["provider"])

    def test_disposable_profile_write_failure_cannot_select_an_authentication_fallback(self):
        """A full scratch volume cannot be repaired by changing accounts."""
        selected = candidate("mcode", "minimax/MiniMax-M3", "default")
        selected["fallbacks"] = [candidate("claude", "backup", "high")]
        with tempfile.TemporaryDirectory() as tmp, patch.object(config, "effective_config", return_value=config.Config()), \
                patch.object(provider_runner, "WORKFLOW_STATE", Path(tmp) / "state"), \
                patch.object(mcode_launch, "host_binary", return_value="/fixture/mcode"), \
                patch.object(mcode_account, "configured_environment", return_value={"MINIMAX_DATA_DIR": tmp}), \
                patch.object(mcode_account, "billing_key", return_value="synthetic-key"), \
                patch.object(mcode_launch, "atomic_write_json", side_effect=OSError(28, "private")), \
                patch.object(provider_runner.subprocess, "Popen") as launch, \
                self.assertRaises(workflow.NoSyncProvider) as failed:
            workflow.execute(config.Config().workflow, selected, "sync", Path(tmp), "sync")
        launch.assert_not_called()
        failure, = failed.exception.failures
        self.assertEqual((failure["stage"], failure["category"]), ("preflight", "configuration"))

    def test_invalid_profile_stops_mixed_routing_before_any_provider_launch(self):
        """Selection mistakes belong to the coordinator and cannot authorize a different provider."""
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {"MINIMAX_PROFILE": "bad/profile"}, clear=True), \
                patch.object(config, "effective_config", return_value=config.Config()), \
                patch.object(provider_runner, "WORKFLOW_STATE", Path(tmp) / "state"), \
                patch.object(mcode_launch, "host_binary", return_value="/fixture/mcode"), \
                patch.object(provider_runner.subprocess, "Popen", side_effect=OSError) as launch:
            for coordinator in ("codex", "claude"):
                selected = candidate("mcode", "minimax/MiniMax-M3", "default")
                selected["fallbacks"] = [candidate(coordinator, "backup", "high")]
                with routing_session(coordinator), self.assertRaises(workflow.NoSyncProvider) as failed:
                    workflow.execute(config.Config().workflow, selected, "sync", Path(tmp), "sync")
                failure, = failed.exception.failures
                self.assertEqual((failure["stage"], failure["category"]), ("preflight", "configuration"))
                self.assertIn("Invalid MiniMax Code profile name", failure["reason"])
                self.assertNotIn("bad/profile", str(failure))
            launch.assert_not_called()

    def test_unsupported_billing_cannot_authorize_a_different_provider(self):
        """An ambiguous key mapping requires a configuration correction without exposing the inputs."""
        selected = candidate("mcode", "minimax/MiniMax-M3", "default")
        selected["fallbacks"] = [candidate("claude", "backup", "high")]
        with tempfile.TemporaryDirectory() as tmp, patch.object(config, "effective_config", return_value=config.Config()), \
                patch.object(provider_runner, "WORKFLOW_STATE", Path(tmp) / "state"), \
                patch.object(mcode_launch, "host_binary", return_value="/fixture/mcode"), \
                patch.object(mcode_account, "configured_environment", return_value={"MINIMAX_DATA_DIR": tmp}), \
                patch.object(provider_runner.subprocess, "Popen") as launch:
            for setting in ('{apiKey: "fixture-only", apiKey: "other"}', '{apiKey: false}', '{apiKey: null}',
                            '{apiKey: 1234}', '\n  apiKey: false', '{apiKey: "${KEY}", other: value}',
                            '{apiKey:"${KEY}"}', '{apiKey:fixture}'):
                (Path(tmp) / "config.yaml").write_text("minimaxModelSource: minimax_api_key\nminimax_api: " + setting)
                with self.subTest(setting=setting), self.assertRaises(workflow.NoSyncProvider) as failed:
                    workflow.execute(config.Config().workflow, selected, "sync", Path(tmp), "sync")
                failure, = failed.exception.failures
                self.assertEqual(failure["category"], "configuration")
                self.assertIn("minimax_api.apiKey", failure["reason"])
                self.assertNotIn("fixture-only", str(failure))
            launch.assert_not_called()

    def test_api_roles_preserve_the_region_and_reject_an_unknown_destination(self):
        """A disposable API profile must not silently change the billing region."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "config.yaml").write_text("minimaxModelSource: minimax_api_key\nminimax_api: {apiKey: fixture}\n")
            prefs = root / "preferences/mcode-region.json"
            prefs.parent.mkdir()
            source = dict(MINIMAX_DATA_DIR=tmp)
            def launch():
                env = {}
                with patch.object(mcode_account, "configured_environment", return_value=source):
                    mcode_launch.builtin(root / "role", None, env, "minimax/MiniMax-M4", set())
                return env.get("MAVIS_REGION")
            self.assertIsNone(launch())
            prefs.write_text('{"version":1,"regions":{"prod":"cn"}}')
            self.assertEqual(launch(), "cn")
            source["MAVIS_REGION"] = "en"
            self.assertEqual(launch(), "en")
            source["MAVIS_REGION"] = "unknown"
            with self.assertRaises(provider_runner.ProviderFailure) as error:
                launch()
            self.assertEqual(error.exception.category, "configuration")

    def test_native_account_billing_and_role_grants_are_isolated(self):
        """Granted roles stay scoped outside the checkout; ordinary workers run inside it with child/MCP tools denied."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = root / "source"
            source.mkdir()
            for role in ("worker", "reviewer", "scout", "sync"):
                setting = '{apiKey: "${KEY}"}' if role in ("reviewer", "sync") else '\n  apiKey: ${KEY}'
                (source / "config.yaml").write_text('minimaxModelSource: minimax_api_key\nminimax_api: ' + setting + '\n')
                private = root / role
                private.mkdir()
                account = dict(MINIMAX_DATA_DIR=str(source), KEY="stub-key", NODE_OPTIONS="--require=./project",
                               MAVIS_REGION="cn",
                               AGENT_BOX_NOTIFY_TOKEN="bot", AGENT_BOX_NOTIFY_CHAT_ID="id",
                               NODE_PATH="/project", LD_PRELOAD="unsafe", BASH_ENV="/project/script",
                               NODE_EXTRA_CA_CERTS="/trust/roots")
                route = candidate("mcode", "minimax/MiniMax-M3", "default")
                if role == "worker":
                    route = dict(route, scope_required=True, assignment={"writes": ["docs/"]})
                with patch.object(mcode_account, "configured_environment", return_value=account), \
                        patch.object(mcode_launch, "host_binary", return_value="/fixture/mcode"):
                    cmd, env, cwd, expected, allowed, _ = mcode_launch.managed(
                        route, role, config.Config(), private, account, source, [])
                self.assertFalse(cwd.is_relative_to(source))
                self.assertFalse({"NODE_OPTIONS", "NODE_PATH", "LD_PRELOAD", "BASH_ENV",
                                  "AGENT_BOX_NOTIFY_TOKEN", "AGENT_BOX_NOTIFY_CHAT_ID"} & env.keys())
                self.assertEqual(env["NODE_EXTRA_CA_CERTS"], "/trust/roots")
                self.assertEqual(env["MAVIS_REGION"], "cn")
                self.assertEqual(expected["providerKind"], "minimax-api-key")
                self.assertEqual("mcp__scope__save_file" in allowed, role == "worker")
                self.assertEqual("mcp__scope__edit_file" in allowed, role == "worker")
                self.assertEqual("mcp__scope__history" in allowed, role in ("reviewer", "sync"))
                self.assertEqual("mcp__scope__tracker" in allowed, role == "sync")
                policy = json.loads((Path(env["MINIMAX_DATA_DIR"]) / "permission.json").read_text())
                self.assertIn({"tool_name": "grep", "matcher": {"kind": "tool"}}, policy["deny"])
                self.assertNotIn("stub-key", str(cmd))
                self.assertEqual(env[external_launch.API_ENV], "stub-key")
                self.assertNotIn("stub-key", (Path(env["MINIMAX_DATA_DIR"]) / "config.yaml").read_text())
            # Ordinary worker mode runs in the checkout with full file/command tools and denied delegation/MCP.
            ordinary_private = root / "worker-ordinary"
            ordinary_private.mkdir()
            (source / "config.yaml").write_text('minimaxModelSource: minimax_api_key\nminimax_api:\n  apiKey: ${KEY}\n')
            account = dict(MINIMAX_DATA_DIR=str(source), KEY="stub-key", NODE_OPTIONS="--require=./project",
                           MAVIS_REGION="cn",
                           AGENT_BOX_NOTIFY_TOKEN="bot", AGENT_BOX_NOTIFY_CHAT_ID="id",
                           NODE_PATH="/project", LD_PRELOAD="unsafe", BASH_ENV="/project/script",
                           NODE_EXTRA_CA_CERTS="/trust/roots")
            with patch.object(mcode_account, "configured_environment", return_value=account), \
                    patch.object(mcode_launch, "host_binary", return_value="/fixture/mcode"):
                cmd, env, cwd, expected, allowed, _ = mcode_launch.managed(
                    candidate("mcode", "minimax/MiniMax-M3", "default"), "worker", config.Config(),
                    ordinary_private, account, source, [])
            self.assertEqual(cwd, source)
            self.assertIsNone(allowed)
            self.assertIn("--permission", cmd)
            self.assertEqual(cmd[cmd.index("--permission") + 1], "full")
            self.assertEqual(cmd[cmd.index("--cwd") + 1], str(source))
            self.assertFalse({"NODE_OPTIONS", "NODE_PATH", "LD_PRELOAD", "BASH_ENV",
                              "AGENT_BOX_NOTIFY_TOKEN", "AGENT_BOX_NOTIFY_CHAT_ID"} & env.keys())
            self.assertEqual(env["NODE_EXTRA_CA_CERTS"], "/trust/roots")
            self.assertEqual(env["MAVIS_REGION"], "cn")
            self.assertEqual(expected["providerKind"], "minimax-api-key")
            policy = json.loads((Path(env["MINIMAX_DATA_DIR"]) / "permission.json").read_text())
            denied_tools = {entry["tool_name"] for entry in policy["deny"]}
            self.assertEqual(denied_tools, set(mcode_launch.ORDINARY_DENIED_BUILTINS))
            self.assertFalse({"read", "write", "edit", "bash", "grep", "glob"} & denied_tools)
            self.assertEqual(json.loads((Path(env["MINIMAX_DATA_DIR"]) / "mcp.json").read_text()), {"mcpServers": {}})
            self.assertNotIn("stub-key", str(cmd))
            self.assertEqual(env[external_launch.API_ENV], "stub-key")
            self.assertNotIn("stub-key", (Path(env["MINIMAX_DATA_DIR"]) / "config.yaml").read_text())
            self.assertEqual([p.name for p in source.iterdir()], ["config.yaml"])

    def test_managed_minimax_preserves_allowed_transport_through_private_launch(self):
        """Both MiniMax version probes and the turn need the same CA bundle and proxy."""
        from agent_box import runtime

        settings = config.Config()
        settings.agents.external_apis = connection()
        settings.box.env.set = {"SSL_CERT_FILE": "trust/saved.pem", "UNRELATED_SETTING": "private"}
        route = parse_spec("--scout", "mcode@fixture:org/model:high")[0]
        model = dict(providerId="custom_provider:agentbox", providerKind="custom", modelId="org/model",
                     protocol="openai-completions", providerSource="custom_provider", variant="thinking")

        def verify(env):
            self.assertEqual(env["SSL_CERT_FILE"], str(Path.cwd() / "trust/prefix.pem"))
            self.assertEqual(env["HTTPS_PROXY"], "http://transport.example:3128")
            self.assertNotIn("UNRELATED_SETTING", env)

        def binary(private, env, resolver):
            verify(env)
            return "/fixture/mcode"

        def start(command, *, env, stdout, **kwargs):
            verify(env)
            stdout.buffer.write(stream(events(model, "Done")))
            return Mock(returncode=0)

        with (tempfile.TemporaryDirectory() as root,
              patch.dict(os.environ, AGENT_BOX_ENV_SSL_CERT_FILE="trust/prefix.pem",
                         AGENT_BOX_ENV_HTTPS_PROXY="http://transport.example:3128"),
              patch.object(config, "effective_config", return_value=settings),
              patch.object(runtime, "runtime_config_base", return_value=settings),
              patch.object(provider_runner.shutil, "which", return_value="/fixture/mcode"),
              patch.object(mcode_launch, "host_binary", side_effect=binary) as probe,
              patch("agent_box.repo_binding.command_root", return_value=Path(root)),
              patch.object(provider_runner.subprocess, "Popen", side_effect=start) as launch):
            provider_runner.preflight(route)
            self.assertEqual(provider_runner.run(route, "scout", root, "brief"), "Done")
            self.assertEqual(probe.call_count, 2)
            launch.assert_called_once()


class MixedWorkflowTests(WorkflowCase):
    def test_minimax_session_uses_managed_roles_and_preserves_pins_over_reserve(self):
        """Subscription reserve, tiers, pins and authors use the same routing rules across CLIs."""
        self.run_as("mcode")
        model = "minimax/MiniMax-M4"
        mini = candidate("mcode", model, "high")
        other = candidate("claude", "worker", "high")
        self.config.workflow.worker.tiers["1"] = [mini, other]
        self.config.workflow.review.models = [mini, other]
        self.config.workflow.review.other_vendor_first = True
        self.assertEqual(workflow.author_vendors(self.config, ["mcode"]), ("mcode",))
        route = workflow.execution(self.config, "worker", 1, "1")
        self.assertEqual(route["native"], {})
        self.assertEqual(route["for_this_session"], "managed")
        self.assertEqual(self.config.workflow.models_for("reviewer", 1, ("mcode",))[1][0]["provider"], "claude")
        quota = {"windows": [{"remaining": 0, "reset_at": 1e12}]}
        with patch.object(workflow, "usage_snapshot", side_effect=lambda p, **kw: quota if p == "mcode" else {}):
            self.assertEqual(workflow.candidates(self.config, "worker", 1)["provider"], "claude")
            self.config.workflow.pins["worker"] = parse_spec("--worker", "mcode:" + model + ":high")
            self.assertEqual(workflow.candidates(self.config, "worker", 1)["provider"], "mcode")

    def test_summary_scout_can_only_open_its_temporary_pages(self):
        """An endpoint chosen to shorten a brief has no assignment to read the project."""
        from agent_box import text_summary
        self.config.agents.external_apis = connection()
        self.config.workflow.scout.models = parse_spec("--scout", "mcode@fixture:org/model:high")
        (self.root / "unrelated").write_text("other work")
        original = mcode_launch.managed
        other = self.root.parent / "other-project"
        other.mkdir()

        def inspect(route, role, conf, private, env, root, paths, **kwargs):
            _, child, cwd, *_ = original(route, role, conf, private, env, root, paths, **kwargs)
            self.assertFalse(cwd.is_relative_to(other))
            for key in ("TMPDIR", "TEMP", "TMP"):
                self.assertEqual(child[key], str(private))
            scope = json.loads((private / "scope.json").read_text())
            base = Path(scope["root"])
            grants = list(map(Path, scope["paths"]))
            self.assertIn("supplied", role_tools.file_tool(base, grants, "inspect_path", dict(path="page-000001.txt")))
            with self.assertRaises(ValueError):
                role_tools.file_tool(base, grants, "inspect_path", dict(path=str(self.root / "unrelated")))
            raise RuntimeError("scope verified")

        with routing_session("codex"), patch.object(config, "effective_config", return_value=self.config), \
                patch.dict(os.environ, TMPDIR=str(other), TEMP=str(other), TMP=str(other)), \
                patch.object(mcode_launch, "host_binary", return_value="/fixture/mcode"), \
                patch.object(mcode_launch, "managed", side_effect=inspect), self.assertRaisesRegex(RuntimeError, "scope verified"):
            text_summary.compact("supplied" * 10000, self.config, self.root, label="notes", budget=4096)

    def test_external_credentials_and_other_review_pages_are_refused_without_failing_the_run(self):
        """Only the assigned page grant may cross the private workflow storage boundary."""
        import subprocess
        from agent_box import workflow_state

        base = self.root.parent
        account, state = base / "account", base / "private-workflow"
        current = state / "reviews/current"
        current.mkdir(parents=True)
        (current / "page").write_text("assigned")
        route = {"assignment": {"review_head": workflow.gw.head_sha(self.root)}}
        for tool in ("inspect_path", "history"):
            for target in (account / "auth.json", state / "reviews/prior/page"):
                with (self.subTest(tool=tool, target=target), tempfile.TemporaryDirectory() as tmp,
                      patch.dict(os.environ, CODEX_HOME=str(account)),
                      patch.object(workflow_state, "WORKFLOW_STATE", state)):
                    private = Path(tmp)
                    server, failed = role_tools.server(route, "reviewer", private, self.root, [current])
                    granted = self.inspect_reply(server, current / "page")
                    self.assertIn("assigned", granted["content"][0]["text"])
                    self.assertFalse(failed.exists())
                    entries = (str(target), os.path.relpath(target, self.root))
                    payload = "".join(json.dumps(dict(id=i, method="tools/call", params=dict(
                        name=tool, arguments=dict(entry=entry)))) + "\n" for i, entry in enumerate(entries))
                    output = subprocess.check_output([server["command"], *server["args"]], input=payload, text=True)
                    replies = [json.loads(line)["result"] for line in output.splitlines()]
                    for reply in replies:
                        self.assertFalse(reply.get("isError"))
                        self.assertEqual(reply["content"][0]["text"], "File operation is outside the assigned scope")
                    self.assertFalse(failed.exists())
                    self.assertEqual([row["path"] for row in role_tools.read_diagnostics(private)],
                                     ["protected path", "protected path"])

    def test_in_tree_workflow_reads_are_limited_to_assigned_evidence(self):
        """A fresh reviewer needs the current pages without access to any earlier handoff."""
        import subprocess
        from agent_box import workflow_state
        state = self.root / "local-workflow"
        current = state / "review-inputs/project/task/current"
        prior = current.parent / "earlier"
        for directory in (current, prior):
            directory.mkdir(parents=True)
            (directory / "page").write_text(directory.name)
        (self.root / "source").write_text("ordinary")
        for role in ("reviewer", "scout", "sync", "worker"):
            with self.subTest(role=role), tempfile.TemporaryDirectory() as tmp, \
                    patch.object(workflow_state, "WORKFLOW_STATE", state):
                paths = [current] if role == "reviewer" else []
                server, _ = role_tools.server({}, role, Path(tmp), self.root, paths)
                entries = [".", "source", current / "page", (current / "page").relative_to(self.root),
                           prior / "page", state, current.parent, current / "../earlier/page"]
                payload = "".join(json.dumps(dict(id=i, method="tools/call",
                                  params=dict(name="inspect_path", arguments=dict(entry=str(path))))) + "\n"
                                  for i, path in enumerate(entries))
                output = subprocess.check_output([server["command"], *server["args"]], input=payload, text=True)
                replies = [json.loads(line)["result"] for line in output.splitlines()]
                self.assertNotIn(state.name, replies[0]["content"][0]["text"])
                self.assertIn("ordinary", replies[1]["content"][0]["text"])
                for reply in replies[2:4]:
                    if role == "reviewer":
                        self.assertIn("current", reply["content"][0]["text"])
                    else:
                        self.assertEqual(reply["content"][0]["text"], "File operation is outside the assigned scope")
                for reply in replies[4:]:
                    self.assertFalse(reply.get("isError"))
                    self.assertEqual(reply["content"][0]["text"], "File operation is outside the assigned scope")

    def test_worker_cannot_swap_the_coordinators_in_tree_work_lock(self):
        """Another worker must still be excluded after the first tries to remove its lock."""
        from agent_box import workflow_state
        with tempfile.TemporaryDirectory() as tmp:
            private = Path(tmp)
            state = self.root / "local-workflow"
            with patch.object(workflow_state, "WORKFLOW_STATE", state), workflow_state.lock(self.root, "work"):
                role_tools.server({}, "worker", private, self.root, [])
                protected = json.loads((private / "scope.json").read_bytes())["protected"]
                # The holder note beside the lock is informational; the lock file is what excludes workers.
                lock, = (path for path in (state / "locks").iterdir() if path.suffix != ".holder")
                for name, arguments in (("remove_file", dict(path=lock)), ("save_file", dict(path=lock, text="lost")),
                                        ("edit_file", dict(path=lock, old="work", new="lost")),
                                        ("move_file", dict(path=lock, destination="moved"))):
                    with self.subTest(name=name), self.assertRaises(ValueError):
                        role_tools.file_tool(self.root, [], name, arguments, ["."], protected)
                with self.assertRaisesRegex(AgentBoxError, "Another local work"):
                    with workflow_state.lock(self.root, "work"):
                        self.fail("second worker admitted")

    def test_history_stops_git_when_the_requested_page_is_full(self):
        """The first page must not spool an arbitrarily large tail, and a failed last page is not evidence."""
        import subprocess
        import sys
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            git = root / "git"
            git.write_text(f"""#!{sys.executable}
import sys
sys.stdout.write('first\\n' + 'x' * 2_000_000)
sys.stdout.flush()
open('consumed', 'w').close()
""")
            git.chmod(0o700)
            with patch.object(role_tools, "git_environment", return_value={"PATH": tmp}):
                self.assertEqual(role_tools.history(root, {"limit": 1}), "1\tfirst\n[more at line 2]")
                self.assertFalse((root / "consumed").exists())
                git.write_text("#!/bin/sh\necho partial\nexit 2\n")
                with self.assertRaises(subprocess.CalledProcessError):
                    role_tools.history(root, {})

    def test_initial_patch_ignores_log_showroot_and_still_excludes_private_files(self):
        """Project log preferences cannot hide the first public change from review or sync."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            workflow.gw.git(root, "init", "-q")
            workflow.gw.git(root, "config", "log.showRoot", "false")
            (root / "visible").write_text("public change\n")
            login = root / "login"
            login.write_text("private change\n")
            workflow.gw.git(root, "add", ".")
            workflow.gw.git(root, "-c", "user.name=Test", "-c", "user.email=test@example.org", "commit", "-qm", "First")
            text = role_tools.history(root, {"commit": workflow.gw.head_sha(root)}, protected=[login])
            self.assertIn("+public change", text)
            self.assertNotIn("private change", text)

    def test_scoped_history_reads_the_coordinators_selected_object_stores(self):
        """Review and sync need the same commits even if the ordinary object database is empty."""
        import subprocess
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            root = base / "repo"
            subprocess.run(["git", "init", "-q", root], check=True)
            store = root / "shared:objects"
            store.mkdir()
            with patch.dict(os.environ, GIT_OBJECT_DIRECTORY=str(store)):
                subprocess.run(["git", "-c", "user.name=Test", "-c", "user.email=test@example.org",
                                "commit", "--allow-empty", "-qm", "only copy"], cwd=root, check=True)
                oid = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=root, text=True).strip()
            for role in ("reviewer", "sync"):
                for key, path in (("GIT_OBJECT_DIRECTORY", store.name),
                                  ("GIT_ALTERNATE_OBJECT_DIRECTORIES", json.dumps(store.name))):
                    with patch.dict(os.environ, {key: path, "GIT_CONFIG_COUNT": "ignored"}):
                        role_tools.server({}, role, base, root, [])
                    selected = json.loads((base / "scope.json").read_bytes())["git"]
                    self.assertNotIn("GIT_CONFIG_COUNT", selected)
                    self.assertIn(oid, role_tools.history(root, {"commit": oid}, selected))

    def test_review_history_pages_source_only_at_the_assigned_head(self):
        """A moved checkout cannot substitute source or turn a missing file into a review denial."""
        import subprocess
        from agent_box import workflow_state
        source = self.root / "recorded" / "source"
        state = self.root / "local-state"
        source.parent.mkdir()
        source.write_text("original\ncontext\n")
        state.mkdir()
        (state / "private").write_text("hidden")
        workflow.gw.git(self.root, "add", "recorded", "local-state")
        workflow.gw.git(self.root, "commit", "-m", "Initial source")
        workflow.gw.git(self.root, "commit", "--allow-empty", "-m", "Review head")
        head = workflow.gw.head_sha(self.root)
        source.write_text("replacement")
        (source.parent / "later").write_text("new file")
        workflow.gw.git(self.root, "add", "recorded/later")
        workflow.gw.git(self.root, "commit", "-am", "Later checkout")
        other = workflow.gw.head_sha(self.root)
        entry = "recorded/source"

        def invoke(server, calls):
            payload = "".join(json.dumps(dict(id=i, method="tools/call",
                              params=dict(name="history", arguments=args))) + "\n" for i, args in enumerate(calls))
            output = subprocess.check_output([server["command"], *server["args"]], input=payload, text=True)
            return [json.loads(line)["result"] for line in output.splitlines()]

        for role in ("reviewer", "sync"):
            with (self.subTest(role=role), tempfile.TemporaryDirectory() as tmp,
                  patch.object(workflow_state, "WORKFLOW_STATE", state)):
                route = {"assignment": {"review_head": head}}
                server, failed = role_tools.server(route, role, Path(tmp), self.root, [])
                lookups = invoke(server, [dict(entry="recorded/later", limit=1), dict(entry="recorded/source*"),
                                          dict(entry=entry, limit=1), dict(entry=entry, start=2)])
                if role == "reviewer":
                    self.assertTrue(all("isError" not in reply for reply in lookups))
                    self.assertEqual([reply["content"][0]["text"] for reply in lookups],
                                     ["Not found", "Not found", "1\toriginal\n[more at line 2]", "2\tcontext\n"])
                    # A directory lists the recorded tree, not the later checkout.
                    self.assertEqual(invoke(server, [dict(entry="recorded")])[0]["content"][0]["text"], "1\tsource\n")
                    self.assertFalse(failed.exists())
                    self.assertFalse(failed.with_name(role_tools.DIAGNOSTIC_FILE).exists())
                else:
                    self.assertTrue(all(reply.get("isError") for reply in lookups))

                rejected = invoke(server, [dict(entry=entry, commit=other), dict(entry=entry, head=other),
                                           dict(entry="../recorded/source"), dict(entry=str(source)),
                                           dict(entry="recorded/later", start=0),
                                           dict(entry="local-state/private"), dict(entry="local-state/absent")])
                if role == "reviewer":
                    self.assertFalse(any(reply.get("isError") for reply in rejected))
                    for reply in rejected[2:4] + rejected[-2:]:
                        self.assertEqual(reply["content"][0]["text"], "File operation is outside the assigned scope")
                else:
                    self.assertTrue(all(reply.get("isError") for reply in rejected))
                self.assertEqual(rejected[-2], rejected[-1])
                self.assertEqual(failed.exists(), role != "reviewer")

    def test_overridden_workflow_root_does_not_publish_old_reviews_to_another_role(self):
        """Switching stores must not grant a fresh reviewer or a project-wide worker access to old reports."""
        from agent_box import paths
        store = self.root / ".local/share/agent-box/workflow"
        store.mkdir(parents=True)
        report = store / "previous"
        report.write_text("old verdict")
        with (tempfile.TemporaryDirectory() as tmp, patch.object(paths, "HOST_HOME", self.root),
              patch.dict(os.environ, AGENT_BOX_WORKFLOW_STATE=tmp)):
            for role in ("reviewer", "worker", "sync", "scout"):
                role_tools.server({}, role, Path(tmp), self.root, [])
                hidden = json.loads((Path(tmp) / "scope.json").read_bytes())["protected"]
                for action in ("inspect_path", "remove_file"):
                    with self.subTest(role=role, action=action), self.assertRaises(ValueError):
                        role_tools.file_tool(self.root, [], action, dict(path=report), ["."], hidden)
            self.assertEqual(report.read_text(), "old verdict")
            self.assertTrue(workflow.private_input(report, workflow.private_inputs(self.root, self.config)))

    def test_workflow_storage_equal_to_the_checkout_is_diagnosed_before_granting_tools(self):
        """Removing the overlapping exclusion would expose every old review to the next reviewer."""
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, AGENT_BOX_WORKFLOW_STATE=str(self.root)):
            with self.assertRaisesRegex(AgentBoxError, "checkout root"):
                role_tools.server({}, "reviewer", Path(tmp), self.root, [])

    def test_unusable_home_does_not_disable_an_unrelated_tool(self):
        """A cycle or a non-directory cannot have live children, but the home itself stays excluded."""
        home = self.root / "inactive"
        (self.root / "source").write_text("ordinary")
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, CODEX_HOME=str(home)):
            for kind in ("cycle", "file"):
                if kind == "cycle":
                    home.symlink_to(home.name)
                else:
                    home.write_text("private")
                role_tools.server({}, "reviewer", Path(tmp), self.root, [], config=config.Config())
                hidden = json.loads((Path(tmp) / "scope.json").read_bytes())["protected"]
                self.assertIn("ordinary", role_tools.file_tool(self.root, [], "inspect_path",
                                                              dict(path="source"), protected=hidden))
                for entry in ("inactive", "inactive/auth.json"):
                    with self.subTest(kind=kind, entry=entry), self.assertRaises(ValueError):
                        role_tools.file_tool(self.root, [], "inspect_path", dict(path=entry), protected=hidden)
                home.unlink()

    @staticmethod
    def build_single_file_review(package, diff):
        package.mkdir()
        raw = package / "full.diff"
        raw.write_bytes(diff)
        boundaries = dict(base_commit="base", head_commit="head")
        _, nav_meta = nav.build_review_navigation(package, raw, b"x\n", boundaries)
        (package / "manifest.json").write_text(json.dumps({"boundaries": boundaries, "navigation": nav_meta}))
        return Path(nav_meta["entry"])

    def test_only_complete_ordered_reads_from_the_round_can_authorize_review(self):
        """Only ordered required pages and change evidence from the assigned round count."""
        import subprocess
        from agent_box.text_delivery import page_files, required_reads
        with tempfile.TemporaryDirectory() as tmp:
            private = Path(tmp)
            package = private / "evidence"
            index = self.build_single_file_review(package, b"diff --git a/x b/x\n--- a/x\n+++ b/x\n"
                                                  b"@@ -1 +1 @@\n-old\n+new\n")
            patch_page = index.with_name("f0001-p000001.txt")
            (self.root / nav.NAV_DIR).mkdir()
            for page in (index, patch_page):
                (self.root / page.relative_to(package)).write_bytes(page.read_bytes())
            pages = list(page_files(package, b"x" * 300, 256))
            for name, content in pages:
                (package / name).write_bytes(content)
                (self.root / name).write_bytes(content)
            first, last = (name for name, _ in pages)
            reading = required_reads(pages, changes=True)
            route = {"assignment": {"required_reads": reading}}
            server, _ = role_tools.server(route, "reviewer", private, self.root, [package])

            def inspect(entry, **options):
                command = [server["command"], *server["args"]]
                args = dict(entry=str(entry), **options)
                call = dict(id=1, method="tools/call", params=dict(name="inspect_path", arguments=args))
                reply = subprocess.check_output(command, input=json.dumps(call) + "\n", text=True)
                self.assertNotIn("isError", json.loads(reply)["result"])

            inspect(package / last)
            inspect(package / first, limit=1)
            inspect(first)
            inspect(package / last)
            self.assertFalse((private / "read-page-1").exists())
            self.assertFalse((private / "read-page-2").exists())
            inspect(package / first)
            self.assertFalse(role_tools.reading_delivered(private, dict(reading, changes=False)))
            inspect(package / last)
            self.assertTrue(role_tools.reading_delivered(private, dict(reading, changes=False)))

            inspect(index.relative_to(package))
            inspect(patch_page.relative_to(package))
            self.assertFalse((private / "read-inventory").exists())
            self.assertFalse((private / "read-patch").exists())
            inspect(index)
            self.assertTrue((private / "read-inventory").exists())
            self.assertFalse(role_tools.reading_delivered(private, reading))
            inspect(patch_page)
            self.assertTrue((private / "read-patch").exists())
            self.assertTrue(role_tools.reading_delivered(private, reading))

    @staticmethod
    def inspect_reply(server, entry, **options):
        import sys
        scope = json.loads(Path(server["args"][-1]).read_bytes())
        args = dict(entry=str(entry), **options)
        call = dict(id=1, method="tools/call", params=dict(name="inspect_path", arguments=args))
        with patch.object(sys, "stdin", io.StringIO(json.dumps(call) + "\n")), \
                patch.object(sys, "stdout", io.StringIO()) as output:
            role_tools.serve(scope)
        return json.loads(output.getvalue())["result"]

    def test_inventory_receipt_requires_an_index_row(self):
        """Index headers and change links do not show which files belong to the round."""
        indexed = b"diff --git a/x b/x\n--- a/x\n+++ b/x\n" + b"".join(
            f"@@ -{line} +{line} @@\n-old\n+new\n".encode() for line in range(1, 82, 10)
        )
        unindexed = b"Submodule x 0123456..89abcde:\n  > Updated dependency\n"
        for diff, name, row in ((indexed, "f0001-h000001.txt", "\tH1\t"),
                                (unindexed, "sections-000001.txt", "\t  patch=patch-000001.txt line=1\n")):
            with self.subTest(page=name), tempfile.TemporaryDirectory() as tmp:
                private = Path(tmp)
                package = private / "evidence"
                index = self.build_single_file_review(package, diff)
                receipt = private / "read-inventory"
                route = {"assignment": {"required_reads": dict(pages=[], changes=True)}}
                server, failed = role_tools.server(route, "reviewer", private, self.root, [package])

                header = self.inspect_reply(server, index, start=1, limit=3)
                self.assertNotIn("isError", header)
                self.assertIn("[more at line 4]", header["content"][0]["text"])
                self.assertFalse(receipt.exists())

                links = self.inspect_reply(server, index.with_name(name))
                self.assertNotIn("isError", links)
                self.assertIn(row, links["content"][0]["text"])
                self.assertFalse(receipt.exists())

                start, row = next((line, text) for line, text in enumerate(index.read_text().splitlines(), 1)
                                  if text.startswith("F1\t"))
                inventory = self.inspect_reply(server, index, start=start, limit=1)
                self.assertNotIn("isError", inventory)
                self.assertTrue(inventory["content"][0]["text"].startswith(f"{start}\t{row}\n"))
                self.assertTrue(receipt.exists())
                self.assertFalse(failed.exists())

    def test_navigation_recovers_a_middle_clipped_index_link(self):
        """A missing line number locates a clipped hunk link within the same round."""
        diff = b"diff --git a/x b/x\n--- a/x\n+++ b/x\n" + b"".join(
            f"@@ -{line} +{line} @@\n-old\n+new\n".encode() for line in range(1, 82, 10)
        )
        with tempfile.TemporaryDirectory() as tmp:
            private = Path(tmp)
            package = private / "evidence"
            index = self.build_single_file_review(package, diff)
            self.assertEqual(index.name, "index-000001.txt")
            route = {"assignment": {"required_reads": dict(pages=[], changes=True)}}
            server, failed = role_tools.server(route, "reviewer", private, self.root, [package])

            reply = self.inspect_reply(server, index)
            self.assertNotIn("isError", reply)
            text = reply["content"][0]["text"]
            self.assertTrue(nav.nav_page_fits(text.encode()))
            rows = [line.split("\t", 1) for line in text.splitlines()]
            expected = list(range(1, len(rows) + 1))
            self.assertEqual([int(number) for number, _ in rows], expected)
            self.assertIn(f"--- END PAGE (lines 1..{len(rows)}) ---", [row for _, row in rows])

            clipped = {int(number) for number, row in rows if not row.startswith("  hunks=")}
            missing = sorted(set(expected) - clipped)
            self.assertEqual(len(missing), 1)
            start = missing[0]
            self.assertTrue(1 < start < expected[-1])

            reply = self.inspect_reply(server, index, start=start, limit=1)
            self.assertNotIn("isError", reply)
            text = reply["content"][0]["text"]
            self.assertTrue(nav.nav_page_fits(text.encode()))
            self.assertEqual(text, f"{start}\t  hunks=f0001-h000001.txt (9 hunks)\n[more at line {start + 1}]")
            self.assertFalse(failed.exists())

    def test_patch_receipt_skips_repeat_scans_without_changing_line_numbers(self):
        """Navigation recovery preserves Git line numbers and grants credit for changed rows."""
        with tempfile.TemporaryDirectory() as tmp:
            private = Path(tmp)
            package = private / "evidence"
            index = self.build_single_file_review(package, b"diff --git a/x b/x\n@@ -1 +1 @@\n-old\r+fake\n+new\n")
            page = index.with_name("f0001-p000001.txt")
            original = page.read_bytes()
            rows = original.decode().splitlines()
            route = {"assignment": {"required_reads": dict(pages=[], changes=True)}}
            server, failed = role_tools.server(route, "reviewer", private, self.root, [package])

            def inspect(entry, **options):
                reply = self.inspect_reply(server, entry, **options)
                self.assertFalse(reply.get("isError"), reply)
                text = reply["content"][0]["text"]
                data = text.encode()
                lines = data.splitlines(keepends=True)
                self.assertLessEqual(len(data), nav.NAV_PAGE_MAX_BYTES)
                self.assertLessEqual(len(lines), nav.NAV_PAGE_MAX_LINES)
                self.assertLessEqual(max(map(len, lines), default=0), nav.NAV_LINE_MAX_BYTES)
                return text

            def recover(row):
                start = rows.index(row) + 1
                text = inspect(page, start=start, limit=1)
                self.assertEqual(text, f"{start}\t{row}\n[more at line {start + 1}]")
                return text

            receipt = private / "read-patch"
            with patch.object(role_tools, "_patch_delivered", wraps=role_tools._patch_delivered) as scan:
                recover("1\tdiff --git a/x b/x")
                self.assertFalse(receipt.exists())
                self.assertEqual(nav.nav_patch_line_numbers(recover("3\t-old\\x0d+fake")), {3})
                self.assertTrue(receipt.exists())
                self.assertEqual(inspect(page).encode(), numbered(original))
                self.assertEqual(nav.nav_patch_line_numbers(recover("4\t+new")), {4})
                self.assertEqual(scan.call_args_list, [])
                self.assertFalse(failed.exists())

            self.assertEqual(inspect(self.root / "missing.txt"), "Not found")
            diagnostics = role_tools.DIAGNOSTIC_MESSAGES
            for entry, code in (
                (page.parent / ".." / "full.diff", "path_outside_scope"),
                (page.with_name(nav.NAV_CHECKSUMS), "path_outside_scope"),
            ):
                with self.subTest(entry=entry):
                    self.assertEqual(inspect(entry), diagnostics[code])
                    self.assertFalse(failed.exists())

    def test_invalid_navigation_recovery_slice_allows_corrected_read(self):
        """A malformed cursor must leave the reviewer able to read and earn patch credit."""
        with tempfile.TemporaryDirectory() as tmp:
            private = Path(tmp)
            package = private / "evidence"
            index = self.build_single_file_review(package, b"diff --git a/x b/x\n@@ -1 +1 @@\n-old\n+new\n")
            page = index.with_name("f0001-p000001.txt")
            route = {"assignment": {"required_reads": dict(pages=[], changes=True)}}
            server, failed = role_tools.server(route, "reviewer", private, self.root, [package])
            damaged = private / "damaged-evidence"
            receipt = private / "read-patch"

            for options in (dict(start=0), dict(limit=9999), dict(start=0, limit=9999), dict(offset=-1)):
                with self.subTest(options=options):
                    reply = self.inspect_reply(server, page, **options)
                    self.assertNotIn("isError", reply)
                    text = reply["content"][0]["text"]
                    self.assertTrue(nav.nav_page_fits(text.encode()))
                    self.assertEqual(text, "Invalid navigation slice arguments: start >= 1, "
                                           "1 <= limit <= 2000, offset >= 0")
                    self.assertFalse(failed.exists())
                    self.assertFalse(damaged.exists())
                    self.assertFalse(receipt.exists())

            reply = self.inspect_reply(server, page)
            self.assertNotIn("isError", reply)
            self.assertEqual(reply["content"][0]["text"].encode(), numbered(page.read_bytes()))
            self.assertTrue(receipt.exists())
            self.assertFalse(failed.exists())
            self.assertFalse(damaged.exists())

    def test_navigation_recovery_past_page_end_allows_corrected_read(self):
        """A cursor past the page end must leave the reviewer able to earn patch credit."""
        with tempfile.TemporaryDirectory() as tmp:
            private = Path(tmp)
            package = private / "evidence"
            index = self.build_single_file_review(package, b"diff --git a/x b/x\n@@ -1 +1 @@\n-old\n+new\n")
            page = index.with_name("f0001-p000001.txt")
            route = {"assignment": {"required_reads": dict(pages=[], changes=True)}}
            server, failed = role_tools.server(route, "reviewer", private, self.root, [package])
            damaged = private / "damaged-evidence"
            receipt = private / "read-patch"

            reply = self.inspect_reply(server, page, start=151)
            self.assertNotIn("isError", reply)
            text = reply["content"][0]["text"]
            self.assertTrue(text.startswith("End of navigation page."), text)
            self.assertTrue(nav.nav_page_fits(text.encode()))
            self.assertFalse(failed.exists())
            self.assertFalse(damaged.exists())
            self.assertFalse(receipt.exists())

            reply = self.inspect_reply(server, page)
            self.assertNotIn("isError", reply)
            self.assertEqual(reply["content"][0]["text"].encode(), numbered(page.read_bytes()))
            self.assertTrue(receipt.exists())
            self.assertFalse(failed.exists())
            self.assertFalse(damaged.exists())

    def test_missing_or_changed_navigation_evidence_allows_inconclusive(self):
        """Even a previously delivered page must match the round on each read."""
        diff = b"diff --git a/x b/x\n@@ -1 +1 @@\n-old\n+new\n"
        diagnostic = ("Review navigation evidence is missing, changed, or invalid. "
                      "Explain the limitation and report INCONCLUSIVE.")
        for damage in ("replaced", "missing", "malformed", "oversized"):
            with self.subTest(damage=damage), tempfile.TemporaryDirectory() as tmp:
                private = Path(tmp)
                package = private / "evidence"
                index = self.build_single_file_review(package, diff)
                page = index.with_name("f0001-p000001.txt")
                original = page.read_bytes()
                route = {"assignment": {"required_reads": dict(pages=[], changes=True)}}
                server, failed = role_tools.server(route, "reviewer", private, self.root, [package])
                damaged = private / "damaged-evidence"

                reply = self.inspect_reply(server, page)
                self.assertNotIn("isError", reply)
                self.assertEqual(reply["content"][0]["text"].encode(), numbered(original))
                self.assertTrue((private / "read-patch").exists())
                self.assertFalse(damaged.exists())

                if damage == "missing":
                    page.unlink()
                else:
                    changed = {
                        "replaced": original.replace(b"+new", b"+bad"),
                        "malformed": original.replace(nav.NAV_HEADER_PREFIX, b"invalid ", 1),
                        "oversized": original + b"x\n" * nav.NAV_PAGE_MAX_BYTES,
                    }[damage]
                    replacement = private / "replacement"
                    replacement.write_bytes(changed)
                    replacement.replace(page)

                reply = self.inspect_reply(server, page)
                self.assertNotIn("isError", reply)
                self.assertEqual(reply["content"][0]["text"], diagnostic)
                self.assertTrue(damaged.exists())
                self.assertFalse(failed.exists())

    def test_unlisted_navigation_page_allows_corrected_read(self):
        """A mistyped page selector must leave the round usable for a corrected read."""
        with tempfile.TemporaryDirectory() as tmp:
            private = Path(tmp)
            package = private / "evidence"
            index = self.build_single_file_review(package, b"diff --git a/x b/x\n@@ -1 +1 @@\n-old\n+new\n")
            page = index.with_name("f0001-p000001.txt")
            manifest = json.loads((package / "manifest.json").read_bytes())
            reading = dict(pages=[], changes=True, nav_checksums_sha256=manifest["navigation"]["checksums_sha256"],
                           nav_scope="base...head")
            route = {"assignment": {"required_reads": reading}}
            server, failed = role_tools.server(route, "reviewer", private, self.root, [package])
            damaged = private / "damaged-evidence"
            receipt = private / "read-patch"

            reply = self.inspect_reply(server, index.with_name("f0099-p000001.txt"))
            self.assertNotIn("isError", reply)
            self.assertEqual(reply["content"][0]["text"], "Not found")
            self.assertFalse(damaged.exists())
            self.assertFalse(failed.exists())
            self.assertFalse(receipt.exists())

            reply = self.inspect_reply(server, page)
            self.assertNotIn("isError", reply)
            self.assertEqual(reply["content"][0]["text"].encode(), numbered(page.read_bytes()))
            self.assertTrue(receipt.exists())
            self.assertFalse(damaged.exists())
            self.assertFalse(failed.exists())

    def test_malformed_navigation_selector_allows_corrected_read(self):
        """A malformed filename leaves the round usable for a corrected patch read."""
        with tempfile.TemporaryDirectory() as tmp:
            private = Path(tmp)
            package = private / "evidence"
            index = self.build_single_file_review(package, b"diff --git a/x b/x\n@@ -1 +1 @@\n-old\n+new\n")
            page = index.with_name("f0001-p000001.txt")
            manifest = json.loads((package / "manifest.json").read_bytes())
            reading = dict(pages=[], changes=True, nav_checksums_sha256=manifest["navigation"]["checksums_sha256"],
                           nav_scope="base...head")
            route = {"assignment": {"required_reads": reading}}
            server, failed = role_tools.server(route, "reviewer", private, self.root, [package])
            damaged = private / "damaged-evidence"
            receipt = private / "read-patch"

            reply = self.inspect_reply(server, index.with_name("f001-p000001.txt"))
            self.assertNotIn("isError", reply)
            text = reply["content"][0]["text"]
            self.assertTrue(nav.nav_page_fits(text.encode()))
            self.assertEqual(text, "Invalid navigation page selector. "
                                   "Use exact filenames linked from nav/index-000001.txt.")
            self.assertFalse(failed.exists())
            self.assertFalse(damaged.exists())
            self.assertFalse(receipt.exists())

            overlong_index = index.with_name("index-" + "0" * 300 + "1.txt")
            reply = self.inspect_reply(server, overlong_index)
            self.assertNotIn("isError", reply)
            text = reply["content"][0]["text"]
            self.assertLess(len(text.encode()), 256)
            self.assertTrue(text.startswith("Invalid navigation page selector. "), text)
            self.assertIn("Use exact filenames linked from nav/index-000001.txt.", text)
            self.assertFalse(failed.exists())
            self.assertFalse(damaged.exists())
            self.assertFalse(receipt.exists())

            reply = self.inspect_reply(server, page)
            self.assertNotIn("isError", reply)
            self.assertEqual(reply["content"][0]["text"].encode(), numbered(page.read_bytes()))
            self.assertTrue(receipt.exists())
            self.assertFalse(failed.exists())
            self.assertFalse(damaged.exists())

            self.assertFalse(self.inspect_reply(server, index.parent).get("isError"))
            self.assertFalse(failed.exists())
            refused = self.inspect_reply(server, index.with_name(nav.NAV_CHECKSUMS))
            self.assertEqual(refused["content"][0]["text"], "File operation is outside the assigned scope")
            self.assertFalse(failed.exists())

    def test_dispatch_binding_rejects_coordinated_navigation_replacement(self):
        """A matching page, ledger and manifest cannot change the dispatched evidence."""
        with tempfile.TemporaryDirectory() as tmp:
            private = Path(tmp)
            package = private / "evidence"
            index = self.build_single_file_review(package, b"diff --git a/x b/x\n@@ -1 +1 @@\n-old\n+new\n")
            page = index.with_name("f0001-p000001.txt")
            checksums = index.with_name(nav.NAV_CHECKSUMS)
            manifest_path = package / "manifest.json"
            manifest = json.loads(manifest_path.read_bytes())
            binding = (manifest["navigation"]["checksums_sha256"], "base...head")
            reading = dict(pages=[], changes=True, nav_checksums_sha256=binding[0], nav_scope=binding[1])
            route = {"assignment": {"required_reads": reading}}
            server, failed = role_tools.server(route, "reviewer", private, self.root, [package])

            original = page.read_bytes()
            fake_page = original.replace(b"+new\n", b"+bad\n")
            fake_checksums = checksums.read_bytes().replace(
                hashlib.sha256(original).hexdigest().encode(), hashlib.sha256(fake_page).hexdigest().encode()
            )
            manifest["navigation"]["checksums_sha256"] = hashlib.sha256(fake_checksums).hexdigest()
            self.assertNotEqual(manifest["navigation"]["checksums_sha256"], binding[0])
            for path, data in ((page, fake_page), (checksums, fake_checksums),
                               (manifest_path, json.dumps(manifest).encode())):
                replacement = private / path.name
                replacement.write_bytes(data)
                replacement.chmod(path.stat().st_mode & 0o777)
                replacement.replace(path)
            nav.verify_review_navigation(package, manifest, package)

            with self.assertRaises(role_tools.NavigationEvidenceError):
                role_tools.file_tool(self.root, [package], "inspect_path", dict(path=page),
                                     nav_binding=binding, nav_cache={})
            reply = self.inspect_reply(server, page)
            self.assertNotIn("isError", reply)
            self.assertEqual(reply["content"][0]["text"],
                             "Review navigation evidence is missing, changed, or invalid. "
                             "Explain the limitation and report INCONCLUSIVE.")
            self.assertTrue((private / "damaged-evidence").exists())
            self.assertFalse((private / "read-patch").exists())
            self.assertFalse(failed.exists())

    def test_navigation_reuses_the_dispatched_ledger_across_pages(self):
        """Page reads share one ledger scan and cache only the authenticated revision."""
        with tempfile.TemporaryDirectory() as tmp:
            package = Path(tmp) / "evidence"
            index = self.build_single_file_review(package, b"diff --git a/x b/x\n@@ -1 +1 @@\n-old\n+new\n")
            page = index.with_name("f0001-p000001.txt")
            checksums = index.with_name(nav.NAV_CHECKSUMS)
            binding = (hashlib.sha256(checksums.read_bytes()).hexdigest(), "base...head")
            info = checksums.stat()
            revision = (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)
            cache = {}

            with patch.object(nav, "_ordered_checksums", wraps=nav._ordered_checksums) as ordered:
                for entry in (index, page, index):
                    with self.subTest(page=entry.name):
                        result = role_tools.file_tool(self.root, [package], "inspect_path", dict(path=entry),
                                                      nav_binding=binding, nav_cache=cache)
                        self.assertEqual(result.encode(), numbered(entry.read_bytes()))
                        self.assertEqual(list(cache.values()), [(revision, b"scope: base...head", info.st_size)])
            self.assertEqual(ordered.call_count, 1)

    def test_navigation_recovery_skips_an_exhausted_max_width_row(self):
        """A recovery cursor at a row's end must still deliver and credit the next change."""
        with tempfile.TemporaryDirectory() as tmp:
            private = Path(tmp)
            package = private / "evidence"
            # Fill the last fragment of a long context line immediately before the deletion.
            diff = b"diff --git a/x b/x\n@@ -1,2 +1,2 @@\n " + b"x" * 4939 + b"\n-old\n+new\n"
            index = self.build_single_file_review(package, diff)
            page = index.with_name("f0001-p000001.txt")
            rows = page.read_text().splitlines()
            changed_line = rows.index("4\t-old") + 1
            row_line = changed_line - 1
            row_text = rows[row_line - 1]
            self.assertTrue(row_text.startswith("3:"))
            self.assertEqual(len(row_text.encode()) + 1, nav.NAV_LINE_MAX_BYTES - 4)
            route = {"assignment": {"required_reads": dict(pages=[], changes=True)}}
            server, failed = role_tools.server(route, "reviewer", private, self.root, [package])
            receipt = private / "read-patch"

            for offset in (len(row_text), len(row_text) + 1):
                with self.subTest(offset=offset):
                    receipt.unlink(missing_ok=True)
                    options = dict(start=row_line, limit=2, offset=offset)
                    text, credited = role_tools.file_tool(self.root, [package], "inspect_path",
                                                          dict(path=page, **options), with_source=True)
                    self.assertTrue(nav.nav_page_fits(text.encode()))
                    expected = f"{changed_line}\t4\t-old\n[more at line {changed_line + 1}]"
                    if offset == len(row_text):
                        expected = f"{row_line}\t\n{expected}"
                    self.assertEqual(text, expected)
                    self.assertTrue(credited)

                    reply = self.inspect_reply(server, page, **options)
                    self.assertNotIn("isError", reply)
                    self.assertEqual(reply["content"][0]["text"], text)
                    self.assertTrue(receipt.exists())
            self.assertFalse(failed.exists())

    def test_patch_credit_follows_changed_lines_across_all_display_views(self):
        """Patch receipts require real changed lines even when an offset exposes a forged row label."""
        header = (b"diff --git a/x b/x\nold mode 100644\nnew mode 100755\n--- a/x\n+++ b/x\n"
                  b"@@ -1,2 +1,2 @@\n")
        diff = header + b" 8\t+fake\r\xff\\" + b"x" * 70000 + b"\n--- old\n+\n"
        with tempfile.TemporaryDirectory() as tmp:
            private = Path(tmp)
            package = private / "evidence"
            index = self.build_single_file_review(package, diff)
            first = index.with_name("f0001-p000001.txt")
            route = {"assignment": {"required_reads": dict(pages=[], changes=True)}}
            server, _ = role_tools.server(route, "reviewer", private, self.root, [package])
            receipt = private / "read-patch"

            def inspect(entry, **options):
                reply = self.inspect_reply(server, entry, **options)
                self.assertNotIn("isError", reply)
                return reply["content"][0]["text"]

            first_text = inspect(first)
            self.assertFalse(receipt.exists())
            first_rows = (row.split("\t", 1) for row in first_text.splitlines())
            start, row = next((int(number), row) for number, row in first_rows if row.startswith("7:0+\t"))
            offset = row.index("8\t+fake")
            recovered = inspect(first, start=start, limit=1, offset=offset)
            self.assertTrue(recovered.startswith(f"{start}\t8\t+fake\\x0d\\xff\\\\"))
            self.assertEqual(nav.nav_patch_line_numbers(recovered), {8})
            self.assertFalse(receipt.exists())

            changed = next(page for page in first.parent.glob("f0001-p*.txt") if b"\n9\t+\n" in page.read_bytes())
            changed_text = inspect(changed)
            self.assertTrue(receipt.exists())
            receipt.unlink()
            changed_rows = (row.split("\t", 1) for row in changed_text.splitlines())
            start = next(int(number) for number, row in changed_rows if row == "9\t+")
            self.assertTrue(inspect(changed, start=start, limit=1).startswith(f"{start}\t9\t+\n"))
            self.assertTrue(receipt.exists())

    def test_metadata_only_reviews_require_an_actual_file_change(self):
        """Binary files, empty files and pure moves have no added or deleted hunk lines."""
        for change in ("Binary files a/x and b/x differ", "new file mode 100644", "deleted file mode 100644",
                       "old mode 100755", "new mode 100644", "rename from x", "rename to y",
                       "copy from x", "copy to y"):
            with self.subTest(change=change):
                (self.root / "full.diff").write_text(f"diff --git a/x b/y\n{change}\n")
                for start in (1, 2):
                    args = dict(path="full.diff", start=start, limit=1)
                    self.assertEqual(role_tools.file_tool(self.root, [], "inspect_path", args,
                                                          with_source=True)[1], start == 2)

    def test_untraversable_private_override_does_not_block_unrelated_source_or_evidence(self):
        """A missing identity for an inactive profile cannot make every role's inputs unreadable."""
        import errno
        source = self.root / "AGENTS.md"
        source.write_text("Project instructions")
        inactive = self.root / "inactive" / "private"
        inactive.parent.mkdir()
        inactive.write_text("unused marker")
        original = os.lstat

        def lookup(path, *args, **kwargs):
            if path in (inactive, str(inactive)):
                raise OSError(failure, "inactive path")
            return original(path, *args, **kwargs)

        with tempfile.TemporaryDirectory() as tmp:
            private = Path(tmp)
            evidence = private / "evidence"
            evidence.mkdir()
            page = evidence / "page-000001.txt"
            page.write_text("Assigned page")
            with patch.dict(os.environ, {"CODEX_AUTH_PATH": str(inactive)}):
                server, failed = role_tools.server({}, "reviewer", private, self.root, [evidence])
            protected = json.loads(Path(server["args"][-1]).read_bytes())["protected"]
            self.assertIn(str(inactive), protected)
            with patch.object(os, "lstat", lookup):
                for failure in (errno.EACCES, errno.EPERM):
                    instructions = workflow.repository_instruction_evidence(self.root, private={inactive})
                    self.assertIn(("AGENTS.md", "Project instructions"), instructions)
                    for path in (source, page):
                        with self.subTest(errno=failure, path=path):
                            reply = self.inspect_reply(server, path)
                            self.assertIn(path.read_text(), reply["content"][0]["text"])
                            self.assertFalse(failed.exists())
                            self.assertFalse(failed.with_name("damaged-evidence").exists())
                    for entry in ("inactive/private", "INACTIVE/PRIVATE"):
                        with self.assertRaises(ValueError):
                            role_tools.file_tool(self.root, [], "inspect_path", dict(path=entry), protected=protected)
                    self.assertEqual(role_tools.file_tool(self.root, [], "save_file", dict(path="work", text="ok"),
                                                          ["work"], protected), "Saved")
                failure = errno.EIO
                with self.assertRaises(OSError):
                    role_tools.file_tool(self.root, [], "inspect_path", dict(path="AGENTS.md"), protected=protected)

    def test_permission_denied_on_an_authorized_review_read_is_only_a_limitation(self):
        """Protected names receive only a refusal. Unverified reads remain failures."""
        nested = self.root / "nested"
        nested.mkdir()
        source = nested / "AGENTS.md"
        source.write_text("instructions")
        (self.root / "linked").mkdir()
        (self.root / "linked/AGENTS.md").write_text("other")
        (self.root / "alias").hardlink_to(self.root / "linked/AGENTS.md")
        (self.root / "link").symlink_to(nested, target_is_directory=True)
        original = os.open

        def deny(name, *args, **kwargs):
            if name == blocked:
                raise PermissionError
            return original(name, *args, **kwargs)
        cases = (
            ("reviewer", "nested/AGENTS.md", "AGENTS.md", True),
            ("reviewer", "nested/AGENTS.md", "nested", True),
            ("reviewer", "nested", "nested", True),
            ("worker", "nested/AGENTS.md", "nested", False),
            ("scout", "nested/AGENTS.md", "nested", False),
            ("scout", "nested/AGENTS.md", "AGENTS.md", False),
            ("reviewer", "../.git/AGENTS.md", "AGENTS.md", False),
            ("reviewer", ".git/AGENTS.md", "AGENTS.md", False),
            ("reviewer", "nested/.git/config", "nested", False),
            ("reviewer", "nested/../.git/config", "nested", False),
            ("reviewer", "linked/AGENTS.md", "AGENTS.md", False),
            ("reviewer", "link/AGENTS.md", "nested", False),
        )
        for role, entry, blocked, allowed in cases:
            with self.subTest(role=role, entry=entry, blocked=blocked), tempfile.TemporaryDirectory() as tmp:
                server, failed = role_tools.server({}, role, Path(tmp), self.root, [])
                with patch.object(os, "open", deny):
                    reply = self.inspect_reply(server, entry)
                protected = ".git" in Path(entry).parts
                self.assertEqual(reply.get("isError", False), not (allowed or protected))
                self.assertNotIn("instructions", reply["content"][0]["text"])
                self.assertEqual("limitation in Coverage" in reply["content"][0]["text"], allowed)
                self.assertFalse(failed.with_name("damaged-evidence").exists())
                self.assertEqual(failed.exists(), not (allowed or protected))

    def test_live_and_recorded_text_preserve_endings_and_report_invalid_utf8(self):
        """An immutable source page must not silently normalize bytes under review."""
        import subprocess
        (self.root / "mixed").write_bytes(b"first\r\nsecond\rthird\nlast")
        (self.root / "invalid").write_bytes(b"bad\xff")
        workflow.gw.git(self.root, "-c", "core.autocrlf=false", "add", "mixed", "invalid")
        workflow.gw.git(self.root, "commit", "-m", "Source bytes")
        route = {"assignment": {"review_head": workflow.gw.head_sha(self.root)}}
        with tempfile.TemporaryDirectory() as tmp:
            server, failed = role_tools.server(route, "reviewer", Path(tmp), self.root, [])
            for name in ("inspect_path", "history"):
                calls = [dict(entry="mixed"), dict(entry="mixed", start=2, limit=1), dict(entry="invalid")]
                payload = "".join(json.dumps(dict(id=i, method="tools/call",
                                  params=dict(name=name, arguments=args))) + "\n" for i, args in enumerate(calls))
                output = subprocess.check_output([server["command"], *server["args"]], input=payload, text=True)
                first, page, bad = [json.loads(line)["result"] for line in output.splitlines()]
                self.assertEqual(first["content"][0]["text"], "1\tfirst\r\n2\tsecond\r3\tthird\n4\tlast")
                self.assertEqual(page["content"][0]["text"], "2\tsecond\r[more at line 3]")
                self.assertFalse(bad.get("isError"))
                self.assertIn("UTF-8", bad["content"][0]["text"])
                self.assertIn("limitation in Coverage", bad["content"][0]["text"])
                self.assertFalse(failed.exists())
                self.assertFalse(failed.with_name("damaged-evidence").exists())

    def test_scoped_history_requires_reachable_commits_even_in_a_shared_store(self):
        """An alternate can contain another project's commits as well as this repository's HEAD."""
        import subprocess
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "repo"
            other = Path(tmp) / "other"
            def git(repo, *args):
                return subprocess.check_output(["git", "-c", "user.name=Test", "-c", "user.email=test@example.org",
                                                *args], cwd=repo, text=True).strip()
            for repo in (root, other):
                repo.mkdir()
                git(repo, "init", "-q")
                (repo / "file").write_text(repo.name)
                git(repo, "add", "file")
                git(repo, "commit", "-qm", repo.name)
            head, foreign = (git(repo, "rev-parse", "HEAD") for repo in (root, other))
            store = {"GIT_ALTERNATE_OBJECT_DIRECTORIES": str(other / ".git/objects")}
            # Local grafts can otherwise make a foreign object look like an ancestor.
            (root / ".git/info").mkdir(exist_ok=True)
            (root / ".git/info/grafts").write_text(f"{head} {foreign}\n")
            for args in (dict(commit=foreign), dict(base=head, head=foreign), dict(base=foreign, head=head)):
                with self.subTest(args=args), self.assertRaises(ValueError):
                    role_tools.history(root, args, store)
            (root / ".git/info/grafts").unlink()
            with patch.dict(os.environ, store):
                for ref in ("refs/replace/" + head, "refs/notes/review", "refs/stash"):
                    git(root, "update-ref", ref, foreign)
                    for args in (dict(commit=foreign), dict(base=head, head=foreign), dict(base=foreign, head=head)):
                        with self.subTest(ref=ref, args=args), self.assertRaises(ValueError):
                            role_tools.history(root, args, store)
                    self.assertIn("+repo", role_tools.history(root, dict(commit=head), store))
                    git(root, "update-ref", "-d", ref)
                for ref in ("refs/tags/release", "refs/remotes/origin/main", "refs/heads/other"):
                    git(root, "update-ref", ref, foreign)
                    self.assertIn("+other", role_tools.history(root, dict(commit=foreign), store))
                    git(root, "update-ref", "-d", ref)
            git(root, "checkout", "--detach", "-q")
            git(root, "commit", "--allow-empty", "-qm", "detached")
            detached = git(root, "rev-parse", "HEAD")
            self.assertIn("+repo", role_tools.history(root, dict(commit=head), store))
            self.assertIn(detached, role_tools.history(root, dict(base=head, head=detached), store))

    def test_worker_checks_protected_entries_by_identity_before_mutating_them(self):
        """A filesystem can resolve an alternate spelling to a protected file or directory."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            git = root / ".git"
            git.mkdir()
            binding = root / ".agent-box.json"
            binding.write_text("keep")
            (root / "ordinary").write_text("source")
            store = root / "metadata"
            store.mkdir()
            protected = [store]
            def apply(action, name, **fields):
                return role_tools.file_tool(root, [], action, dict(path=name, **fields), ["."], protected)
            for action in ("save_file", "edit_file", "remove_file", "move_file"):
                alias = root / action
                alias.hardlink_to(binding)
                with self.subTest(action=action):
                    with self.assertRaises(ValueError):
                        apply(action, alias.name, text="new", old="keep", new="new", destination="other")
                    self.assertTrue(binding.samefile(alias))
            # Simulate case-insensitive directory lookup on a Linux test volume.
            def lookup(operation):
                def case_insensitive(path, *args, **kwargs):
                    if kwargs.get("dir_fd") is not None and path in (".GIT", "METADATA", ".AGENT-BOX.JSON"):
                        path = path.lower()
                    return operation(path, *args, **kwargs)
                return case_insensitive
            with patch.object(os, "open", lookup(os.open)), patch.object(os, "mkdir", lookup(os.mkdir)), \
                    patch.object(os, "stat", lookup(os.stat)):
                with self.assertRaises(ValueError):
                    apply("save_file", ".AGENT-BOX.JSON", text="new")
                for alias in (".GIT", "METADATA"):
                    with self.assertRaises(ValueError):
                        apply("save_file", alias + "/nested/file", text="new")
                    with self.assertRaises(ValueError):
                        apply("move_file", "ordinary", destination=alias + "/moved")
            self.assertEqual((root / "ordinary").read_text(), "source")
            self.assertFalse(any(git.iterdir()) or any(store.iterdir()))

    def test_worker_grants_exclude_the_active_in_tree_git_index_and_objects(self):
        """A custom index stores staged work even when it looks like a regular project file."""
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, GIT_INDEX_FILE="staged",
                                                             GIT_OBJECT_DIRECTORY="objects"):
            root = Path(tmp)
            (root / "staged").write_bytes(b"keep")
            role_tools.server({}, "worker", root, root, [])
            protected = json.loads((root / "scope.json").read_bytes())["protected"]
            for entry in ("staged", "staged.lock", "objects/pack/index"):
                with self.assertRaises(ValueError):
                    role_tools.file_tool(root, [], "save_file", dict(path=entry, text="lost"), ["."], protected)
            with self.assertRaises(ValueError):
                role_tools.file_tool(root, [], "remove_file", dict(path="staged"), ["."], protected)
            self.assertEqual((root / "staged").read_bytes(), b"keep")

    def test_project_wide_worker_cannot_remove_objects_reached_through_git_alternates(self):
        """Git resolves quoted search paths and recursive alternate databases outside .git."""
        import subprocess
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            root = base / "repo"
            subprocess.run(["git", "init", "-q", root], check=True)
            first, second = root / "shared:objects", root / "nested é\nobjects"
            (first / "info").mkdir(parents=True)
            second.mkdir()
            (first / "info/alternates").write_text(json.dumps(str(second), ensure_ascii=False) + "\n")
            with patch.dict(os.environ, GIT_OBJECT_DIRECTORY=str(second)):
                oid = subprocess.check_output(["git", "hash-object", "-w", "--stdin"], cwd=root, input=b"history").decode().strip()
            entry = (second / oid[:2] / oid[2:]).relative_to(root)
            with patch.dict(os.environ, GIT_ALTERNATE_OBJECT_DIRECTORIES=json.dumps(first.name)):
                role_tools.server({}, "worker", base, root, [])
                protected = json.loads((base / "scope.json").read_bytes())["protected"]
                with self.assertRaises(ValueError):
                    role_tools.file_tool(root, [], "remove_file", dict(path=entry), ["."], protected)
                with self.assertRaises(ValueError):
                    role_tools.file_tool(root, [], "save_file", dict(path=first / "pack/new", text="x"), ["."], protected)
                self.assertEqual(subprocess.check_output(["git", "cat-file", "blob", oid], cwd=root), b"history")

    def test_stale_nested_pointer_does_not_block_scoped_work_or_disable_live_store_checks(self):
        """An ignored vendor tree may outlive its separate Git metadata."""
        with tempfile.TemporaryDirectory() as tmp:
            private = Path(tmp)
            root = private / "repo"
            stale = root / "vendor/stale"
            stale.mkdir(parents=True)
            workflow.gw.git(root, "init", "-q")
            (root / ".gitignore").write_text("vendor/\n")
            live = root / "vendor/live"
            workflow.gw.git(root, "init", "-q", "--separate-git-dir", str(root / "metadata"), str(live))
            pool = root / "pool"
            pool.mkdir()
            alternates = root / "metadata/objects/info/alternates"
            alternates.write_text(str(pool) + "\n")
            for pointer in ("gitdir: ../../missing", "gitdir: " + str(private / "missing"), "not a pointer"):
                (stale / ".git").write_text(pointer + "\n")
                role_tools.server({"assignment": {"writes": ["README.md"]}}, "worker", private, root, [])
                config = json.loads((private / "scope.json").read_bytes())
                self.assertIn(str(pool), config["protected"])
                role_tools.file_tool(root, [], "save_file", dict(path="README.md", text="ok"),
                                     config["assignment"]["writes"], config["protected"])
                self.assertEqual((root / "README.md").read_text(), "ok")
            with self.assertRaises(AgentBoxError):
                role_tools.server({}, "worker", private, stale, [])
            with patch("agent_box.repo_binding.alternate_object_dirs", side_effect=AgentBoxError("unverified")):
                with self.assertRaisesRegex(AgentBoxError, "unverified"):
                    role_tools.server({}, "worker", private, root, [])

    def test_nested_git_stores_are_private_across_worktrees_and_recursive_alternates(self):
        """An alternate can look like an unrelated sibling of a nested repository."""
        import subprocess
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            root = base / "repo"
            first, second = root / "pool", root / "loose"
            (first / "info").mkdir(parents=True)
            second.mkdir()
            (first / "info/alternates").write_text("../loose\n")
            workflow.gw.git(root, "init", "-q")
            with patch.dict(os.environ, GIT_OBJECT_DIRECTORY=str(second)):
                oid = subprocess.check_output(["git", "hash-object", "-w", "--stdin"], cwd=root, input=b"content").decode().strip()
            for mode in ("normal", "separate", "linked"):
                child = root / mode
                with self.subTest(mode=mode):
                    if mode == "linked":
                        owner = base / "owner"
                        workflow.gw.git(root, "init", "-q", str(owner))
                        workflow.gw.git(owner, "-c", "user.name=Test", "-c", "user.email=test@example.org",
                                        "commit", "--allow-empty", "-qm", "Initial")
                        workflow.gw.git(owner, "worktree", "add", "-q", "--detach", str(child))
                    else:
                        args = ["--separate-git-dir", str(base / "metadata")] if mode == "separate" else []
                        workflow.gw.git(root, "init", "-q", *args, str(child))
                    common = Path(workflow.gw.git(child, "rev-parse", "--path-format=absolute", "--git-common-dir"))
                    alternates = common / "objects/info/alternates"
                    alternates.write_text(str(first) + "\n")
                    self.assertEqual(workflow.gw.git(child, "cat-file", "blob", oid), "content")
                    role_tools.server({}, "worker", base, root, [])
                    protected = json.loads((base / "scope.json").read_bytes())["protected"]
                    with self.assertRaises(ValueError):
                        role_tools.file_tool(root, [], "remove_file", dict(path=second / oid[:2] / oid[2:]), ["."], protected)
                    with self.assertRaises(ValueError):
                        role_tools.file_tool(root, [], "save_file", dict(path=first / "pack/new", text="x"), ["."], protected)
                    alternates.unlink()

    def test_dotfiles_checkout_excludes_integration_logins_from_files_and_git_patches(self):
        """A reviewer of dotfiles can be routed to a provider unrelated to the local logins."""
        from agent_box import paths
        home = self.root
        config = home / ".config"
        entries = (".config/gh/hosts.yml", ".config/glab-cli/config.yml", ".config/git/config",
                   ".git-credentials", ".gitconfig", ".config/helm/registry/config.json",
                   ".config/containers/auth.json", ".config/yandex-cloud/config.yaml", ".aws/credentials",
                   ".kube/config", "xdg/gh/hosts.yml", "xdg/glab-cli/config.yml", "hub/hosts.yml",
                   "lab/config.yml", "active-kubeconfig", "second-kubeconfig", "private[1]/login")
        for entry in entries:
            file = home / entry
            file.parent.mkdir(parents=True, exist_ok=True)
            file.write_text("private-fixture")
        (config / "editor").write_text("public")
        (home / "hub/alias").symlink_to(home / "private[1]/login")
        workflow.gw.git(home, "add", "-f", ".config/gh/hosts.yml", "private[1]/login", ".config/editor")
        workflow.gw.git(home, "commit", "-m", "Mixed files")
        head = workflow.gw.head_sha(home)
        overrides = dict(XDG_CONFIG_HOME=str(home / "xdg"), GH_CONFIG_DIR=str(home / "hub"),
                         GLAB_CONFIG_DIR=str(home / "lab"), REGISTRY_AUTH_FILE=str(home / "private[1]/login"),
                         KUBECONFIG=os.pathsep.join(str(home / name) for name in ("active-kubeconfig", "second-kubeconfig")))
        for root in (home, config, config / "gh"):
            with (self.subTest(root=root), tempfile.TemporaryDirectory() as tmp,
                  patch.object(paths, "HOST_HOME", home), patch.dict(os.environ, overrides)):
                role_tools.server({}, "reviewer", Path(tmp), root, [])
                protected = json.loads((Path(tmp) / "scope.json").read_bytes())["protected"]
                for entry in entries:
                    if not (home / entry).is_relative_to(root):
                        continue
                    with self.subTest(entry=entry), self.assertRaises(ValueError):
                        role_tools.file_tool(root, [], "inspect_path", dict(path=home / entry), protected=protected)
                if root == home:
                    with self.assertRaises(ValueError):
                        role_tools.history(root, dict(entry=".config/gh/hosts.yml"), review_head=head, protected=protected)
                    diff = role_tools.history(root, dict(commit=head), protected=protected)
                    self.assertNotIn("private-fixture", diff)
                    self.assertIn("+public", diff)
                    self.assertNotIn("hosts.yml", role_tools.history(root, {}, protected=protected))

    def test_roles_protect_both_inherited_and_box_specific_integration_paths(self):
        """A box override changes the active path without making the shell's credentials public."""
        with tempfile.TemporaryDirectory() as tmp:
            home = self.root
            config_dir = home / "hub"
            config_dir.mkdir()
            paths = ("shell", "box", "second", "hub/hosts.yml", "registry", "override")
            for name in paths:
                (home / name).write_text("synthetic")
            conf = config.Config()
            conf.box.env.set = dict(KUBECONFIG=os.pathsep.join((str(home / "box"), "second")),
                                    GH_CONFIG_DIR=str(config_dir), REGISTRY_AUTH_FILE=str(home / "registry"))
            for role in ("scout", "reviewer", "worker", "sync"):
                with patch.dict(os.environ, KUBECONFIG=str(home / "shell"),
                                AGENT_BOX_ENV_KUBECONFIG=str(home / "override")):
                    role_tools.server({}, role, Path(tmp), home, [], config=conf)
                protected = json.loads((Path(tmp) / "scope.json").read_bytes())["protected"]
                for name in paths:
                    with self.subTest(role=role, name=name), self.assertRaises(ValueError):
                        role_tools.file_tool(home, [], "inspect_path", {"path": name}, protected=protected)

    def test_selected_file_links_protect_checkout_targets_after_rendering(self):
        """A role must not recover a forwarded login by addressing the host link's target directly."""
        import hashlib
        from agent_box import aws_cloud, paths, runtime
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            aws = base / "aws"
            aws.mkdir()
            (aws / "config").write_text("[profile role]\nrole_arn = test\nsource_profile = user\n"
                                        "[profile user]\nlogin_session = sample\n"
                                        "[profile team]\nsso_session = corp\nsso_account_id = 1\nsso_role_name = test\n"
                                        "[sso-session corp]\nsso_start_url = https://example.invalid\nsso_region = test\n")
            links = (base / "kube/dev", base / "yc/credentials/local",
                     aws / "login/cache" / (hashlib.sha256(b"sample").hexdigest() + ".json"),
                     aws / "sso/cache" / (hashlib.sha1(b"corp").hexdigest() + ".json"))
            targets = [self.root / f"ordinary-{i}" for i in range(len(links))]
            for link, target in zip(links, targets):
                target.write_text("synthetic")
                link.parent.mkdir(parents=True, exist_ok=True)
                link.symlink_to(target)
            saved = config.Config()
            saved.credentials.kubernetes.files = ["dev"]
            saved.credentials.cloud.aws = ["role"]
            launch = config.effective_config(saved)
            launch.credentials.kubernetes.files = []
            launch.credentials.cloud.yc = ["local"]
            launch.credentials.cloud.aws = ["team"]
            with (patch.object(paths, "KUBECONFIG_DIR", base / "kube"),
                  patch.object(paths, "YC_CONFIG_DIR", base / "yc"),
                  patch.object(aws_cloud, "AWS_CONFIG_DIR", aws)):
                for rendered in (False, True):
                    if rendered:
                        runtime.sync_tracker_runtime(launch, base, policy=True, container=True)
                        for link in links:
                            link.unlink()
                        with patch.dict(os.environ, AGENT_BOX_RUNTIME_CONFIG=str(base / "config.json")):
                            launch = config.effective_config()
                    private = workflow.private_inputs(self.root, launch)
                    role_tools.server({}, "reviewer", base, self.root, [], config=launch)
                    hidden = json.loads((base / "scope.json").read_bytes())["protected"]
                    for target in targets:
                        with self.subTest(rendered=rendered, target=target):
                            self.assertTrue(workflow.private_input(target, private))
                            with self.assertRaises(ValueError):
                                role_tools.file_tool(self.root, [], "inspect_path", {"path": target.name}, protected=hidden)

    def test_rendered_sessions_keep_saved_and_overridden_login_paths_without_environment_values(self):
        """Changing accounts at launch must not authorize a role to read the previous login."""
        from agent_box import runtime
        saved, active = self.root / "saved", self.root / "active"
        for home in (saved, active):
            home.mkdir()
            (home / "config.yaml").write_text("synthetic-only")
        kube = self.root / "cluster"
        kube.write_text("synthetic-only")
        base = config.Config()
        base.box.env.set = dict(MINIMAX_DATA_DIR=str(saved), KUBECONFIG=str(kube), UNRELATED="never-render")
        with tempfile.TemporaryDirectory() as tmp:
            for container in (False, True):
                launch = config.effective_config(base)
                launch.box.env.set = dict(MINIMAX_DATA_DIR=str(active))
                for depth in (1, 2):
                    directory = Path(tmp) / str(container) / str(depth)
                    runtime.sync_tracker_runtime(launch, directory, policy=True, container=container)
                    snapshot = directory / "config.json"
                    self.assertNotIn("never-render", snapshot.read_text())
                    self.assertNotIn("env", json.loads(snapshot.read_bytes())["box"])
                    with patch.dict(os.environ, AGENT_BOX_RUNTIME_CONFIG=str(snapshot)):
                        launch = config.effective_config()
                        private = workflow.private_inputs(self.root, launch)
                        role_tools.server({}, "reviewer", directory, self.root, [], config=launch)
                    hidden = json.loads((directory / "scope.json").read_bytes())["protected"]
                    for file in (saved / "config.yaml", active / "config.yaml", kube):
                        with self.subTest(mode=container, depth=depth, file=file):
                            self.assertTrue(workflow.private_input(file, private))
                            with self.assertRaises(ValueError):
                                role_tools.file_tool(self.root, [], "inspect_path",
                                                     {"path": str(file.relative_to(self.root))}, protected=hidden)

    def test_history_keeps_private_content_hidden_across_renames_copies_and_later_removal(self):
        """A destination outside a private directory must not turn a login into a public patch."""
        home = self.root
        login = home / "login[1]"
        alias = home / "public\nname"
        login.write_text("synthetic-only\n" * 10)
        def commit(message):
            workflow.gw.git(home, "add", "-A")
            workflow.gw.git(home, "commit", "-m", message)
            return workflow.gw.head_sha(home)
        commit("Initial")
        (home / "temporary").write_bytes(login.read_bytes())
        duplicate = commit("Duplicate")
        (home / "temporary").unlink()
        commit("Drop duplicate")
        login.rename(alias)
        (home / "ordinary").write_text("unrelated\n")
        moved = commit("Move")
        login.write_bytes(alias.read_bytes())
        copied = commit("Copy")
        login.unlink()
        alias.unlink()
        removed = commit("Remove")
        alias.write_text("synthetic-only\n" * 10 + "edit\n")
        commit("Prior")
        alias.rename(login)
        login.write_text("synthetic-only\n" * 10)
        reverse = commit("Reverse with edit")
        for head in (duplicate, moved, copied, removed, reverse):
            with self.subTest(head=head):
                patch_text = role_tools.history(home, {"commit": head}, protected=[login])
                self.assertNotIn("synthetic-only", patch_text)
                if head == moved:
                    self.assertIn("+unrelated", patch_text)
        with self.assertRaises(ValueError):
            role_tools.history(home, dict(entry=alias.name), review_head=moved, protected=[login])

    def test_checkout_as_profile_keeps_state_private_and_project_settings_editable(self):
        """A grant to the whole checkout cannot authorize edits to live session policy or its locks."""
        with tempfile.TemporaryDirectory() as tmp:
            private = Path(tmp)
            root = private / "checkout"
            entries = ("hooks.json", "permission.json", "sessions/id/permission.json", "v2/sqlite/runtime-state.sqlite",
                       "preferences/mcode-region.json", "codex-auth.json", "telegram-channel.yaml", mcode_bridge.LOCK)
            for entry in entries:
                path = root / entry
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text("keep")
            with patch.dict(os.environ, MINIMAX_DATA_DIR=str(root)):
                role_tools.server({}, "worker", private, root, [])
            protected = json.loads((private / "scope.json").read_bytes())["protected"]
            for name in ("inspect_path", "save_file", "edit_file", "remove_file"):
                for entry in entries:
                    with self.subTest(action=name, entry=entry), self.assertRaises(ValueError):
                        args = dict(path=entry, text="change", old="keep", new="change")
                        role_tools.file_tool(root, [], name, args, ["."], protected)
            for entry in (".minimax/hooks.json", ".minimax/permission.json", "ordinary"):
                role_tools.file_tool(root, [], "save_file", dict(path=entry, text="ok"), ["."], protected)
                self.assertEqual((root / entry).read_text(), "ok")

    def test_scoped_roles_cannot_read_or_replace_checkout_local_launcher_credentials(self):
        """A delegated connection must never receive credentials from the coordinator's runtime."""
        with tempfile.TemporaryDirectory() as tmp:
            private = Path(tmp)
            root = private / "repo"
            root.mkdir()
            (root / "source").write_text("public")
            entries = ("state/runtime/tracker/sessions/id/config.json", "state/runtime/notify.json",
                       "state/runtime/policy/config.json", "settings/config.json", "active.json",
                       "codex/auth.json", "codex/config.toml", "claude/.credentials.json", "claude/settings.json",
                       "mini/config.yaml", "mini/mcp.json", "mini/auth/prod/en/mcode-public/auth.json")
            for entry in entries:
                path = root / entry
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text("fixture")
            (root / "alias").hardlink_to(root / "active.json")
            (root / "backup").hardlink_to(root / "mini/auth/prod/en/mcode-public/auth.json")
            (private / "state-link").symlink_to(root / "state")
            env = dict(AGENT_BOX_STATE_DIR=str(private / "state-link"), AGENT_BOX_CONFIG_DIR=str(root / "settings"),
                       AGENT_BOX_RUNTIME_CONFIG=str(root / "active.json"), CODEX_HOME=str(root / "codex"),
                       CLAUDE_CONFIG_DIR=str(root / "claude"), MINIMAX_DATA_DIR=str(root / "mini"))
            for role in ("scout", "reviewer", "worker", "sync"):
                with patch.dict(os.environ, env):
                    role_tools.server({}, role, private, root, [])
                protected = json.loads((private / "scope.json").read_bytes())["protected"]
                def invoke(tool, entry, **fields):
                    return role_tools.file_tool(root, [], tool, dict(path=entry, **fields), ["."], protected)
                for entry in (*entries, "alias"):
                    with self.subTest(role=role, entry=entry), self.assertRaises(ValueError):
                        invoke("inspect_path", entry)
                    if role == "worker":
                        with self.assertRaises(ValueError):
                            invoke("save_file", entry, text="changed")
                with self.assertRaises(ValueError):
                    invoke("inspect_path", "backup")
                self.assertNotIn("active.json", invoke("inspect_path", "."))
                self.assertIn("public", invoke("inspect_path", "source"))
            with patch.dict(os.environ, AGENT_BOX_CONFIG_DIR=str(root), AGENT_BOX_STATE_DIR=str(root)):
                role_tools.server({}, "worker", private, root, [])
            protected = json.loads((private / "scope.json").read_bytes())["protected"]
            for entry in ("config.json", "runtime/new"):
                with self.assertRaises(ValueError):
                    invoke("save_file", entry, text="changed")
            self.assertIn("public", invoke("inspect_path", "source"))

    def test_named_minimax_reviewer_cannot_read_the_builtin_key_from_the_selected_profile(self):
        """The native account selector honors saved overrides before inherited directory aliases."""
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            root = base / "repo"
            root.mkdir()
            (root / "source").write_text("ordinary")
            conf = config.Config()
            conf.agents.external_apis = connection()
            route = parse_spec("--reviewer", "mcode@fixture:org/model:high")[0]
            for index, home in enumerate((root / "profile", root)):
                home.mkdir(exist_ok=True)
                settings = home / "config.yaml"
                settings.write_text("minimaxModelSource: minimax_api_key\nminimax_api:\n  apiKey: fixture-only\n")
                alias = root / f"other-name-{index}"
                alias.hardlink_to(settings)
                private = base / f"private-{index}"
                private.mkdir()
                conf.box.env.set = {"MAVIS_DATA_DIR": str(home), "CODEX_HOME": str(home),
                                    "CLAUDE_CONFIG_DIR": str(home)}
                with patch.dict(os.environ, MINIMAX_DATA_DIR=str(base / "inherited")), \
                        patch.object(mcode_launch, "host_binary", return_value="/fixture/mcode"):
                    account = mcode_account.configured_environment(conf)
                    self.assertEqual(mcode_account.profile_directory(account), home)
                    self.assertEqual(mcode_account.billing_key(settings.read_bytes(), account), "fixture-only")
                    mcode_launch.managed(route, "reviewer", conf, private, os.environ, root, [])
                protected = json.loads((private / "scope.json").read_bytes())["protected"]
                for path in (settings, alias, home / "auth", home / "config.toml", home / "settings.json"):
                    with self.subTest(path=path), self.assertRaises(ValueError):
                        role_tools.file_tool(root, [], "inspect_path", dict(path=path), [], protected)
                self.assertIn("ordinary", role_tools.file_tool(root, [], "inspect_path", dict(path="source"), [], protected))

    def test_scoped_roles_exclude_inactive_native_and_workspace_profiles(self):
        """A home checkout can expose other accounts even when the reviewer uses a named connection."""
        from agent_box import paths
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            root = base / "home"
            private = root / "private"
            homes = [root / ".minimax", root / ".minimax-other", root / "linked",
                     private / "profile/mcode/workspace/secondary"]
            for home in homes:
                (home / "auth").mkdir(parents=True)
                (home / "auth/auth.json").write_text("fixture")
            (root / ".minimax-alias").symlink_to(root / "linked")
            ordinary = root / "project/.minimax/hooks.json"
            ordinary.parent.mkdir(parents=True)
            ordinary.write_text("project")
            with patch.object(paths, "MCODE_PROFILES_HOME", root), patch.object(paths, "HOST_PRIVATE_STATE_ROOT", private), \
                    patch.dict(os.environ, MINIMAX_DATA_DIR=str(homes[0])):
                for role in ("reviewer", "worker", "scout", "sync"):
                    role_tools.server({}, role, base, root, [])
                    protected = json.loads((base / "scope.json").read_text())["protected"]
                    for home in homes:
                        with self.subTest(role=role, home=home), self.assertRaises(ValueError):
                            role_tools.file_tool(root, [], "inspect_path", dict(path=home / "auth/auth.json"), [], protected)
                    self.assertIn("project", role_tools.file_tool(root, [], "inspect_path", dict(path=ordinary), [], protected))

    def test_unavailable_native_alias_stays_private_without_blocking_other_roles(self):
        """An inactive target can become reachable between scope creation and the first read."""
        from agent_box import paths
        (self.root / "AGENTS.md").write_text("Project instructions")
        target = self.root / "offline" / "account"
        target.mkdir(parents=True)
        settings = target / "config.yaml"
        settings.write_text("fixture")
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            alias = home / ".minimax-retired"
            alias.symlink_to(target)
            dangling = home / ".minimax-pending"
            dangling.symlink_to(self.root / "future")
            # A link to a regular file cannot be an account directory.
            (home / ".minimax-notes").symlink_to(self.root / "AGENTS.md")
            with patch.object(paths, "MCODE_PROFILES_HOME", home):
                target.parent.chmod(0)
                try:
                    self.assertIn(alias, workflow.private_inputs(self.root, None))
                    self.assertIn(("AGENTS.md", "Project instructions"),
                                  workflow.repository_instruction_evidence(self.root))
                    server, failed = role_tools.server({}, "reviewer", home, self.root, [])
                    protected = json.loads((home / "scope.json").read_bytes())["protected"]
                    self.assertIn("Project instructions", self.inspect_reply(server, "AGENTS.md")["content"][0]["text"])
                    self.assertFalse(failed.exists())
                finally:
                    target.parent.chmod(0o700)
                for path in (target, settings, self.root / "future"):
                    self.assertIn(str(path), protected)
                with self.assertRaises(ValueError):
                    role_tools.file_tool(self.root, [], "inspect_path", dict(path=settings), protected=protected)
                (self.root / "AGENTS.md").write_text("@offline/account/config.yaml")
                with self.assertRaisesRegex(AgentBoxError, "private integration path"):
                    workflow.repository_instruction_evidence(self.root)

    def test_inactive_profile_link_cycle_does_not_strand_an_unrelated_sync(self):
        """Non-strict path handling must also work on Python 3.11 where Path.resolve rejects loops."""
        from agent_box import paths
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            profile = home / ".minimax-inactive"
            profile.mkdir()
            (profile / "auth").symlink_to("auth")
            (profile / "config.yaml").write_text("fixture")
            with patch.object(paths, "MCODE_PROFILES_HOME", home):
                for root in (self.root, home):
                    role_tools.server({}, "sync", home, root, [])
                    protected = json.loads((home / "scope.json").read_text())["protected"]
                    with self.assertRaises(ValueError):
                        role_tools.file_tool(root, [], "inspect_path", dict(path=profile / "config.yaml"), [], protected)

    def test_nested_relocated_git_metadata_is_protected_even_after_role_launch(self):
        """A separate nested Git directory may sit anywhere beneath a worker's broad grant."""
        import subprocess
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            root = base / "repo"
            root.mkdir()
            role_tools.server({}, "worker", base, root, [])
            protected = json.loads((base / "scope.json").read_bytes())["protected"]
            metadata = root / "store"
            subprocess.run(["git", "init", "-q", "--separate-git-dir", metadata, root / "child"], check=True)
            head = (metadata / "HEAD").read_bytes()
            (root / "source").write_text("original")
            for action, fields in (("inspect_path", dict(path="store/config")),
                                   ("save_file", dict(path="store/refs/heads/new", text="changed")),
                                   ("edit_file", dict(path="store/HEAD", old="ref:", new="changed")),
                                   ("remove_file", dict(path="store/HEAD")),
                                   ("move_file", dict(path="source", destination="store/new/file"))):
                with self.subTest(action=action), self.assertRaises(ValueError):
                    role_tools.file_tool(root, [], action, fields, ["."], protected)
            self.assertFalse((metadata / "new").exists())
            self.assertEqual((metadata / "HEAD").read_bytes(), head)
            self.assertEqual((root / "source").read_text(), "original")
            role_tools.file_tool(root, [], "save_file", dict(path="child/readme", text="ok"), ["."], protected)

    def test_tracker_keeps_the_callers_profile_when_sync_changes_directory(self):
        """A different config at the worktree root must never select another tracker account."""
        import sys
        from contextlib import chdir
        from agent_box import paths
        probe = """
import json, sys
sys.path.insert(0, sys.argv[1])
from agent_box import config, launch_options, paths
print(json.dumps([config.load_config().tracker.enabled, launch_options.session_overrides(),
                  str(paths.WORKFLOW_STATE), str(paths.AGENTS_DIR)]))
"""
        with tempfile.TemporaryDirectory() as tmp:
            private = Path(tmp)
            root = private / "repo"
            caller = root / "working dir"
            for base in (root, caller):
                profile = base / "profile"
                profile.mkdir(parents=True)
                settings = config.Config()
                settings.tracker.enabled = base == caller
                (profile / "config.json").write_text(json.dumps(settings.to_dict()))
                (base / "snapshot").write_text(json.dumps({"launch": {"source": base.name}}))
            overrides = dict(AGENT_BOX_CONFIG_DIR="./profile", AGENT_BOX_RUNTIME_CONFIG="snapshot",
                             AGENT_BOX_STATE_DIR="data", AGENT_BOX_AGENTS_DIR="agents",
                             AGENT_BOX_WORKFLOW_STATE="workflow", XDG_CONFIG_HOME="etc", XDG_DATA_HOME="share",
                             XDG_CACHE_HOME="cache", XDG_STATE_HOME="state")
            with chdir(caller), patch.dict(os.environ, overrides):
                role_tools.server({"assignment": {"parent": "1"}}, "sync", private, root, [])
            scope = json.loads((private / "scope.json").read_bytes())
            for name, relative in overrides.items():
                self.assertEqual(Path(scope["environment"][name]), caller / relative)
            scope["launcher"] = [sys.executable, "-I", "-S", "-c", probe, str(Path(paths.__file__).resolve().parents[1])]
            read = role_tools.tracker(root, scope, dict(action="get", task="1"))
            self.assertEqual(json.loads(read), [True, {"source": caller.name}, str(caller / "workflow"),
                                                str(caller / "agents")])
            for entry in ("profile/config.json", "snapshot"):
                with self.assertRaises(ValueError):
                    role_tools.file_tool(root, [], "inspect_path", dict(path=caller / entry),
                                         protected=scope["protected"])

    def test_sync_path_anchoring_matches_the_launcher_tilde_and_blank_rules(self):
        """Only launcher directory settings expand tilde, and blank directories use their defaults."""
        from agent_box import paths
        result = paths.anchored_launch_paths(dict(AGENT_BOX_CONFIG_DIR="~/config", AGENT_BOX_STATE_DIR="  ",
                                                  HOME="/wrong", AGENT_BOX_RUNTIME_CONFIG="~/snapshot",
                                                  XDG_DATA_HOME="/data", AGENT_BOX_WORKFLOW_STATE=""))
        self.assertEqual(result, dict(AGENT_BOX_CONFIG_DIR=str(paths.HOST_HOME / "config"), XDG_DATA_HOME="/data",
                                      AGENT_BOX_RUNTIME_CONFIG=str(Path.cwd() / "~/snapshot")))

    def test_relative_cli_homes_follow_managed_roles_but_stay_out_of_the_tracker(self):
        """Switching to a private cwd must not lose the selected login or forward other profiles to sync."""
        from contextlib import chdir
        from agent_box import paths
        with tempfile.TemporaryDirectory() as tmp, chdir(tmp):
            original = dict(CODEX_HOME="codex", CLAUDE_CONFIG_DIR="./claude", MISE_DATA_DIR="installer",
                            XDG_DATA_HOME="share", XDG_CONFIG_HOME="etc")
            env = provider_runner.managed_environment(original)
            for key, value in original.items():
                self.assertEqual(env[key], str(Path.cwd() / value))
            self.assertEqual(provider_runner.managed_environment(env), env)
            self.assertEqual(set(paths.anchored_launch_paths(original)), {"XDG_DATA_HOME", "XDG_CONFIG_HOME"})

    def test_relative_ca_locations_survive_the_private_role_working_directory(self):
        """The CLI and tracker use coordinator-relative trust roots even when they run in different directories."""
        with tempfile.TemporaryDirectory() as tmp:
            private = Path(tmp)
            root = private / "project"
            root.mkdir()
            with patch.dict(os.environ, NODE_EXTRA_CA_CERTS="./ca.pem", SSL_CERT_FILE="trust/provider.pem",
                            SSL_CERT_DIR="certs:/etc/ssl"), patch.object(mcode_launch, "host_binary", return_value="fixture"):
                _, _, env = mcode_launch.role_environment(private, os.environ)
                role_tools.server({}, "sync", private, root, [])
            tracker = json.loads((private / "scope.json").read_bytes())["environment"]
            self.assertEqual(env["NODE_EXTRA_CA_CERTS"], str(Path.cwd() / "ca.pem"))
            for transport in (env, tracker):
                self.assertEqual(transport["SSL_CERT_FILE"], str(Path.cwd() / "trust/provider.pem"))
                self.assertEqual(transport["SSL_CERT_DIR"], str(Path.cwd() / "certs") + ":/etc/ssl")

    def test_scoped_roles_exclude_relocated_worktree_and_common_metadata(self):
        """Git settings must stay outside file tools even without a .git component."""
        import subprocess
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            root = base / "repo"
            root.mkdir()
            common = root / "metadata"
            subprocess.run(["git", "init", "-q", "--separate-git-dir", common, root], check=True)
            local = root / "local"
            local.mkdir()
            (local / "commondir").write_text("../metadata\n")
            (local / "HEAD").write_text("ref: refs/heads/main\n")
            (root / ".git").write_text("gitdir: local\n")
            (root / "source").write_text("public")
            for role in ("reviewer", "scout", "sync", "worker"):
                with patch.dict(os.environ, PATH="/missing", GIT_CONFIG_COUNT="invalid"):
                    role_tools.server({}, role, base, root, [])
                protected = json.loads((base / "scope.json").read_bytes())["protected"]
                for entry in ("local/HEAD", "metadata/config"):
                    with self.subTest(role=role, entry=entry), self.assertRaises(ValueError):
                        role_tools.file_tool(root, [], "inspect_path", dict(path=entry), [], protected)
                listing = role_tools.file_tool(root, [], "inspect_path", dict(path="."), [], protected)
                self.assertEqual(listing.splitlines(), ["1\tsource"])
                self.assertIn("public", role_tools.file_tool(root, [], "inspect_path", dict(path="source"), [], protected))
            def apply(tool, path, **extra):
                role_tools.file_tool(root, [], tool, dict(path=path, **extra), ["."], protected)
            apply("save_file", "ordinary", text="safe")
            for path in ("local/HEAD", "metadata/config"):
                with self.assertRaises(ValueError):
                    apply("save_file", path, text="overwrite")
                with self.assertRaises(ValueError):
                    apply("edit_file", path, old="ref:", new="changed")
                with self.assertRaises(ValueError):
                    apply("remove_file", path)
                with self.assertRaises(ValueError):
                    apply("move_file", "ordinary", destination=path + ".new")
            self.assertEqual((root / "ordinary").read_text(), "safe")

    def test_scoped_roles_use_coordinator_git_without_inheriting_other_binaries(self):
        """A custom Git installation must work before and after the provider changes PATH."""
        import subprocess
        head = workflow.gw.head_sha(self.root)
        with tempfile.TemporaryDirectory() as tmp:
            private = Path(tmp)
            tools = private / "custom"
            tools.mkdir()
            (tools / "git").symlink_to(which("git"))
            (tools / "unrelated").symlink_to(which("git"))
            with patch.object(role_tools.shutil, "which", which), patch.dict(os.environ, PATH=str(tools)), \
                    patch.object(os, "defpath", str(private / "absent")):
                role_tools.server({}, "worker", private, self.root, [])
                role_tools.server({"assignment": {"parent": ""}}, "sync", private, self.root, [])
                scope = json.loads((private / "scope.json").read_bytes())
                with patch.dict(os.environ, PATH="/wrong"):
                    self.assertIn(head, role_tools.history(self.root, {}, scope["git"]))
                    with patch.object(role_tools.subprocess, "run", return_value=Mock(returncode=0, stdout="{}")) as run:
                        role_tools.tracker(self.root, scope, dict(action="get", task="1"))
                    env = run.call_args.kwargs["env"]
                    self.assertIsNone(which("unrelated", path=env["PATH"]))
                    self.assertEqual(subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=self.root,
                                                             text=True, env=env).strip(), head)

    def test_scoped_git_uses_explicit_common_objects_without_inheriting_caller_overrides(self):
        """A worktree HEAD alone cannot resolve the assignment's history."""
        common = self.root / ".git"
        head = workflow.gw.head_sha(self.root)
        with tempfile.TemporaryDirectory() as tmp:
            local = Path(tmp)
            (local / "HEAD").write_text(head + "\n")
            with patch.dict(os.environ, GIT_DIR=str(local), GIT_WORK_TREE=str(self.root),
                            GIT_COMMON_DIR=str(common)):
                self.assertEqual(workflow.gw.head_sha(self.root), head)
                role_tools.server({"assignment": {"parent": ""}}, "sync", local, self.root, [])
            scope = json.loads((local / "scope.json").read_bytes())
            self.assertIn(head, role_tools.history(self.root, {}, scope["git"]))
            with patch.object(role_tools.subprocess, "run", return_value=Mock(returncode=0, stdout="{}")) as run:
                role_tools.tracker(self.root, scope, dict(action="get", task="1"))
                self.assertEqual(run.call_args.kwargs["env"]["GIT_COMMON_DIR"], str(common))

    def test_scoped_history_and_tracker_share_the_selected_external_git_directory(self):
        """A worktree need not contain .git when the coordinator has selected it explicitly."""
        git = self.root.parent / "metadata"
        (self.root / ".git").rename(git)
        self.addCleanup(git.rename, self.root / ".git")
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, GIT_DIR=str(git), GIT_WORK_TREE=str(self.root)):
            private = Path(tmp)
            head = workflow.gw.head_sha(self.root)
            role_tools.server({"assignment": {"parent": ""}}, "sync", private, self.root, [])
            scope = json.loads((private / "scope.json").read_bytes())
            with patch.dict(os.environ, GIT_DIR="/wrong", GIT_WORK_TREE="/wrong"):
                self.assertIn(head, role_tools.history(self.root, {}, scope["git"]))
                with patch.object(role_tools.subprocess, "run", return_value=Mock(returncode=0, stdout="{}")) as run:
                    role_tools.tracker(self.root, scope, dict(action="get", task="1"))
                    env = run.call_args.kwargs["env"]
                    self.assertEqual((env["GIT_DIR"], env["GIT_WORK_TREE"]), (str(git), str(self.root)))

    def test_delegate_requires_worker_grants_and_history_survives_integration(self):
        """Invalid grants stop before summary; ordinary and granted modes both work and history survives."""
        self.config.agents.external_apis = connection()
        args = ["delegate", "1", "--role", "worker", "--brief", str(self.review_brief), "--managed",
                "--model", "mcode@fixture:org/model:high"]
        with routing_session("codex"), patch.object(workflow, "run", return_value="done") as run:
            with patch("agent_box.text_summary.compact", side_effect=AssertionError("summary reached")):
                for suffix in (["--write-path", "../other"], ["--write-path", ".agent-box.json"]):
                    with self.assertRaisesRegex(AgentBoxError, "write-path"):
                        self.run_workflow(*args, *suffix)
            run.assert_not_called()
            self.run_workflow(*args)
            self.assertNotIn("scope_required", run.call_args.args[0])
            self.assertNotIn("mcp__scope__save_file", run.call_args.args[3])
            (self.root / "docs").mkdir(exist_ok=True)
            self.run_workflow(*args, "--write-path", "docs", "--write-path", "README.md")
            self.assertTrue(run.call_args.args[0]["scope_required"])
            self.assertEqual(run.call_args.args[0]["assignment"]["writes"], ["docs/", "README.md"])
        (self.root / "old").write_text("original patch\n")
        workflow.gw.git(self.root, "add", "old")
        workflow.gw.git(self.root, "commit", "-m", "Earlier change")
        head = workflow.gw.head_sha(self.root)
        workflow.gw.git(self.root, "commit", "--allow-empty", "-m", "Later change")
        self.assertIn(head, role_tools.history(self.root, {}))
        shadow = self.root / "git"
        shadow.write_text("#!/bin/sh\nexit 99\n")
        shadow.chmod(0o700)
        with patch.dict(os.environ, PATH=str(self.root), GIT_DIR="/missing", GIT_WORK_TREE="/missing"):
            self.assertIn("+original patch", role_tools.history(self.root, dict(commit=head)))
        with self.assertRaisesRegex(role_tools.RequestHint, "unique prefix"):
            role_tools.history(self.root, dict(commit="--output=bad"))

    def test_managed_summary_budget_fits_the_actual_scoped_delivery(self):
        """A maximal summary must fit even when only the fallback uses scoped tools."""
        self.config.agents.external_apis = connection()
        self.config.workflow.text_max_bytes = 65536
        self.review_brief.write_text("é" * 40000)
        mini = parse_spec("--model", "mcode@fixture:org/model:high")[0]
        self.config.workflow.scout.models = [candidate("codex", "first", "high")]
        def compact(text, *args, label, budget=None, **kwargs):
            return ("x" * budget, {}) if budget is not None else (text, None)
        with patch("agent_box.text_summary.compact", side_effect=compact), routing_session("codex"), \
                patch.object(mcode_launch, "host_binary", return_value="/fixture/mcode"), \
                patch.object(config, "effective_config", return_value=self.config):
            for role in ("worker", "scout"):
                settings = getattr(self.config.workflow, role)
                settings.models = [candidate("codex", "first", "high"), mini]
                args = ["delegate", "1", "--role", role, "--brief", str(self.review_brief), "--managed"]
                if role == "worker":
                    args.extend(["--write-path", "docs"])
                with patch.object(workflow, "run", return_value="done") as run:
                    self.run_workflow(*args)
                    scoped = run.call_args.args[3]
                    self.assertIn("mcp__scope__inspect_path", scoped)
                    self.assertEqual(len(scoped.encode()), 65536)
            self.config.workflow.review.models = [mini]
            self.config.workflow.review.policy = "always"
            with patch.object(workflow, "run", return_value={"text": "Verdict: PASS", "verdict": "PASS",
                                                           "findings": []}) as run:
                self.run_workflow("review", "1", "--managed", "--brief", str(self.review_brief))
                self.assertEqual(len(run.call_args.args[3].encode()), 65536)

    def test_mixed_readers_keep_the_same_tools_and_grants_in_both_orders(self):
        """Falling back cannot grant a shell, reveal a login or drop the recorded review head."""
        import tomllib
        from workflow_fixtures import codex_reply
        login = self.root / "private-login"
        login.write_text("synthetic-only")
        self.config.box.env.set["KUBECONFIG"] = str(login)
        head = workflow.gw.head_sha(self.root)
        package = self.review_brief.parent.resolve() / "evidence"
        package.mkdir()
        mini = candidate("mcode", "minimax/MiniMax-M3", "default")

        def launch(command, **kwargs):
            self.assertFalse(Path(kwargs["cwd"]).is_relative_to(self.root))
            self.assertNotIn("--add-dir", command)
            report = "Verdict: PASS" if role == "reviewer" else "Checked."
            if provider == "codex":
                self.assertIn("shell_tool", command)
                self.assertIn("memories", command)
                setting = next(item for item in command if item.startswith("mcp_servers.scope.args="))
                args = tomllib.loads(setting)["mcp_servers"]["scope"]["args"]
                if "-o" in command:
                    Path(command[command.index("-o") + 1]).write_text(report)
                codex_reply(kwargs["stdout"], report)
            else:
                self.assertEqual(command[command.index("--tools") + 1], "")
                self.assertEqual(set(command[command.index("--allowedTools") + 1].split(",")), role_tools.names(role))
                args = json.loads(command[command.index("--mcp-config") + 1])["mcpServers"]["scope"]["args"]
                kwargs["stdout"].write(json.dumps({"result": report}))
            scope = json.loads(Path(args[-1]).read_bytes())
            self.assertEqual(scope["assignment"], grant)
            self.assertEqual(scope["paths"], list(map(str, evidence)))
            self.assertIn(str(login), scope["protected"])
            return Mock(returncode=0)

        def attempt(route, *args, **kwargs):
            if route["provider"] == "mcode":
                raise provider_runner.ProviderFailure("missing", "unavailable", stage="preflight")
            return provider_runner.run(route, *args, **kwargs)

        with (patch.object(config, "effective_config", return_value=self.config),
              patch.object(workflow, "run", side_effect=attempt),
              patch.object(provider_runner.subprocess, "Popen", side_effect=launch)):
            for provider in ("codex", "claude"):
                other = candidate(provider, "fixture", "high")
                for role in ("reviewer", "scout"):
                    grant = {"review_head": head} if role == "reviewer" else {}
                    evidence = [package] if role == "reviewer" else []
                    for first, second in ((mini, other), (other, mini)):
                        with self.subTest(provider=provider, role=role, first=first["provider"]):
                            selected = dict(first, fallbacks=[second])
                            result = workflow.execute(self.config.workflow, selected, role, self.root,
                                                      "check", evidence, assignment=grant)
                            self.assertEqual(result["route"]["provider"], provider)
                # Removing MiniMax from the configuration must not remove
                # the required reading from a managed review.
                role = "reviewer"
                evidence = [package]
                grant = {"review_head": head, "required_reads": {"pages": ["0" * 64], "changes": False}}
                with self.assertRaisesRegex(workflow.ProviderFailures, "required pages"):
                    workflow.execute(self.config.workflow, dict(other, fallbacks=[]), role, self.root,
                                     "check", evidence, assignment=grant)

    def test_wrong_minimax_version_cannot_reserve_a_managed_review(self):
        """A deterministic installation mismatch must not consume either failed-launch allowance."""
        self.config.workflow.review.models = [candidate("mcode", "minimax/MiniMax-M3", "default")]
        self.config.workflow.review.policy = "always"
        binary = Path(self.directory.name) / "mcode"
        binary.write_text("#!/bin/sh\necho 0.0.1\n")
        binary.chmod(0o700)
        with routing_session("codex"), patch.object(provider_runner.shutil, "which", which), \
                patch.dict(os.environ, PATH=str(binary.parent) + ":" + os.environ["PATH"]), \
                patch.object(workflow, "start_review") as start:
            for _ in range(2):
                with self.assertRaisesRegex(AgentBoxError, "MiniMax Code"):
                    self.run_workflow("review", "1", "--managed")
            start.assert_not_called()

    def test_mixed_worker_and_independent_review_reconcile_the_selected_model(self):
        """A refused outside read must preserve the selected reviewer's verdict once it reads all evidence."""
        self.config.agents.external_apis = connection()
        mini = parse_spec("--reviewer", "mcode@fixture:org/model:high")[0]
        self.config.workflow.worker.models = [candidate("claude", "worker", "high")]
        self.config.workflow.review.models = [*self.config.workflow.worker.models, mini]
        self.config.workflow.review.other_vendor_first = True
        self.config.workflow.review.policy = "always"
        bin_dir = Path(self.directory.name) / "bin"
        bin_dir.mkdir()
        model = dict(providerId="custom_provider:agentbox", providerKind="custom", modelId="org/model",
                     protocol="openai-completions", providerSource="custom_provider", variant="thinking")
        version = "import sys\nif sys.argv[1:] == ['--version']: print('0.8.10'); sys.exit()\n"
        answer = "sys.stdout.buffer.write(" + repr(stream(events(model, "Verdict: PASS"))) + ")"
        for name, script in (("claude", "open('change', 'w').write('done')\nprint('{\"type\":\"result\",\"result\":\"Edited\"}')"),
                             ("mcode", version + answer)):
            exe = bin_dir / name
            exe.write_text("#!/usr/bin/env python3\n" + script)
            exe.chmod(0o700)
        with routing_session("codex"), patch.object(config, "effective_config", return_value=self.config), \
                patch.object(provider_runner.shutil, "which", which), \
                patch.dict(os.environ, {"PATH": str(bin_dir) + ":" + os.environ["PATH"]}):
            worker = self.run_workflow("delegate", "1", "--role", "worker", "--brief", str(self.review_brief), "--managed")
            self.assertEqual(worker["route"]["provider"], "claude")
            self.assertEqual((self.root / "change").read_text(), "done")
            (self.root / "binary").write_bytes(b"\xff")
            workflow.gw.git(self.root, "add", "change", "binary")
            workflow.gw.git(self.root, "commit", "-m", "Fixture change")
            with self.assertRaisesRegex(workflow.ProviderFailures, "invalid-report"):
                self.run_workflow("review", "1", "--managed", "--author", "claude")
            self.assertNotIn("review", workflow.read_evidence(self.root, self.task))
            self.assertEqual(self.run_workflow("inspect", "1")["review"]["budget"]["failures"], 1)
            reader = r"""
import json, os, subprocess
from pathlib import Path
server = json.loads((Path(os.environ["MINIMAX_DATA_DIR"]) / "mcp.json").read_bytes())["mcpServers"]["scope"]
prompt = sys.stdin.read()
handoff = json.JSONDecoder().raw_decode(prompt.split("Delegation handoff:\n", 1)[1])[0]
pages = handoff["required_reading"]
root = Path(pages["path"]).parent
command = [server["command"], *server["args"]]

def inspect(entry):
    call = dict(id=1, method="tools/call", params=dict(name="inspect_path", arguments=dict(entry=str(entry))))
    reply = json.loads(subprocess.check_output(command, input=json.dumps(call) + "\n", text=True))["result"]
    assert not reply.get("isError"), reply
    return reply["content"][0]["text"]

for i in range(1, pages["pages"] + 1):
    inspect(root / f"page-{i:06d}.txt")
entry = Path(handoff["navigation"]["entry"])
assert entry.relative_to(root).as_posix() == "nav/index-000001.txt"
index_rows = [row.split("\t", 1)[1] for row in inspect(entry).splitlines()]
patch = next(row.split()[1] for row in index_rows if row.startswith("patch: "))
assert patch in ("f0001-p000001.txt", "patch-000001.txt")
patch_rows = [row.split("\t", 1)[1] for row in inspect(entry.with_name(patch)).splitlines()]
assert f"--- END PAGE (lines 1..{len(patch_rows)}) ---" in patch_rows
for entry in extra:
    inspect(entry)
"""
            incomplete = f"extra = {[str(self.root / 'binary')]!r}\n" + reader
            reason = "Verdict: INCONCLUSIVE\n\nCannot decode binary as UTF-8."
            (bin_dir / "mcode").write_text("#!/usr/bin/env python3\n" + version + incomplete
                                          + "sys.stdout.buffer.write(" + repr(stream(events(model, reason))) + ")")
            refused = self.run_workflow("review", "1", "--managed", "--author", "claude")
            self.assertEqual(refused["verdict"], "INCONCLUSIVE")
            self.assertEqual(refused["reconciliation"]["status"], "applied")
            self.assertEqual(workflow.read_evidence(self.root, self.task)["review"]["verdict"], "INCONCLUSIVE")
            damaged = "extra = []\n" + reader + r"""
page = root / "nav" / patch
page.parent.chmod(0o700)
page.unlink()
inspect(page)
"""
            (bin_dir / "mcode").write_text("#!/usr/bin/env python3\n" + version + damaged + answer)
            with self.assertRaisesRegex(workflow.ProviderFailures, "navigation evidence was damaged"):
                self.run_workflow("review", "1", "--managed", "--author", "claude")
            outside = str(self.root.parent / "unassigned-source")
            # An image or other binary file in the change must not cost the reviewer its verdict.
            complete = f"extra = {[outside, '.git/config', str(self.root / 'binary')]!r}\n" + reader
            (bin_dir / "mcode").write_text("#!/usr/bin/env python3\n" + version + complete + answer)
            with patch.object(role_tools, "server", wraps=role_tools.server) as server:
                result = self.run_workflow("review", "1", "--managed", "--author", "claude")
                self.assertEqual(server.call_args.args[0]["assignment"]["review_head"], workflow.gw.head_sha(self.root))
            self.assertEqual(result["reconciliation"]["status"], "applied")
            self.assertEqual(result["usage"]["total_tokens"], 16)
            receipt = json.loads(Path(result["result_path"]).read_text())
            self.assertEqual(result["tool_diagnostics"], [
                {"tool": "inspect_path", "code": "path_outside_scope", "path": "outside the checkout"},
                {"tool": "inspect_path", "code": "path_outside_scope", "path": "protected path"}])
            self.assertEqual(receipt["output"]["diagnostics"]["tool_diagnostics"], result["tool_diagnostics"])
            saved = workflow.read_evidence(self.root, self.task)["review"]
            self.assertEqual(saved["verdict"], "PASS")
            self.assertEqual(saved["route"]["provider"], "mcode")
            self.assertEqual(saved["route"]["api_provider"], "fixture")
