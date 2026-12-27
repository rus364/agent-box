"""CLI results must distinguish provider failures from actual review findings."""
import fcntl
import importlib
import io
import json
import os
import errno
import signal
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

from workflow_fixtures import codex_reply


class ProviderRunnerTests(unittest.TestCase):
    def test_scoped_codex_worker_completes_after_large_read_stream_and_keeps_denials(self):
        """Real scope responses can dwarf the report without outweighing a late refusal."""
        import tomllib
        from agent_box import config, external_launch, provider_runner as runner

        script = r"""
import json
import subprocess
import sys

server, target, mode = json.loads(sys.argv[1]), int(sys.argv[2]), sys.argv[3]
sys.stdin.read()

def request(entry, index):
    return dict(id=index, method="tools/call", params=dict(name="inspect_path", arguments=dict(entry=entry)))

requests = [request("source.txt", 1)]
if mode == "denied":
    requests.append(request("../.git/private-path", 2))
reply = subprocess.run([server["command"], *server["args"]], check=True, capture_output=True,
                       input="".join(json.dumps(row) + "\n" for row in requests), text=True)
results = [json.loads(row)["result"] for row in reply.stdout.splitlines()]

def emit(event):
    row = json.dumps(event) + "\n"
    sys.stdout.write(row)
    return len(row)

def tool(index, result, entry):
    item = dict(id=f"item_{index}", type="mcp_tool_call", server="scope", tool="inspect_path",
                status="in_progress", arguments=dict(entry=entry))
    size = emit(dict(type="item.started", item=item))
    return size + emit(dict(type="item.completed", item=dict(item, status="completed", result=result)))

emit(dict(type="thread.started", thread_id="local-fixture"))
emit(dict(type="turn.started"))
assert len(results[0]["content"][0]["text"]) >= 65536
size, index = 0, 0
while size <= target:
    size += tool(index, results[0], "source.txt")
    index += 1
if mode == "denied":
    assert not results[1].get("isError")
    assert results[1]["content"][0]["text"] == "File operation is outside the assigned scope"
    tool(index, results[1], "../.git/private-path")
if mode == "rejection":
    emit(dict(type="turn.failed", error=dict(message="unexpected status 429")))
    sys.exit(1)
if mode != "no-final":
    emit(dict(type="item.completed", item=dict(type="agent_message", text="# Worker report\n\nDone.")))
emit(dict(type="turn.completed", usage=dict(input_tokens=123, output_tokens=45)))
"""
        popen = runner.subprocess.Popen

        def launch(command, **kwargs):
            self.assertNotIn("-o", command)
            server = next(value for value in command if value.startswith("mcp_servers.scope.command="))
            args = next(value for value in command if value.startswith("mcp_servers.scope.args="))
            scope = tomllib.loads(server + "\n" + args)["mcp_servers"]["scope"]
            return popen([sys.executable, "-c", script, json.dumps(scope), str(runner.CAPTURE_LIMIT), mode], **kwargs)

        with (tempfile.TemporaryDirectory() as tmp,
              patch.object(config, "effective_config", return_value=config.Config()),
              patch.object(external_launch, "builtin_environment",
                           return_value={"PATH": os.defpath, "CODEX_API_KEY": "fixture"}),
              patch.object(runner, "WORKFLOW_STATE", Path(tmp) / "state"),
              patch.object(runner.subprocess, "Popen", side_effect=launch)):
            root = Path(tmp) / "repo"
            root.mkdir()
            (root / "source.txt").write_text("x" * 65536)
            route = dict(provider="codex", model="fixture", effort="high", assignment={"writes": ["change.txt"]})
            mode = "success"
            diagnostics = {}
            self.assertEqual(runner.run(route, "worker", root, "brief", diagnostics=diagnostics, timeout=20),
                             "# Worker report\n\nDone.")
            self.assertEqual(diagnostics["usage"]["input_tokens"], 123)
            mode = "denied"
            with patch.object(runner, "CAPTURE_LIMIT", 8192):
                diagnostics = {}
                self.assertEqual(runner.run(route, "worker", root, "brief", diagnostics=diagnostics, timeout=5),
                                 "# Worker report\n\nDone.")
            self.assertEqual(diagnostics["tool_diagnostics"],
                             [{"tool": "inspect_path", "code": "path_outside_scope", "path": "protected path"}])
            self.assertNotIn("private-path", json.dumps(diagnostics))
            with patch.object(runner, "CAPTURE_LIMIT", 8192):
                mode = "rejection"
                with self.assertRaises(runner.ProviderFailure) as rejected:
                    runner.run(route, "worker", root, "brief", timeout=5)
                self.assertFalse(rejected.exception.before_work)
                mode = "no-final"
                with self.assertRaisesRegex(runner.ProviderFailure, "Codex wrote no final message"):
                    runner.run(route, "worker", root, "brief", timeout=5)

    def test_scoped_codex_capture_stops_a_malformed_flood_or_unterminated_event(self):
        """Bound invalid stdout even when the provider stalls before a newline or final message."""
        from agent_box import config, provider_runner as runner

        popen = runner.subprocess.Popen

        def launch(command, **kwargs):
            script = f"import os, time; os.write(1, {payload}); time.sleep(60)"
            return popen([sys.executable, "-c", script], **kwargs)

        with (tempfile.TemporaryDirectory() as tmp,
              patch.object(config, "effective_config", return_value=config.Config()),
              patch.object(runner, "WORKFLOW_STATE", Path(tmp) / "state"),
              patch.object(runner, "CAPTURE_LIMIT", 4096),
              patch.object(runner, "RESPONSE_LIMIT", 256),
              patch.object(runner.subprocess, "Popen", side_effect=launch)):
            root = Path(tmp) / "repo"
            root.mkdir()
            route = dict(provider="codex", model="fixture", effort="high", assignment={"writes": ["change.txt"]})
            for payload, reason in ((r"b'bad event\n' * 512", "per-file capture limit"),
                                    ("b'x' * 8192", "Codex event exceeded the capture limit")):
                with self.subTest(reason=reason), self.assertRaisesRegex(runner.ProviderFailure, reason) as caught:
                    runner.run(route, "worker", root, "brief", timeout=5)
                self.assertEqual(caught.exception.category, "invalid-report")
                self.assertFalse(caught.exception.before_work)
                self.assertLessEqual(caught.exception.diagnostic["stdout_bytes"], 4096)

    def test_scoped_codex_capture_write_failure_stops_the_cli_and_records_diagnostics(self):
        """A full stdout capture can prevent acceptance even after the CLI emits a valid report."""
        from agent_box import config, external_launch, provider_runner as runner

        events = io.StringIO()
        codex_reply(events, "private-answer")
        script = (
            f"import os, sys, time; sys.stdin.read(); os.write(1, {events.getvalue().encode()!r}); time.sleep(60)"
        )
        popen = runner.subprocess.Popen

        def launch(command, **kwargs):
            return popen([sys.executable, "-c", script], **kwargs)

        with (tempfile.TemporaryDirectory() as tmp,
              Path("/dev/full").open("w+", encoding="utf-8") as stdout,
              tempfile.TemporaryFile(mode="w+", encoding="utf-8") as stderr,
              patch.object(config, "effective_config", return_value=config.Config()),
              patch.object(external_launch, "builtin_environment",
                           return_value={"PATH": os.defpath, "CODEX_API_KEY": "fixture"}),
              patch.object(runner, "WORKFLOW_STATE", Path(tmp) / "state"),
              patch.object(runner.tempfile, "TemporaryFile", side_effect=[stdout, stderr]),
              patch.object(runner.subprocess, "Popen", side_effect=launch)):
            root = Path(tmp) / "repo"
            root.mkdir()
            route = dict(provider="codex", model="fixture", effort="high", assignment={"writes": ["change.txt"]})
            completed = unittest.mock.Mock()
            with self.assertRaisesRegex(runner.ProviderFailure, "Cannot capture managed Codex stdout") as caught:
                runner.run(route, "worker", root, "brief", timeout=5, on_completed=completed)
            failure = caught.exception
            self.assertEqual(failure.category, "provider-error")
            self.assertEqual(failure.stage, "execution")
            self.assertEqual(failure.diagnostic["reason"], "managed Codex stdout capture failed")
            self.assertEqual(failure.diagnostic["exit_code"], -signal.SIGKILL)
            self.assertEqual(failure.diagnostic["stdout_bytes"], 0)
            self.assertTrue((runner.WORKFLOW_STATE / failure.diagnostic["artifact"]).is_file())
            self.assertNotIn("private-answer", json.dumps(failure.diagnostic))
            completed.assert_not_called()

    def test_complete_worker_report_survives_refused_reads_and_cli_permission_checks(self):
        """A refused operation remains diagnosable without dropping a finished worker report."""
        from agent_box import config, provider_runner as runner

        def launch(command, **kwargs):
            if provider == "codex":
                item = dict(type="mcp_tool_call", server="scope", tool="inspect_path", status="failed")
                kwargs["stdout"].write(json.dumps(dict(type="item.completed", item=item)) + "\n")
                if "-o" in command:
                    Path(command[command.index("-o") + 1]).write_text("Report")
                codex_reply(kwargs["stdout"], "Report")
            else:
                denial = dict(tool_name="mcp__scope__save_file", tool_input={"entry": "private"})
                kwargs["stdout"].write(json.dumps(dict(type="result", result="Report", permission_denials=[denial])) + "\n")
            return unittest.mock.Mock(returncode=0)

        with (tempfile.TemporaryDirectory() as tmp,
              patch.object(config, "effective_config", return_value=config.Config()),
              patch.object(runner, "WORKFLOW_STATE", Path(tmp) / "state"),
              patch.object(runner, "_claude_stream_communicate",
                           side_effect=lambda process, stdout, prompt, timeout: process.communicate(prompt, timeout=timeout)),
              patch.object(runner.subprocess, "Popen", side_effect=launch)):
            root = Path(tmp) / "repo"
            root.mkdir()
            for provider, tool, category in (("codex", "inspect_path", "operation_failed"),
                                             ("claude", "save_file", "permission_denied")):
                route = dict(provider=provider, model="fixture", effort="high", assignment={"writes": ["change.txt"]})
                diagnostics = {}
                self.assertEqual(runner.run(route, "worker", root, "brief", diagnostics=diagnostics), "Report")
                self.assertEqual(diagnostics["provider_tool_issues"], [{"category": category, "tool": tool}])

    def test_worker_cancellation_requires_proof_the_write_never_reached_the_server(self):
        """Only a completed refusal with no dispatch can keep the answer after a failed save."""
        import tomllib
        from agent_box import config, provider_runner as runner, role_tools

        def launch(command, **kwargs):
            self.assertNotIn("workspace-write", command)
            self.assertIn("shell_tool", command)
            self.assertEqual({arg for arg in command if "approval_mode" in arg},
                             {f'mcp_servers.scope.tools.{tool}.approval_mode="approve"'
                              for tool in ("save_file", "edit_file", "move_file", "remove_file")})
            setting = next(arg for arg in command if arg.startswith("mcp_servers.scope.args="))
            path = tomllib.loads(setting)["mcp_servers"]["scope"]["args"][-1]
            scope = json.loads(Path(path).read_bytes())
            if mode == "dispatched":
                args = {"entry": "docs", "text": "saved"}
                request = dict(id=1, method="tools/call", params=dict(name="save_file", arguments=args))
                with patch.object(sys, "stdin", io.StringIO(json.dumps(request))), patch.object(sys, "stdout", io.StringIO()):
                    role_tools.serve(scope)
            elif mode == "lost":
                Path(scope["failed"]).with_name("file-pending-test").touch()
            elif mode == "damaged":
                Path(scope["failed"]).with_name("file-attempted-save_file-broken").touch()
            item = dict(type="mcp_tool_call", id="write", server="scope", tool="save_file", status="failed")
            event = "item.started" if mode == "unfinished" else "item.completed"
            if mode != "lost":
                kwargs["stdout"].write(json.dumps(dict(type=event, item=item)) + "\n")
            if "-o" in command:
                Path(command[command.index("-o") + 1]).write_text("Worker report")
            codex_reply(kwargs["stdout"], "Worker report")
            return unittest.mock.Mock(returncode=0)

        with (tempfile.TemporaryDirectory() as tmp,
              patch.object(config, "effective_config", return_value=config.Config()),
              patch.object(runner, "WORKFLOW_STATE", Path(tmp) / "state"),
              patch.object(runner.subprocess, "Popen", side_effect=launch)):
            root = Path(tmp) / "repo"
            root.mkdir()
            route = dict(provider="codex", model="fixture", effort="high", assignment={"writes": ["docs"]})
            mode = "refused"
            diagnostics = {}
            self.assertEqual(runner.run(route, "worker", root, "brief", diagnostics=diagnostics), "Worker report")
            self.assertEqual(diagnostics["provider_tool_issues"], [{"category": "operation_failed", "tool": "save_file"}])
            self.assertFalse((root / "docs").exists())
            for mode in ("unfinished", "lost", "damaged", "dispatched"):
                with self.subTest(mode=mode):
                    diagnostics = {}
                    self.assertEqual(runner.run(route, "worker", root, "brief", diagnostics=diagnostics),
                                     "Worker report")
                    self.assertIn("category=denied", diagnostics["warnings"][0])
                    if mode == "dispatched":
                        self.assertEqual(diagnostics["provider_tool_issues"],
                                         [{"category": "operation_failed", "tool": "save_file"}])
            self.assertEqual((root / "docs").read_text(), "saved")

    def test_worker_refusal_is_checked_against_the_edit_that_reached_the_server(self):
        """Saving one file must not make a cancelled removal or a different save look dispatched."""
        from agent_box import agy_launch, config, mcode_launch, provider_runner as runner, role_tools
        from test_agy_workflow import ROUTE, USAGE, events as agy_events
        from test_mcode_workflow import events, stream

        saved = dict(entry="edited", text="private edit")
        expected = {"modelId": "fixture"}

        def managed(route, role, api_config, private, env, root, read_paths, **kwargs):
            server, failed = role_tools.server(route, role, private, root, read_paths, config=api_config)
            scope.update(json.loads(Path(server["args"][-1]).read_text()))
            if provider == "mcode":
                return [provider], env, private, expected, role_tools.names(role), failed
            allowed = {tool["name"] for tool in role_tools.tools(role)}
            return [provider], env, Path("/private/work"), model, allowed, failed

        def launch(command, **kwargs):
            if provider == "codex":
                scope.update(json.loads((Path(kwargs["cwd"]).parent / "scope.json").read_text()))
            request = dict(id=1, method="tools/call", params=dict(name="save_file", arguments=saved))
            with patch.multiple(sys, stdin=io.StringIO(json.dumps(request)), stdout=io.StringIO()):
                role_tools.serve(scope)
            self.assertEqual((root / "edited").read_text(), saved["text"])
            output = kwargs["stdout"]
            if provider == "codex":
                item = dict(type="mcp_tool_call", server="scope", tool=tool, id="cancel", status="failed",
                            arguments=arguments)
                output.write(json.dumps(dict(type="item.completed", item=item)) + "\n")
                if "-o" in command:
                    Path(command[command.index("-o") + 1]).write_text("Report")
                codex_reply(output, "Report")
            elif provider == "mcode":
                rows = events(expected, "Report")
                rows[3:3] = [dict(row, item=dict(id="cancel", type="tool_call", toolCall=dict(
                    name=f"mcp__scope__{tool}", status=status, arguments=arguments)))
                    for row, status in zip(rows[3:5], (1, 3))]
                output.buffer.write(stream([dict(row, sequence=i) for i, row in enumerate(rows, 1)]))
            else:
                params = dict(ServerName="scope", ToolName=tool, Arguments=arguments)
                call = dict(step_type="tool", step_index=1, state="ACTIVE", tool_name="call_mcp_tool",
                            tool_info=dict(name="call_mcp_tool", parameters=params))
                answer = dict(step_type="agent_response", step_index=2, state="DONE")
                result = dict(status="SUCCESS", response="Report", num_turns=1, usage=USAGE)
                output.buffer.write(agy_events(steps=[call, dict(call, state="ERROR"), answer], result=result).read())
            return unittest.mock.Mock(returncode=0)

        with (tempfile.TemporaryDirectory() as tmp,
              patch.object(config, "effective_config", return_value=config.Config()),
              patch.object(runner, "WORKFLOW_STATE", Path(tmp) / "state"),
              patch.object(agy_launch, "managed", side_effect=managed),
              patch.object(mcode_launch, "managed", side_effect=managed),
              patch.object(runner.subprocess, "Popen", side_effect=launch)):
            root = Path(tmp) / "repo"
            root.mkdir()
            for provider, model in (("codex", "fixture"), ("mcode", "minimax/MiniMax-M3"), ("agy", ROUTE["model"])):
                route = dict(provider=provider, model=model, effort="default", assignment={"writes": ["edited", "other"]})
                for tool, arguments, uncertain in (("remove_file", {"entry": "edited"}, False),
                                                   ("edit_file", dict(entry="edited", old="edit", new="change"), False),
                                                   ("save_file", dict(saved, entry="other"), False),
                                                   ("save_file", dict(saved, entry="dir/../edited"), True)):
                    with self.subTest(provider=provider, tool=tool, entry=arguments["entry"]):
                        scope, diagnostics = {}, {}
                        if uncertain:
                            self.assertEqual(runner.run(route, "worker", root, "brief", diagnostics=diagnostics),
                                             "Report")
                            self.assertIn("category=denied", diagnostics["warnings"][0])
                        else:
                            self.assertEqual(runner.run(route, "worker", root, "brief", diagnostics=diagnostics), "Report")
                            self.assertEqual(diagnostics["provider_tool_issues"],
                                             [{"category": "operation_failed", "tool": tool}])
                        self.assertFalse((root / "other").exists())

    def test_ordinary_worker_timeout_preserves_denied_child_tools(self):
        """A denied delegation must stay visible when a later command hangs until the limit."""
        from agent_box import agy_launch, config, mcode_launch, provider_runner as runner, workflow
        from test_agy_workflow import ROUTE
        from test_mcode_workflow import events, stream

        def managed(route, role, api_config, private, env, root, read_paths, **kwargs):
            return [provider], env, root, {"modelId": "fixture"} if provider == "mcode" else model, None, None

        def launch(command, **kwargs):
            if provider == "mcode":
                rows = events({"modelId": "fixture"}, "report")
                item = dict(id="child", type="tool_call", toolCall=dict(name="task", arguments={"prompt": "private"}, status=1))
                bash = dict(id="cmd", type="tool_call", toolCall=dict(name="bash", arguments={"command": "sleep 999"}, status=1))
                written = [*rows[:3], dict(rows[3], item=item), dict(rows[3], sequence=5, item=bash)]
            else:
                step = dict(conversation_id="turn", step_type="tool", tool_name="invoke_subagent", state="ERROR", step_index=1)
                written = [dict(event="init", conversation_id="turn", init=dict(cwd=str(kwargs["cwd"]), model=model)),
                           dict(event="step_update", step_update=step)]
            kwargs["stdout"].buffer.write(stream(written))
            kwargs["stdout"].flush()
            process = unittest.mock.Mock(returncode=None)
            process.communicate.side_effect = runner.subprocess.TimeoutExpired(provider, 1)
            return process

        with (tempfile.TemporaryDirectory() as tmp,
              patch.object(config, "effective_config", return_value=config.Config()),
              patch.object(runner, "WORKFLOW_STATE", Path(tmp) / "state"),
              patch.object(agy_launch, "managed", side_effect=managed),
              patch.object(mcode_launch, "managed", side_effect=managed),
              patch.object(runner.subprocess, "Popen", side_effect=launch)):
            root = Path(tmp) / "repo"
            root.mkdir()
            for provider, model, tool in (("mcode", "minimax/MiniMax-M3", "task"), ("agy", ROUTE["model"], "invoke_subagent")):
                with self.subTest(provider=provider), self.assertRaises(workflow.ProviderFailures) as caught:
                    workflow.execute(config.Config().workflow, dict(provider=provider, model=model, effort="default", fallbacks=[]),
                                     "worker", root, "brief")
                public = workflow.diagnostic_path(caught.exception.failures[0])
                self.assertEqual(public["category"], "timeout")
                self.assertIn({"category": "out_of_scope", "tool": tool}, public["provider_tool_issues"])
                if provider == "mcode":
                    self.assertIn({"category": "operation_incomplete"}, public["provider_tool_issues"])
                    self.assertNotIn({"category": "out_of_scope", "tool": "bash"}, public["provider_tool_issues"])
                self.assertNotIn("private", json.dumps(public["provider_tool_issues"]))

    def test_scoped_worker_timeout_preserves_safe_provider_tool_issues(self):
        """An interrupted exchange can contain tool evidence without a usable worker report."""
        from agent_box import agy_launch, config, mcode_launch, provider_runner as runner, role_tools, workflow
        from test_agy_workflow import ROUTE
        from test_mcode_workflow import events, stream

        arguments = {"entry": "private-path", "text": "private-edit"}
        report = "private-answer"

        def managed(route, role, api_config, private, env, root, read_paths, **kwargs):
            _, failed = role_tools.server(route, role, private, root, read_paths, config=api_config)
            if provider == "mcode":
                expected = {"modelId": "fixture"}
                allowed = role_tools.names(role)
            else:
                expected = model
                allowed = {tool["name"] for tool in role_tools.tools(role)}
            return [provider], env, private, expected, allowed, failed

        def launch(command, **kwargs):
            stdout = kwargs["stdout"]
            if provider == "codex":
                item = dict(type="mcp_tool_call", server="scope", tool="save_file", status="failed", arguments=arguments)
                stdout.write(json.dumps(dict(type="item.completed", item=item)) + "\n")
                codex_reply(stdout, report)
            elif provider == "claude":
                denial = dict(tool_name="mcp__scope__save_file", tool_input=arguments)
                stdout.write(json.dumps(dict(type="result", subtype="success", result=report,
                                             permission_denials=[denial])) + "\n")
            elif provider == "mcode":
                rows = events({"modelId": "fixture"}, report)
                item = dict(id="write", type="tool_call",
                            toolCall=dict(name="mcp__scope__save_file", arguments=arguments, status=1))
                stdout.buffer.write(stream([*rows[:3], dict(rows[3], item=item)]))
            else:
                params = dict(ServerName="scope", ToolName="save_file", Arguments=arguments)
                step = dict(conversation_id="turn", step_type="tool", tool_name="call_mcp_tool", state="ACTIVE",
                            step_index=1, tool_info=dict(name="call_mcp_tool", parameters=params))
                stdout.buffer.write(stream([
                    dict(event="init", conversation_id="turn", init=dict(
                        cwd=str(kwargs["cwd"]), model=model, agent="scope")),
                    dict(event="step_update", step_update=step),
                ]))
            stdout.flush()
            kwargs["stderr"].write("private-stderr")
            process = unittest.mock.Mock(returncode=None)
            process.communicate.side_effect = runner.subprocess.TimeoutExpired(provider, 1)
            return process

        settings = config.Config()
        fallback = dict(provider="codex", model="backup", effort="high")
        with (tempfile.TemporaryDirectory() as tmp,
              patch.object(workflow, "checkout_state", return_value=None),
              patch.object(config, "effective_config", return_value=settings),
              patch.object(runner, "WORKFLOW_STATE", Path(tmp) / "state"),
              patch.object(agy_launch, "managed", side_effect=managed),
              patch.object(mcode_launch, "managed", side_effect=managed),
              patch.object(runner, "_monitor_provider", wraps=runner._monitor_provider) as monitor,
              patch.object(runner, "_claude_stream_communicate",
                           side_effect=lambda process, stdout, prompt, timeout: process.communicate(prompt, timeout=timeout)),
              patch.object(runner.subprocess, "Popen", side_effect=launch) as popen):
            root = Path(tmp) / "repo"
            root.mkdir()
            for provider, model, expected_issue in (
                    ("codex", "fixture", "operation_failed"),
                    ("claude", "fixture", "permission_denied"),
                    ("mcode", "minimax/MiniMax-M3", "operation_incomplete"),
                    ("agy", ROUTE["model"], "operation_incomplete")):
                with self.subTest(provider=provider):
                    popen.reset_mock()
                    checkpoint = unittest.mock.Mock()
                    selected = dict(provider=provider, model=model, effort="default", fallbacks=[fallback])
                    if provider in ("codex", "claude"):
                        # Complete terminal success in the stream returns the report with a warning on timeout.
                        recovered = workflow.execute(settings.workflow, selected, "worker", root, "brief",
                                                     assignment={"writes": ["docs"]}, on_sync_checkpoint=checkpoint)
                        self.assertEqual(recovered["report"], report)
                        self.assertIn("category=timeout", recovered["diagnostics"]["warnings"][0])
                        self.assertEqual(recovered["diagnostics"]["provider_tool_issues"],
                                         [{"category": expected_issue, "tool": "save_file"}])
                        popen.assert_called_once()
                        self.assertIsNone(monitor.call_args.kwargs["checkpoint"])
                        checkpoint.assert_not_called()
                        continue
                    with self.assertRaises(workflow.ProviderFailures) as caught:
                        workflow.execute(settings.workflow, selected, "worker", root, "brief",
                                         assignment={"writes": ["docs"]}, on_sync_checkpoint=checkpoint)
                    failure, = caught.exception.failures
                    public = workflow.diagnostic_path(failure)
                    self.assertEqual(public["category"], "timeout")
                    self.assertEqual(public["stage"], "execution")
                    self.assertEqual(public["provider_tool_issues"], [{"category": expected_issue, "tool": "save_file"}])
                    for private in (*arguments.values(), report, "private-stderr"):
                        self.assertNotIn(private, json.dumps(public))
                        self.assertNotIn(private, str(caught.exception))
                    popen.assert_called_once()
                    self.assertIsNone(monitor.call_args.kwargs["checkpoint"])
                    checkpoint.assert_not_called()

    def test_scoped_worker_keeps_a_finished_report_after_a_refused_read(self):
        """A refused read leaves a diagnostic. Unauthorized tools and refused writes still deny the run."""
        import tomllib
        from agent_box import config, provider_runner as runner, role_tools, workflow

        def launch(command, **kwargs):
            setting = next(arg for arg in command if arg.startswith("mcp_servers.scope.args="))
            scope_path = tomllib.loads(setting)["mcp_servers"]["scope"]["args"][-1]
            scope = json.loads(Path(scope_path).read_bytes())
            calls = [dict(method="tools/list"),
                     dict(method="tools/call", params=dict(name="inspect_path", arguments={"entry": outside}))]
            if rejection:
                tool, args, _ = rejection
                calls.append(dict(method="tools/call", params=dict(name=tool, arguments=args)))
            for tool, args in (
                    ("save_file", {"entry": "private-write.txt", "text": "private argument", "executable": 17}),
                    ("inspect_path", {"entry": "source.txt", "limit": 9000}),
                    ("inspect_path", {"entry": "source.txt", "start": 2, "limit": 2000}),
                    ("save_file", {"entry": "change.txt", "text": "worker edit"})):
                calls.append(dict(method="tools/call", params=dict(name=tool, arguments=args)))
            requests = "\n".join(json.dumps(dict(call, id=i)) for i, call in enumerate(calls))
            with patch.object(sys, "stdin", io.StringIO(requests)), patch.object(sys, "stdout", io.StringIO()) as replies:
                role_tools.serve(scope)
            catalog, hint, *results = [json.loads(line)["result"] for line in replies.getvalue().splitlines()]
            self.assertFalse(hint.get("isError"))
            self.assertEqual(hint["content"][0]["text"], "File operation is outside the assigned scope")
            read_tool = next(tool for tool in catalog["tools"] if tool["name"] == "inspect_path")
            self.assertEqual(read_tool["inputSchema"]["properties"]["limit"],
                             {"type": "integer", "minimum": 1, "maximum": 2000})
            self.assertIn("limit 1..2000", read_tool["description"])
            edit = next(tool for tool in catalog["tools"] if tool["name"] == "edit_file")
            self.assertEqual(set(edit["inputSchema"]["required"]), {"entry", "old", "new"})
            self.assertIn("preferred for small changes", edit["description"].lower())
            if rejection:
                self.assertTrue(results.pop(0)["isError"])
            malformed, retry, read, save = results
            self.assertFalse(malformed.get("isError"))
            self.assertIn("boolean", malformed["content"][0]["text"])
            self.assertFalse((root / "private-write.txt").exists())
            self.assertFalse(retry.get("isError"))
            self.assertIn("limit 1..2000", retry["content"][0]["text"])
            self.assertEqual(read["content"][0]["text"].splitlines(), ["2\tsource line"])
            self.assertEqual(save["content"][0]["text"], "Saved")
            self.assertEqual(Path(scope["failed"]).exists(), bool(rejection))
            if "-o" in command:
                Path(command[command.index("-o") + 1]).write_text("worker report")
            codex_reply(kwargs["stdout"], "worker report")
            return unittest.mock.Mock(returncode=0)

        settings = config.Config()
        with (tempfile.TemporaryDirectory() as tmp,
              patch.object(workflow, "checkout_state", return_value=None),
              patch.object(config, "effective_config", return_value=settings),
              patch.object(runner, "WORKFLOW_STATE", Path(tmp) / "state"),
              patch.object(runner.subprocess, "Popen", side_effect=launch) as popen):
            root = Path(tmp) / "repo"
            root.mkdir()
            (root / "source.txt").write_text("first line\nsource line\n")
            route = dict(provider="codex", model="fixture", effort="high",
                         fallbacks=[dict(provider="codex", model="fallback", effort="high")])
            assignment = {"writes": ["change.txt", "private-write.txt"]}
            outside = str(root.parent / "private-read.txt")
            hint = {"tool": "inspect_path", "code": "path_outside_scope", "path": "outside the checkout"}
            for rejection in (
                    None,
                    ("save_file", {"entry": ".git/config", "text": "private argument"}, "protected path"),
                    ("history", {}, None),
                    ("save_file", {"entry": outside, "text": "private argument"}, "outside the checkout"),
                    ("edit_file", dict(entry="source.txt", old="source", new="private argument"), "source.txt"),
                    ("save_file", {"entry": str(root / "docs/denied.txt"), "text": "private argument"},
                     "docs/denied.txt")):
                with self.subTest(rejection=rejection):
                    popen.reset_mock()
                    (root / "change.txt").unlink(missing_ok=True)
                    if rejection:
                        result = workflow.execute(settings.workflow, route, "worker", root, "brief", assignment=assignment)
                        self.assertEqual(result["report"], "worker report")
                        self.assertIn("category=denied", result["diagnostics"]["warnings"][0])
                        expected = {"tool": rejection[0], "code": "tool_outside_scope"}
                        if rejection[2]:
                            expected.update(code="path_outside_scope", path=rejection[2])
                        self.assertEqual(result["diagnostics"]["tool_diagnostics"], [hint, expected])
                        for private in (outside, str(root / "docs/denied.txt"), "private-write.txt",
                                        "private argument"):
                            self.assertNotIn(private, json.dumps(result["diagnostics"]))
                        self.assertFalse((root / "private-write.txt").exists())
                        popen.assert_called_once()
                    else:
                        result = workflow.execute(settings.workflow, route, "worker", root, "brief", assignment=assignment)
                        self.assertEqual(result["report"], "worker report")
                        self.assertEqual(result["diagnostics"]["tool_diagnostics"], [hint])
                    self.assertEqual((root / "change.txt").read_text(), "worker edit")
                    self.assertFalse(Path(outside).exists())
                    popen.assert_called_once()

    def test_summary_exposes_only_the_supplied_pages(self):
        """An oversized assignment does not grant a scout access to the checkout."""
        import tomllib
        from agent_box import config, provider_runner, role_tools, text_delivery, workflow

        def popen(command, **kwargs):
            self.assertNotIn(str(root), command)
            self.assertFalse(Path(kwargs["cwd"]).is_relative_to(root))
            self.assertNotIn("--add-dir", command)
            if provider == "codex":
                self.assertEqual(command[command.index("-C") + 1], str(kwargs["cwd"]))
                disabled = {command[i+1] for i, flag in enumerate(command) if flag == "--disable"}
                self.assertTrue({"shell_tool", "view_image", "multi_agent"} <= disabled)
                setting = next(item for item in command if item.startswith("mcp_servers.scope.args="))
                args = tomllib.loads(setting)["mcp_servers"]["scope"]["args"]
                self.assertNotIn("unrelated", " ".join(command))
                if "-o" in command:
                    Path(command[command.index("-o") + 1]).write_text("summary")
                else:
                    codex_reply(kwargs["stdout"], "summary")
            else:
                self.assertEqual(command[command.index("--tools") + 1], "")
                self.assertEqual(command[command.index("--allowedTools") + 1], "mcp__scope__inspect_path")
                args = json.loads(command[command.index("--mcp-config") + 1])["mcpServers"]["scope"]["args"]
                kwargs["stdout"].write(json.dumps({"result": "summary"}))
            scope = json.loads(Path(args[-1]).read_bytes())
            self.assertEqual((scope["root"], scope["paths"]), (str(pages.resolve()), []))
            tool, = role_tools.tools(scope["role"])
            self.assertTrue(tool["annotations"]["readOnlyHint"])
            request = dict(id=1, method="tools/call", params=dict(name="inspect_path", arguments=dict(entry=name)))
            with patch.object(sys, "stdin", io.StringIO(json.dumps(request))), patch.object(sys, "stdout", io.StringIO()):
                role_tools.serve(scope)
            return unittest.mock.Mock(returncode=0)

        settings = config.Config()
        settings.agents.external_apis = config.parse_connections({"fixture": {
            "enabled": True, "api_key": "example-key", "codex": {"url": "https://example.invalid",
            "config": {"mcp_servers": {"unrelated": {"command": "example"}}}}}})
        with (tempfile.TemporaryDirectory() as tmp,
              patch.object(config, "effective_config", return_value=settings),
              patch.object(provider_runner, "WORKFLOW_STATE", Path(tmp) / "state"),
              patch.object(provider_runner.subprocess, "Popen", side_effect=popen)):
            root, pages = Path(tmp) / "repo", Path(tmp) / "pages"
            root.mkdir()
            pages.mkdir()
            source = list(text_delivery.page_files(pages, b"input", 256))
            name, content = source[0]
            (pages / name).write_bytes(content)
            assignment = {"pages_only": True, "required_reads": text_delivery.required_reads(source)}
            for provider, api in (("claude", ""), ("codex", ""), ("codex", "fixture")):
                with self.subTest(provider=provider, api=api):
                    route = dict(provider=provider, api_provider=api, model="fixture", effort="high", fallbacks=[])
                    result = workflow.execute(settings.workflow, route, "scout", root, "brief",
                                              read_paths=[pages], assignment=assignment)
                    self.assertEqual(result["report"], "summary")

    def test_scoped_tool_activity_overrules_a_reported_initial_quota_rejection(self):
        """Even a failed page read proves the summary scout acted before its final error."""
        import io
        from agent_box import config, provider_runner, role_tools

        refusal = (Path(__file__).parent / "fixtures/claude-initial-quota.json").read_text()

        def popen(command, **kwargs):
            server = json.loads(command[command.index("--mcp-config") + 1])["mcpServers"]["scope"]
            scope = json.loads(Path(server["args"][-1]).read_text())
            request = dict(id=1, method="tools/call", params=dict(name="inspect_path", arguments=dict(entry=entry)))
            with patch.object(sys, "stdin", io.StringIO(json.dumps(request))), patch.object(sys, "stdout", io.StringIO()):
                role_tools.serve(scope)
            kwargs["stdout"].write(refusal)
            return unittest.mock.Mock(returncode=1)

        with (tempfile.TemporaryDirectory() as tmp,
              patch.object(config, "effective_config", return_value=config.Config()),
              patch.object(provider_runner, "WORKFLOW_STATE", Path(tmp) / "state"),
              patch.object(provider_runner.subprocess, "Popen", side_effect=popen)):
            route = dict(provider="claude", model="fixture", effort="high", assignment={"pages_only": True})
            (Path(tmp) / "page").write_text("assignment")
            for entry in ("page", "../outside"):
                with self.subTest(entry=entry):
                    with self.assertRaises(provider_runner.ProviderFailure) as failure:
                        provider_runner.run(route, "scout", Path(tmp), "brief", read_paths=[Path(tmp)])
                    self.assertFalse(failure.exception.before_work)

    def test_builtin_managed_launch_reads_the_saved_proxy(self):
        """Workflow from a host shell must use the same opt-in proxy as an interactive CLI."""
        from agent_box import config, provider_runner
        settings = config.Config()
        settings.agents.proxy = config.AgentProxyConfig(True, 'http://proxy.example:8082')

        def popen(command, **kwargs):
            for name, value in settings.agents.proxy.environment().items():
                self.assertEqual(kwargs['env'][name], value)
                self.assertNotIn(value, command)
            kwargs['stdout'].write(json.dumps({'type': 'result', 'result': 'Done'}) + "\n")
            return unittest.mock.Mock(returncode=0)

        with (tempfile.TemporaryDirectory() as root,
              patch.object(config, 'effective_config', return_value=settings),
              patch.object(provider_runner, '_claude_stream_communicate',
                           side_effect=lambda process, stdout, prompt, timeout: process.communicate(prompt, timeout=timeout)),
              patch.object(provider_runner.subprocess, 'Popen', side_effect=popen)):
            route = {'provider': 'claude', 'model': 'sonnet', 'effort': 'high'}
            self.assertEqual(provider_runner.run(route, 'worker', root, 'brief'), 'Done')

    def test_sync_marker_reaches_only_child_environment_after_provider_preparation(self):
        """Both CLIs and API routes must identify nested sync without marking the coordinator or other roles."""
        from agent_box import config, external_launch, provider_runner as r
        from agent_box.sessions import SESSION_ENV
        marker = "AGENT_BOX_SYNC_EXECUTOR"
        outer_session = dict.fromkeys(SESSION_ENV, "coordinator")
        for provider in ("codex", "claude"):
            for api in ("", "fixture"):
                for role in ("sync", "worker"):
                    report = "No corrections.\nSync: UNCHANGED\n"
                    def popen(command, **kwargs):
                        self.assertNotIn("AGENT_BOX_HERDR_RUN", kwargs["env"])
                        self.assertNotIn("NODE_OPTIONS", kwargs["env"])
                        self.assertNotIn("AGENT_BOX_NOTIFY_TOKEN", kwargs["env"])
                        self.assertNotIn("AGENT_BOX_NOTIFY_CHAT_ID", kwargs["env"])
                        self.assertEqual(kwargs["env"]["AGENT_BOX_NOTIFY_OFF"], "1")
                        self.assertNotIn("BASH_ENV", kwargs["env"])
                        self.assertNotIn("SSLKEYLOGFILE", kwargs["env"])
                        self.assertTrue(SESSION_ENV.isdisjoint(kwargs["env"]))
                        self.assertEqual(kwargs["env"]["NODE_EXTRA_CA_CERTS"], str(Path.cwd() / "fixture/ca"))
                        self.assertEqual(kwargs["env"]["SSL_CERT_DIR"], str(Path.cwd() / "trust") + ":/etc/ssl")
                        self.assertEqual(kwargs["env"].get(marker), "1" if role == "sync" else None)
                        self.assertNotIn(marker, os.environ)
                        if provider == "codex" and api:
                            self.assertNotIn("-o", command)
                            codex_reply(kwargs["stdout"], report)
                        elif provider == "codex":
                            Path(command[command.index("-o") + 1]).write_text(report)
                        else:
                            kwargs["stdout"].write(json.dumps({"type": "result", "result": report}) + "\n")
                            kwargs["stdout"].flush()
                        return unittest.mock.Mock(returncode=0)
                    def prepare(command, name, cli, cfg, directory, env, **kwargs):
                        self.assertTrue(SESSION_ENV.isdisjoint(env))
                        return command, {**{key: value for key, value in env.items() if key != marker},
                                         **outer_session,
                                         "AGENT_BOX_HERDR_RUN": "coordinator", "BASH_ENV": "injected",
                                         "SSLKEYLOGFILE": "model.log"}
                    with self.subTest(provider=provider, api=api, role=role), tempfile.TemporaryDirectory() as directory, \
                            patch.dict(os.environ, {**{key: value for key, value in os.environ.items() if key != marker},
                                                    **outer_session,
                                                    "AGENT_BOX_HERDR_RUN": "coordinator", "NODE_OPTIONS": "--require=project",
                                                    "AGENT_BOX_NOTIFY_TOKEN": "bot", "AGENT_BOX_NOTIFY_CHAT_ID": "id",
                                                    "NODE_EXTRA_CA_CERTS": "./fixture/ca", "SSL_CERT_DIR": "trust:/etc/ssl",
                                                    "SSLKEYLOGFILE": "session.log"}, clear=True), \
                            patch.object(r, "_claude_stream_communicate",
                                         side_effect=lambda process, stdout, prompt, timeout: process.communicate(prompt, timeout=timeout)), \
                            patch.object(r.subprocess, "Popen", side_effect=popen), \
                            patch.object(config, "effective_config", return_value=config.Config()), \
                            patch.object(external_launch, "check_route"), patch.object(external_launch, "check_model_effort"), \
                            patch.object(external_launch, "prepare", side_effect=prepare):
                        self.assertEqual(r.run({"provider": provider, "model": "fixture", "effort": "high",
                                                "api_provider": api}, role, directory, "brief"), report)

    def test_claude_exit_zero_error_is_not_a_review_verdict(self):
        r = importlib.import_module("agent_box.provider_runner")
        with self.assertRaises(r.ProviderFailure) as caught:
            r.parse_result("claude", 0, json.dumps({"is_error": True, "result": "model is unavailable", "api_error_status": 404}), "")
        self.assertEqual(caught.exception.category, "model-unavailable")

    def test_a_verdict_is_the_one_verdict_line_among_prose(self):
        """Formatting around the line is tolerated; zero, several or an unknown value is ambiguous and fails."""
        r = importlib.import_module("agent_box.provider_runner")
        report = r.review_report("I read the diff.\n\n**Verdict:** NEEDS_WORK\n\n"
                                 "- [HIGH] api.py:5 — missing guard\n* [LOW] README.md:3 — typo\n- [P1] x.py:1 — not a severity\n")
        self.assertEqual(report, {"verdict": "NEEDS_WORK", "findings": [
            {"severity": "HIGH", "location": "api.py:5"}, {"severity": "LOW", "location": "README.md:3"}]})
        self.assertEqual(r.review_report("## Verdict: PASS\n")["verdict"], "PASS")
        for text, reason in (("The verdict is PASS.\n", "response has no Verdict line"),
                             ("Verdict: PASS\nVerdict: PASS\n", "response has more than one Verdict line"),
                             ("Verdict: PASS, mostly\n", "Verdict must be PASS, NEEDS_WORK or INCONCLUSIVE"),
                             ("Verdict: PASS\n\n- [CRITICAL] a.py:1 — data loss\n", "PASS must not list findings")):
            with self.subTest(text=text), self.assertRaises(r.ProviderFailure) as caught:
                r.review_report(text)
            self.assertEqual((caught.exception.category, caught.exception.stage, caught.exception.reason),
                             ("invalid-report", "verdict", reason))

    def test_pass_keeps_only_low_notes_outside_actionable_findings(self):
        """An advisory note survives a PASS without masking a higher-severity objection."""
        from agent_box import provider_runner as runner
        text = "Verdict: PASS\n- [LOW] README.md:5 — typo\n- [LOW] `docs/my file.md` — clarify"
        self.assertEqual(runner.review_report(text), {
            "verdict": "PASS", "findings": [],
            "notes": [{"severity": "LOW", "location": "README.md:5"}, {"severity": "LOW", "location": None}]})
        with self.assertRaises(runner.ProviderFailure):
            runner.review_report(text + "\n- [MEDIUM] app.py — missing guard")
        for joined in ("- [LOW] ui.py - [HIGH] auth.py — missing authorization",
                       "- [LOW] ui.py:12 - [HIGH] auth.py — missing authorization",
                       "- [LOW] ui.py - HIGH: auth.py:31 — missing authorization",
                       "- [LOW] ui.py:12 - HIGH: auth.py:31 — missing authorization",
                       "- [LOW] ui.py — **HIGH** auth.py — missing authorization",
                       "- [LOW] ui.py - **HIGH** auth.py — missing authorization"):
            with self.subTest(joined=joined), self.assertRaises(runner.ProviderFailure):
                runner.review_report("Verdict: PASS\n" + joined)
        self.assertEqual(runner.review_report("Verdict: PASS\n- [LOW] ui.py — High-level overview is stale")["notes"],
                         [{"severity": "LOW", "location": None}])
        # Following prose with a coordinate is not part of the note's own severity.
        prose = "Verdict: PASS\n- [LOW] a.py:3 — spelling\nCoverage: checked HIGH priority handling at alerts.py:42"
        self.assertEqual(runner.review_report(prose)["notes"], [{"severity": "LOW", "location": "a.py:3"}])

    def test_missing_line_keeps_severity_without_inventing_a_coordinate(self):
        """A reviewer can identify a file-level issue without a precise line."""
        from agent_box import provider_runner as runner
        text = "Verdict: NEEDS_WORK\n- [HIGH] src/app.py — missing check\n- [LOW] doc:5 — typo"
        self.assertEqual(runner.review_report(text)["findings"], [
            {"severity": "HIGH", "location": None}, {"severity": "LOW", "location": "doc:5"}])

    def test_a_coordinate_in_the_explanation_cannot_locate_a_file_level_finding(self):
        """A reference to another file after the separator belongs to the explanation."""
        from agent_box import provider_runner as runner
        for separator in ("—", "–", "-"):
            with self.subTest(separator=separator):
                text = f"Verdict: NEEDS_WORK\n- [HIGH] app.py {separator} inconsistent with helper.py:31 — wrong result"
                self.assertEqual(runner.review_report(text)["findings"], [{"severity": "HIGH", "location": None}])

    def test_review_report_accepts_backticked_and_ranged_locations_across_many_findings(self):
        """A large review must keep each cited location and severity so the coordinator can verify every defect."""
        from agent_box import provider_runner as runner
        locations = [
            "`agent_box/cli.py:20`",
            "`agent_box/cli.py:20-25`",
            "`agent_box/cli.py:20–25`",
            "agent_box/config.py:10-15",
            "agent_box/config.py:10–15",
            "`agent_box/config.py`:10",
        ] + [f"agent_box/workflow.py:{line}" for line in range(30, 44)]
        severities = ("CRITICAL", "HIGH", "MEDIUM", "LOW") * 5
        findings = [
            {"severity": severity, "location": location} for severity, location in zip(severities, locations)
        ]
        report = "Verdict: NEEDS_WORK\n" + "\n".join(
            f"- [{item['severity']}] {item['location']} — check {index} fails"
            for index, item in enumerate(findings, start=1)
        )
        self.assertEqual(runner.review_report(report), {"verdict": "NEEDS_WORK", "findings": findings})

    def test_literal_examples_cannot_supply_a_review_decision_or_finding(self):
        """An incomplete review may show the requested format without issuing that verdict."""
        from agent_box import provider_runner as runner
        for start, end in (("```text", "```"), ("~~~", ""), ("  ````\n```", "````"),
                           ("1. ~~~md\r\n   ", "   ~~~"), ("<!--", "-->"), ("Example <PRE class='a'>", "</pre>"),
                           ("<code>", "</code>"), ("<blockquote>\n", "</blockquote>"), ("> Example", ""),
                           ("Example `literal", "`"), ("    ", ""), ("> ", ""), ("text\u2028", "")):
            separator = "" if start.endswith((" ", "\u2028")) else "\r\n"
            for prefix, marker in (("Review incomplete.", "Verdict: PASS"),
                                   ("Verdict: NEEDS_WORK", "- [LOW] doc:1 — typo")):
                report = f"{prefix}\r\n{start}{separator}{marker}\r\n{end}"
                if start in ("> Example", "Example `literal") and marker.startswith("- "):
                    # A new list interrupts a paragraph, including a lazy
                    # quote or an unmatched delimiter before the list.
                    self.assertEqual(runner.review_report(report)["findings"][0]["severity"], "LOW")
                else:
                    with self.subTest(report=report), self.assertRaises(runner.ProviderFailure):
                        runner.review_report(report)
        for example in ("~~~text\ncheck\n~~~~", "<!-- example -->", "> quotation\n", "Use `<pre>` here."):
            self.assertEqual(runner.review_report(example + "\n**Verdict:** PASS")["verdict"], "PASS")

    def test_fenced_log_levels_do_not_discard_a_review_or_change_its_findings(self):
        """A diagnostic can carry a log level unrelated to the review's severity."""
        from agent_box import provider_runner as runner
        for verdict in ("PASS", "INCONCLUSIVE", "NEEDS_WORK\n\n- [LOW] doc:1 — typo"):
            prefix = "Verdict: " + verdict + "\n\n"
            for start, pad, end in (("```text", "", "```"), ("  ~~~~", "  ", "  ~~~~~"),
                                    ("- ```log", "  ", "  ```"), ("1. ~~~", "   ", "   ~~~")):
                log = pad + "2026-12-14 [HIGH] quota limit hit\r\n" + pad + "worker 12:45 [CRITICAL] example - retry"
                text = prefix + start + "\r\n" + log + "\r\n" + end
                with self.subTest(verdict=verdict, start=start):
                    expected = runner.review_report(prefix)
                    self.assertEqual(runner.review_report(text), expected)
                    clean = runner.redact_report(text, set(), {"HIGH", "example"}, set())
                    self.assertNotIn("HIGH", clean)
                    self.assertEqual(runner.review_report(clean), expected)
                    if verdict != "PASS":
                        after = "\n\n- [MEDIUM] app.py:7 — bug"
                        self.assertEqual(runner.review_report(text + after), runner.review_report(prefix + after))

    def test_fenced_diagnostics_cannot_hide_review_controls_or_escape_their_block(self):
        """An apparent log must not lower the severity ceiling or conceal a second decision."""
        from agent_box import provider_runner as runner
        log = "2026-12-14 [HIGH] quota limit hit"
        for verdict in ("PASS", "NEEDS_WORK\n\n- [LOW] doc:1 — typo"):
            prefix = "Verdict: " + verdict + "\n\n"
            for item in ("Verdict: PASS", "- [HIGH] f:2 — bug", "1. [HIGH] incomplete", "Severity: [HIGH] issue",
                         "# [HIGH]", "Issue [HIGH] f:2 — bug", "log - [HIGH] incomplete", log + " - [HIGH] f:3 — bug",
                         "Severity:&nbsp; [HIGH] issue", "1&#46; [HIGH] issue", "log<br> [HIGH] issue"):
                with self.subTest(verdict=verdict, item=item), self.assertRaises(runner.ProviderFailure):
                    runner.review_report(prefix + "```text\n" + item + "\n```")
            for opening, end in (("", ""), ("```text\n", ""), ("~~~\n~~~\n", ""),
                                 ("- ```log\n", "\n```"), ("<pre>\n```\n", "\n```\n</pre>")):
                with self.subTest(verdict=verdict, opening=opening), self.assertRaises(runner.ProviderFailure):
                    runner.review_report(prefix + opening + log + end)
            for value in ("```text", "HIGH"):
                text = prefix + "```text\n" + (log if value != "HIGH" else "Severity: [HIGH]") + "\n```"
                with self.assertRaisesRegex(runner.ProviderFailure, "control syntax"):
                    runner.redact_report(text, set(), {value}, set())

    def test_only_a_matching_backtick_run_in_the_same_block_can_hide_an_outcome(self):
        """A stray backtick in prose must not suppress an independent review or sync decision."""
        from agent_box import plan_sync, provider_runner as runner
        from agent_box.errors import AgentBoxError
        for label, parse in (("Verdict: PASS", runner.review_report), ("Sync: UNCHANGED", plan_sync.outcome)):
            for ticks in ("`", "``", "```", "````"):
                paragraph = "Prose " + ticks + " literal\n" + label
                for boundary in ("", "\n\n", "\n- item ", "\n> ", "\n# Heading ", "\n---\n"):
                    with self.subTest(label=label, ticks=ticks, boundary=boundary):
                        parse(paragraph + (boundary + ticks if boundary else ""))
                parse(paragraph + "\nunequal " + ticks + "`")
                for continuation in ("plain ", "2. still prose ", "    indented ", "\\"):
                    with self.subTest(continuation=continuation, ticks=ticks), self.assertRaises(AgentBoxError):
                        parse(paragraph + "\n" + continuation + ticks)
            parse("> ~~~\n> Example\n" + label)
            parse("- Prose ` literal\n" + label + "\n2. new item `")
            parse("Escaped \\``word`\n" + label + "\nend `")
            with self.assertRaises(AgentBoxError):
                parse("Escaped \\``word\n" + label + "\nend `")
            with self.assertRaises(AgentBoxError):
                parse("Unmatched ` then ``code\n" + label + "\nends``")

    def test_a_dedented_fence_can_start_a_new_example_after_a_list(self):
        """The enclosing block owns the next delimiter when a nested fence ends by dedent."""
        from agent_box import plan_sync, provider_runner as runner
        from agent_box.errors import AgentBoxError
        for marker in ("~~~", "```"):
            for before, indent in (("- ", ""), ("- item\n  ", ""), ("1. - ", "   "), ("    ", ""),
                                   ("-\n\n    ", "  "), ("- - -\n  ", "    "), ("Intro\n2. ", "   ")):
                opening = f"{before}{marker}text\n{indent}{marker}\n"
                for label, parse in (("Verdict: PASS", runner.review_report), ("Sync: UPDATED", plan_sync.outcome)):
                    with self.subTest(block=opening, label=label), self.assertRaises(AgentBoxError):
                        parse(opening + indent[:3] + label + "\n" + indent + marker)
            example = f"- item\n  {marker}text\n  sample\n  {marker}\n"
            self.assertEqual(runner.review_report(example + "Verdict: PASS")["verdict"], "PASS")
            self.assertEqual(plan_sync.outcome(example + "Sync: UPDATED"), "UPDATED")
            outside = f"- {marker}text\n{marker}\nexample\n{marker}\n"
            self.assertEqual(runner.review_report(outside + "Verdict: PASS")["verdict"], "PASS")
            for left in ("- ", "1. ", "- 1. "):
                sample = f"{left}{marker}text\n{' ' * len(left)}sample\n"
                self.assertEqual(runner.review_report(sample + "Verdict: PASS")["verdict"], "PASS")
                self.assertEqual(plan_sync.outcome(sample + "Sync: UPDATED"), "UPDATED")
                finding = "Verdict: NEEDS_WORK\n\n" + sample + "- [LOW] f:1 — typo"
                self.assertEqual(runner.review_report(finding)["findings"][0]["severity"], "LOW")

    def test_only_the_matching_outer_quote_can_release_a_workflow_decision(self):
        """A nested example or delimiter in an attribute must not end the surrounding quote."""
        from agent_box import plan_sync, provider_runner as runner
        from agent_box.errors import AgentBoxError
        for inner in ("<blockquote>inner</blockquote>", "    <BLOCKQUOTE>\ninner\n</blockquote>",
                      "<!-- </blockquote> -->", "<q>nested quote</q>", "`</blockquote>`",
                      "\n    </blockquote>\n", "\n    <code></blockquote></code>\n",
                      "<pre><code></blockquote></code></pre>", "~~~\n</blockquote>\n~~~",
                      '<span title="</blockquote>">text</span>', '<b\n title="</blockquote>">text</b>',
                      '<script title="</script>">\n</blockquote>\n</script>'):
            for marker, parse in (("Verdict: PASS", runner.review_report), ("Sync: UPDATED", plan_sync.outcome)):
                sample = f"<blockquote cite='example'>\n{inner}\n"
                with self.subTest(inner=inner, marker=marker):
                    with self.assertRaises(AgentBoxError):
                        parse(sample + marker + "\n</blockquote>")
                    parse(sample + "</blockquote>\n" + marker)

    def test_a_collapsed_or_hidden_example_cannot_issue_a_decision(self):
        """A sample verdict or status stays inert until the enclosing example closes."""
        from agent_box import plan_sync, provider_runner as runner
        from agent_box.errors import AgentBoxError
        for label, parse in (("Verdict: PASS", runner.review_report), ("Sync: UNCHANGED", plan_sync.outcome)):
            for tag in ("details", "DETAILS", "template", "kbd", "dialog", "noscript", "title", "iframe", "head"):
                opening = f'<{tag} title="x > y">\n<summary>Example output</summary>\n\n'
                closing = f"\n</{tag}>\n"
                block = opening + "<details open>Nested</details>\n<!-- </details> -->\n"
                with self.subTest(tag=tag, label=label), self.assertRaises(AgentBoxError):
                    parse(block + label + closing)
                parse(block + closing + label)

    def test_html_hidden_is_an_attribute_and_survives_an_inner_close(self):
        """Only the matching outer close can release a hidden example, regardless of its value."""
        from agent_box import plan_sync, provider_runner as runner
        from agent_box.errors import AgentBoxError
        for label, parse in (("Verdict: PASS", runner.review_report), ("Sync: UPDATED", plan_sync.outcome),
                             ("Verdict: NEEDS_WORK\n- [HIGH] x:1 — error", runner.review_report)):
            for tag in ("div", "span", "custom-box"):
                for attr in ("hidden", "HIDDEN='false'", 'id="x > y"\nhidden = ""', "hidden=until-found",
                             "data-x=hidden\thidden", "id='a\nb' hidden class=x", "aria-hidden=true",
                             'style="display: none"', "inert"):
                    block = f"<{tag} {attr}>\n<{tag}>inner</{tag}>\n<!-- </{tag}> -->\n"
                    with self.subTest(tag=tag, label=label, attr=attr):
                        with self.assertRaises(AgentBoxError):
                            parse(block + label + f"\n</{tag}>")
                        parse(block + f"</{tag}>\n" + label)
            for prefix in ('<div title="hidden">', '<div data-hidden>', '<span class=hidden>', '<input hidden>',
                           '<div><div hidden>example</div>', '<hr hidden>', '<img hidden src=x>'):
                parse(prefix + "\n" + label)

    def test_raw_html_owns_fences_and_controls_only_through_its_terminator(self):
        """A literal delimiter cannot start a Markdown example that outlives the surrounding HTML."""
        from agent_box import plan_sync, provider_runner as runner
        from agent_box.errors import AgentBoxError
        for label, parse in (("Verdict: PASS", runner.review_report), ("Sync: UPDATED", plan_sync.outcome)):
            for start, end in (("<!DOCTYPE html", ">"), ("<!ENTITY sample", ">"), ("<!--", "-->"),
                               ("<![CDATA[", "]]>"), ("<?xml", "?>"), ('<PRE class="x">', "</pre>"),
                               ("<textarea>", "</textarea>"), ("<style>", "</style>"), ("<script>", "</script>")):
                for line in ("```json", "~~~", "1. ```", "- ~~~", "    ```", "==="):
                    block = f"{start}\n\n{line}\n"
                    with self.subTest(start=start, line=line, label=label):
                        with self.assertRaises(AgentBoxError):
                            parse(block + label + "\n" + end)
                        parse(block + end + "\n" + label)
            with self.assertRaises(AgentBoxError):
                parse("<pre>\n~~~\n</pre>\n~~~\n" + label)
            with self.assertRaises(AgentBoxError):
                parse("Text\n    <!DOCTYPE html\n" + label + "\n>")

    def test_table_headers_and_short_rows_cannot_decide_a_workflow(self):
        """GFM fills missing cells, even when a row looks like a complete report."""
        from agent_box import plan_sync, provider_runner as runner
        from agent_box.errors import AgentBoxError
        for label, parse in (("Verdict: PASS", runner.review_report), ("Sync: UNCHANGED", plan_sync.outcome)):
            for example in ("Name | Status\n--- | ---\n{}", "| A | B |\n| :- | -: |\nrow\n{}",
                            "A\\|B\n:---\n{}", "Intro\n{}\n|---|", "Title\n---|\n===\n{}",
                            "- Intro\nName\n  |--|\n    example\n  {}", "- Title\n  :--\n  {}",
                            "<table><tr><td>\n{}\n</td></tr></table>", "<TABLE>\n\n{}\n\n</TABLE>"):
                with self.subTest(example=example, label=label), self.assertRaises(AgentBoxError):
                    parse(example.format(label))
            for boundary in ("\n", "## Result", "---", "    code", "2. item", "> # Heading"):
                parse(f"Name | Status\n--- | ---\nrow\n{boundary}\n{label}")
            for prose in ("Title\n---", "A|B\n|---|", "- Title\n  :--", "- Title\n:--", "<table></table>"):
                parse(f"{prose}\n{label}")

    def test_numbered_findings_can_follow_a_quote_or_table_but_cannot_be_examples(self):
        """GFM starts a new list outside a quote even if numbering resumes above one."""
        from agent_box import provider_runner as runner
        verdict = "Verdict: NEEDS_WORK\n\n"
        for marker in ("2.", "12)"):
            finding = f"{marker} [HIGH] src:2 — issue"
            for block in ("> sample", "> > nested", "> sample\ncontinued", "A|B\n-|-"):
                self.assertEqual(runner.review_report(verdict + block + "\n" + finding),
                                 runner.review_report(verdict + finding))
            for example in ("> sample\n> " + finding, finding + "\n    |---|"):
                with self.assertRaises(runner.ProviderFailure):
                    runner.review_report(verdict + example)

    def test_findings_require_a_list_item_rather_than_paragraph_text_or_indented_code(self):
        """Noninitial numbers can resume sibling lists but cannot interrupt ordinary prose."""
        from agent_box import provider_runner as runner
        prefix = "Verdict: NEEDS_WORK\n\n"
        for marker in ("0)", "2.", "034)", "999999999."):
            finding = f"{marker} [LOW] f.py:12 — Example finding"
            for prose in ("Intro", "Intro\ncontinued", "1. Intro\n   Detail\n  continued\n   more"):
                indent = "   " if prose.startswith("1.") else ""
                with self.subTest(marker=marker, prose=prose), self.assertRaises(runner.ProviderFailure):
                    runner.review_report(prefix + prose + "\n" + indent + finding)
            for block in ("Intro\n", "1. Intro", "- item\ncontinued", "# Heading", "Intro\n---"):
                runner.review_report(prefix + block + "\n" + finding)
        for marker in ("-", "1.", "2)"):
            runner.review_report(prefix + marker + "    [HIGH] f:2 — issue")
            with self.assertRaises(runner.ProviderFailure):
                runner.review_report(prefix + marker + "     [HIGH] f:2 — issue")

    def test_numbered_inline_examples_do_not_poison_later_report_blocks(self):
        """A number other than one inside prose cannot start a list or a lasting fence."""
        from agent_box import plan_sync, provider_runner as runner
        from agent_box.errors import AgentBoxError
        for label, parse in (("Verdict: PASS", runner.review_report), ("Sync: UPDATED", plan_sync.outcome)):
            for marker in ("2.", "12)", "0.", "999999999."):
                for ticks in ("```", "````"):
                    start = f"Paragraph\n{marker} {ticks}"
                    for separator in ("\n", "\n\n", "\n\t\n", "\n# Result\n"):
                        parse(start + "literal" + ticks + separator + label)
                    with self.assertRaises(AgentBoxError):
                        parse(start + "literal\n" + label + "\nend " + ticks)
            for block in ("Paragraph\n", "<!-- -->", "<pre>\n</pre>"):
                for fence in ("```", "~~~"):
                    with self.assertRaises(AgentBoxError):
                        parse(f"{block}\n2. {fence}text\n\n        {fence}\n   {label}\n   {fence}")

    def test_indent_inside_a_paragraph_keeps_inline_examples_active(self):
        """Only a new block can start indented code that makes the following delimiter literal."""
        from agent_box import plan_sync, provider_runner as runner
        from agent_box.errors import AgentBoxError
        for label, parse in (("Verdict: PASS", runner.review_report), ("Sync: UNCHANGED", plan_sync.outcome)):
            for prefix in ("<div>\n---", "<section>\n# heading", "> # title\n    > text"):
                with self.subTest(prefix=prefix), self.assertRaises(AgentBoxError):
                    parse(f"{prefix}\n    <!--\n{label}\n-->")
            for start, end in (("<!--", "-->"), ("<code>", "</code>"), ("<span hidden>", "</span>"),
                               ("<?", "?>"), ("<![CDATA[", "]]>"), ("`", "`")):
                for indent in ("    ", "\t", "       "):
                    for prose in ("Intro", "Intro\n    ---", "Intro\n    # sample", "Intro\n    > text",
                                  "> quoted", "- item", "1. item"):
                        sample = f"{prose}\n{indent}{start}\n{label}\n{end}"
                        with self.subTest(sample=sample), self.assertRaises(AgentBoxError):
                            parse(sample)
                    for block in ("Intro\n", "Intro\n---", "Intro\n===", "# Heading", "    example"):
                        parse(f"{block}\n{indent}{start}\n{label}")

    def test_a_multiline_title_or_quoted_paragraph_cannot_decide_a_workflow(self):
        """A title can hide a whole line, while a quoted heading ends before the next paragraph."""
        from agent_box import plan_sync, provider_runner as runner
        from agent_box.errors import AgentBoxError
        for label, parse in (("Verdict: PASS", runner.review_report), ("Sync: UPDATED", plan_sync.outcome)):
            for template in ('[Example](guide "Start\n{}\nEnd")', "[ref]: guide 'Text\n{}\nEnd'",
                             "![image](<two words> (Title\n{}\nEnd))", "> paragraph\n{}",
                             '<blockquote>\n\n[demo](guide "</blockquote>")\n{}\n</blockquote>'):
                for newline in ("\r", "\n", "\r\n"):
                    text = template.format(label).replace("\n", newline)
                    with self.subTest(text=text), self.assertRaises(AgentBoxError):
                        parse(text)
            for evidence in ("> # Evidence", "> > ## Evidence", "> ---", "> - ## Summary",
                             '[Example](guide "Start\nEnd")', "[ref]: guide 'Text\nEnd'",
                             '[demo](guide "literal <blockquote>")'):
                parse(evidence + "\n" + label)
        self.assertEqual(runner.review_report("> Paragraph\n## Verdict: PASS")["verdict"], "PASS")

    def test_raw_html_owns_tags_in_markdown_looking_text_until_a_blank(self):
        """An image in prose has alt text, while the same spelling in an HTML block contains live tags."""
        from agent_box import plan_sync, provider_runner as runner
        from agent_box.errors import AgentBoxError
        for label, parse in (("Verdict: PASS", runner.review_report), ("Sync: UPDATED", plan_sync.outcome)):
            for example in ("![Example <details>](image.png)", '[link](url "sample <details>")',
                            '![alt](url "sample <details>")', "![marker \\<details>](img)",
                            "![sample `<details>`](img)", "~~~\n![sample <details>](img)\n~~~"):
                for opening in ("<div>\n", "<section>\n# Example\n", "<div>"):
                    block = opening + example + "\n"
                    with self.subTest(example=example, opening=opening, label=label):
                        with self.assertRaises(AgentBoxError):
                            parse(block + label + "\n</details>\n</div>")
                        parse(block + "</details>\n\n" + label)
                parse("<div>\n\n" + example + "\n\n" + label)
            parse("<div>\n<details>\n![Example </details>](image.png)\n\n" + label)
            with self.assertRaises(AgentBoxError):
                parse("<div>\n<details>\n\n![Example </details>](image.png)\n\n" + label + "\n</details>")

    def test_only_definition_spans_can_hide_tags_in_a_report(self):
        """The same text in a paragraph and a definition has different HTML semantics."""
        from agent_box import plan_sync, provider_runner as runner
        from agent_box.errors import AgentBoxError
        for label, parse in (("Verdict: PASS", runner.review_report), ("Sync: UNCHANGED", plan_sync.outcome)):
            for tag in ("details", "code", "kbd"):
                opening, closing = f"<{tag}>", f"</{tag}>"
                definition = "[example]: " + opening
                for sample in ("Overview\n" + definition, "- Intro\n  " + definition,
                               definition + "suffix", "[ ]: " + opening,
                               definition + ' "start\n# Heading\nend"',
                               "- " + definition + ' "start\n2. New item\nend"'):
                    with self.subTest(sample=sample, label=label):
                        with self.assertRaises(AgentBoxError):
                            parse(f"{sample}\n\n{label}\n\n{closing}\n\n{definition}")
                        parse(f"{opening}\n\n{sample.replace(opening, closing)}\n\n{label}")
                for start in ("", "Overview\n\n", "- ", "[prior]: target\n"):
                    parse(start + definition + "\n\n" + label)
                    with self.assertRaises(AgentBoxError):
                        parse(f"{opening}\n\n{start}[example]: {closing}\n\n{label}\n\n{closing}")

    def test_quoted_prose_does_not_turn_visible_tags_into_an_image_caption(self):
        """A reference in another block changes how the image description renders."""
        from agent_box import plan_sync, provider_runner as runner
        from agent_box.errors import AgentBoxError
        for label, parse in (("Verdict: PASS", runner.review_report), ("Sync: UPDATED", plan_sync.outcome)):
            text = f"![sample <details>][img]\n\n{label}\n\n</details>\n\n"
            for prefix in ("> prose\n> ", ">     ", "> prose\n> 2. ", "> > nested\n> > ", "> - item\n>   "):
                with self.subTest(prefix=prefix), self.assertRaises(AgentBoxError):
                    parse(text + prefix + "[img]: pic")
            for prefix in ("> ", "> # Heading\n> ", "> 1. item\n> 2. ", "> prose\n> > "):
                parse(text + prefix + "[img]: pic")

    def test_image_descriptions_cannot_open_or_close_report_examples(self):
        """Image alt text and reference names are inert while normal link captions render markup."""
        from agent_box import plan_sync, provider_runner as runner
        from agent_box.errors import AgentBoxError
        for label, parse in (("Verdict: PASS", runner.review_report), ("Sync: UPDATED", plan_sync.outcome)):
            for tag in ("details", "blockquote", "code"):
                closing = f"</{tag}>"
                definitions = f"\n\n[Example ID]: /img\n[alt {closing}]: /img\n[{closing}]: /img"
                for image in (f"![alt {closing}](img)", f"![alt {closing}][example  id]",
                              f"![alt {closing}][]", f"![alt {closing}]", f"![logo][{closing}]",
                              f"![alt [caption](doc) {closing}](image)", f"![![logo](logo) {closing}](img)",
                              f'![alt <i title="]"> {closing}](img)', f'![alt <!-- ] --> {closing}](img)',
                              f"![alt \\] {closing}](img)", f"![alt `]` {closing}](img)",
                              f"![alt\ncontinued {closing}](img)", f"[![alt {closing}](img)](doc)"):
                    prefix = f"<{tag}>\n\n{image}\n\n"
                    with self.subTest(image=image, label=label):
                        with self.assertRaises(AgentBoxError):
                            parse(prefix + label + "\n\n" + closing + definitions)
                        parse(prefix + closing + "\n\n" + label + definitions)
                parse(f"![example <{tag}>](pic)\n\n" + label)
                for ordinary in ("[caption", "\\![escaped"):
                    parse(f"<{tag}>\n\n{ordinary} {closing}](url)\n\n" + label)
            for ending in ("](img)", "][id]\n\n[id]: img"):
                with self.assertRaises(AgentBoxError):
                    parse("![sample\n" + label + "\nend" + ending)
            for example in ("~~~\n[id]: img\n~~~", "    [id]: img", "<pre>\n[id]: img\n</pre>"):
                with self.assertRaises(AgentBoxError):
                    parse(f"![<details>][id]\n\n{label}\n\n</details>\n\n{example}")
            for target in ("(javascript:example)", "[id]\n\n[id]: javascript:example"):
                with self.assertRaises(AgentBoxError):
                    parse(f"![<details>]{target}\n\n{label}\n\n</details>")
            with self.assertRaises(AgentBoxError):
                parse(f"<details>\n\n![</details>](data:image/png;base64,AA)\n\n{label}\n\n</details>")

    def test_link_fragments_in_separate_examples_cannot_capture_a_real_decision(self):
        """Only a real caption and title in a single block can quote a standalone result."""
        from agent_box import plan_sync, provider_runner as runner
        from agent_box.errors import AgentBoxError
        for label, parse in (("Verdict: PASS", runner.review_report), ("Sync: UPDATED", plan_sync.outcome)):
            for gap in ("\n", "\n\n", "\n  \t\n"):
                for ticks in ("`", "``"):
                    start = ticks + '[example](doc "start' + ticks
                    end = ticks + 'end")' + ticks
                    parse(gap.join((start, label, end)))
            for start in ('[example](doc "start', '[ref]: doc "start'):
                parse(start + '\n\n' + label + '\n\nend")')
                parse(start + '\n' + label + '\n# Heading\nend")')
            with self.assertRaises(AgentBoxError):
                parse('[label with `]` inside](doc "start\n' + label + '\nend")')

    def test_redact_report_preserves_backticked_and_ranged_numeric_coordinates(self):
        """Redact custom values without losing verifiable citations and reject overlaps with real secrets."""
        from agent_box import provider_runner as runner
        prefix = "Verdict: NEEDS_WORK\n- [HIGH] "
        for location, value, expected in (
            ("dir20/a.py:20", "20", "dir<redacted>/a.py:20"),
            ("`dir20/a.py:20`", "20", "`dir<redacted>/a.py:20`"),
            ("dir20/a.py:20-25", "20", "dir<redacted>/a.py:20-25"),
            ("`dir25/a.py:20–25`", "25", "`dir<redacted>/a.py:20–25`"),
        ):
            with self.subTest(location=location):
                report = f"{prefix}{location} — unexpected value {value}\n"
                cleaned = runner.redact_report(report, set(), set(), {value})
                self.assertEqual(cleaned, f"{prefix}{expected} — unexpected value <redacted credential>\n")
                self.assertEqual(runner.review_report(cleaned)["findings"],
                                 [{"severity": "HIGH", "location": expected}])

        with self.assertRaisesRegex(runner.ProviderFailure, "control syntax"):
            runner.redact_report(f"{prefix}`src/a.py:20–25` — bug", set(), {"20"}, set())

    def test_ranged_and_backticked_citations_preserve_severity_boundaries(self):
        """A range cannot swallow a second severity, and a full backticked citation keeps literal brackets in paths."""
        from agent_box import provider_runner as runner
        for separator in ("-", "–"):
            report = f"Verdict: NEEDS_WORK\n- [LOW] ui.py:12{separator}14 typo. [HIGH] auth.py:31 — missing authorization\n"
            with self.subTest(separator=separator), self.assertRaisesRegex(runner.ProviderFailure, "malformed finding"):
                runner.review_report(report)
        quoted = "Verdict: NEEDS_WORK\n- [HIGH] `notes 2. [HIGH] draft.md:7–9` — problem\n"
        self.assertEqual(
            runner.review_report(quoted)["findings"],
            [{"severity": "HIGH", "location": "`notes 2. [HIGH] draft.md:7–9`"}],
        )
        quoted_path = "Verdict: NEEDS_WORK\n- [MEDIUM] `notes/Meeting 13:10–12 — follow-up.md`:42 — problem\n"
        self.assertEqual(
            runner.review_report(quoted_path)["findings"],
            [{"severity": "MEDIUM", "location": "`notes/Meeting 13:10–12 — follow-up.md`:42"}],
        )
        double_quoted = "Verdict: NEEDS_WORK\n- [MEDIUM] ``a`b 13:10–12 — follow-up.md``:42 — problem\n"
        self.assertEqual(
            runner.review_report(double_quoted)["findings"],
            [{"severity": "MEDIUM", "location": "``a`b 13:10–12 — follow-up.md``:42"}],
        )
        longer_run = "Verdict: NEEDS_WORK\n- [HIGH] `notes``:7 — draft.md`:42 — unsafe default\n"
        self.assertEqual(
            runner.review_report(longer_run)["findings"],
            [{"severity": "HIGH", "location": "`notes``:7 — draft.md`:42"}],
        )
        cross_file = "Verdict: NEEDS_WORK\n- [HIGH] `src/auth.py`:42 — see `src/helper.py:17` — unauthorized access\n"
        self.assertEqual(
            runner.review_report(cross_file)["findings"],
            [{"severity": "HIGH", "location": "`src/auth.py`:42"}],
        )
        padded = "Verdict: NEEDS_WORK\n- [HIGH] ` src/file.py:20–25 ` — result is discarded\n"
        self.assertEqual(
            runner.review_report(padded)["findings"],
            [{"severity": "HIGH", "location": "` src/file.py:20–25 `"}],
        )
        fenced_nested = (
            "Verdict: PASS\n```text\n    ```\nCoverage: 82%\n```\n<pre>\nCoverage: 90%\n</pre>\n"
            "- Example output\n  Coverage: sample\n- Lazy continuation\nCoverage: lazy\nCoverage:\n"
            "`Coverage: span\nCoverage: 82%`\n"
            "<!--\nCoverage: sample -->\nCoverage: inspected all files.\n"
        )
        self.assertEqual(runner.coverage_lines(fenced_nested), ["Coverage: inspected all files."])
        self.assertEqual(runner.coverage_lines("Verdict: PASS\n```text\nok\n```\nCoverage: after fence.\n---\nCoverage: after rule.\n"),
                         ["Coverage: after fence.", "Coverage: after rule."])
        with self.assertRaisesRegex(runner.ProviderFailure, "control syntax"):
            runner.redact_report(
                "Verdict: NEEDS_WORK\n- [HIGH] src/a.py:10–20 — first observed at src/b.py:45 — result discarded\n",
                set(), {"20"}, set(),
            )

    def test_redaction_cannot_turn_an_example_into_a_control(self):
        """A replacement of the opening delimiter must not expose previously quoted outcomes."""
        from agent_box import provider_runner as runner
        for label in ("Verdict: PASS", "Sync: UNCHANGED"):
            for opening in ("<!--", "````", "<code>"):
                with self.subTest(opening=opening, label=label), self.assertRaisesRegex(
                        runner.ProviderFailure, "overlaps report control"):
                    runner.redact_report(f"{opening}\n{label}\n", set(), {opening}, set())

    def test_list_formatting_cannot_remove_a_severity_or_validate_a_contradictory_pass(self):
        """All Markdown list markers retain the same severity across secret removal and verdict parsing."""
        from agent_box import provider_runner as runner
        for prefix in ("1.", "2)", "+", "-", "*"):
            line = f"{prefix} [HIGH] file:1 — HIGH private"
            with self.subTest(prefix=prefix):
                report = runner.redact_report("Verdict: NEEDS_WORK\n" + line, set(), {"HIGH", "private"}, set())
                self.assertEqual(runner.review_report(report)["findings"], [{"severity": "HIGH", "location": "file:1"}])
                self.assertNotIn("HIGH private", report)
                with self.assertRaises(runner.ProviderFailure):
                    runner.review_report("Verdict: PASS\n" + line)
        for text in ("No actionable details", "- [LOW] a:1 — typo\n1. **[HIGH]** b:2 — unsafe",
                     "- [LOW] a:1 — typo\n- [CRITICAL]", "- [HIGH]missing-location",
                     "- [LOW] a:1 — typo\n- [HIGH ] b:2 — unsafe", "- [LOW] a:1 — typo\n- [ HIGH] b:2 — unsafe",
                     "- [LOW] a:1 — typo\n- \\[HIGH] b:2 — unsafe", "- [LOW] a:1 — typo\n1\\. \\[HIGH\\] b:2 — unsafe"):
            with self.subTest(text=text), self.assertRaises(runner.ProviderFailure):
                runner.review_report("Verdict: NEEDS_WORK\n" + text)

    def test_formatted_severity_cannot_disappear_beside_a_minor_finding(self):
        """Markup inside a severity must neither lower the recorded ceiling nor permit a contradictory PASS."""
        from agent_box import provider_runner as runner
        for label in ("**HIGH**", "_high_", "~~HIGH~~", "H*I*G*H", "`HIGH`", "** HIGH **", "\\*HIGH\\*",
                      "Severity: HIGH", "severity = **critical**", "Severity: H*I*G*H", "Issue Severity — High"):
            for verdict in ("PASS", "NEEDS_WORK\n- [LOW] a:1 — typo"):
                report = f"Verdict: {verdict}\n- [{label}] b:2 — wrong result"
                with self.subTest(label=label, verdict=verdict), self.assertRaises(runner.ProviderFailure):
                    runner.review_report(report)
        with self.assertRaisesRegex(runner.ProviderFailure, "control syntax"):
            runner.redact_report("Verdict: PASS\n- [**HIGH**] b:2 — wrong result", set(), {"HIGH"}, set())

    def test_severity_is_reserved_independently_of_the_list_prefix(self):
        """A wrapper or an earlier label must not make a second severity invisible."""
        from agent_box import provider_runner as runner
        for item in ("- <strong>[HIGH]</strong>", "- [<em>HIGH</em>]", "Issue [P1] [HIGH]",
                     "- [x] [HIGH]", "<li>&lbrack;HIGH&rbrack;", "- [LOW] a:1 — typo<br>- [HIGH]"):
            for verdict in ("PASS", "NEEDS_WORK\n- [LOW] a:1 — typo"):
                report = f"Verdict: {verdict}\n{item} b:2 — wrong result"
                with self.subTest(item=item, verdict=verdict), self.assertRaises(runner.ProviderFailure):
                    runner.review_report(report)
        with self.assertRaisesRegex(runner.ProviderFailure, "control syntax"):
            runner.redact_report("Verdict: PASS\n- <strong>[HIGH]</strong> b:2 — bug", set(), {"HIGH"}, set())

    def test_a_finding_that_shares_a_line_cannot_disappear(self):
        """The incremental ceiling reads parsed findings, so a HIGH that is overlooked would be waived."""
        from agent_box import provider_runner as runner
        for rest in (". - [HIGH] change.py:31 — missing authorization check", " 2. [HIGH] auth.py:31: Missing check",
                     " 2. [HIGH] Deployment overwrites live settings.",
                     ". - [HIGH] [change.py:31](https://example.com/change.py) — wrong account",
                     ". - **Severity: HIGH** change.py:23 — missing check",
                     ". - [HIGH]\n  change.py:31 — wrong account selected",
                     "\n- [LOW] **Severity: HIGH** change.py:12 — wrong account selected"):
            with self.subTest(rest=rest), self.assertRaisesRegex(runner.ProviderFailure, "malformed finding"):
                runner.review_report("Verdict: NEEDS_WORK\n- [LOW] change.py:1 — typo" + rest)

    def test_unbracketed_severity_with_a_location_cannot_hide_a_finding(self):
        """A second finding with a bare severity can change the incremental decision."""
        from agent_box import provider_runner as runner
        for label in ("- **HIGH**", "High:", "1. Critical", "> * _medium_", "Severity: low", "<b>HIGH</b>"):
            for verdict in ("PASS", "NEEDS_WORK\n- [LOW] a:1 — typo"):
                report = f"Verdict: {verdict}\n{label} service.py:51 — wrong account selected"
                with self.subTest(label=label, verdict=verdict), self.assertRaises(runner.ProviderFailure):
                    runner.review_report(report)
        with self.assertRaisesRegex(runner.ProviderFailure, "control syntax"):
            runner.redact_report("Verdict: PASS\n- **HIGH** b:2 — bug", set(), {"HIGH"}, set())
        runner.review_report("Verdict: PASS\n- High confidence after checking service.py.\nRead src/high.py:2")

    def test_review_report_rejects_disguised_severities_with_en_dash_ranges(self):
        """A malformed severity with a ranged citation must block acceptance of an incomplete verdict."""
        from agent_box import provider_runner as runner
        for report in (
            "Verdict: NEEDS_WORK\n- [LOW] doc.md:1 — typo\n- HIGH agent_box/cli.py:10–20 — problem",
            "Verdict: PASS\n- MEDIUM src/a.py:10–12 — bug",
            "Verdict: PASS\n- High wrong account in agent_box/cli.py:10–20 — missing check",
        ):
            with self.subTest(report=report), self.assertRaisesRegex(runner.ProviderFailure, "malformed finding"):
                runner.review_report(report)

    def test_uppercase_severity_bullets_with_wrapped_sources_cannot_lower_the_ceiling(self):
        """An explanation before a source must not hide a second, more serious issue."""
        from agent_box import provider_runner as runner
        for verdict in ("PASS", "NEEDS_WORK\n- [LOW] a:1 — typo"):
            first = f"Verdict: {verdict}\n"
            for label in ("- HIGH", "2. CRITICAL", "* **MEDIUM**", "> - _HIGH_", "- [x] HIGH"):
                for wrap in ("\n  ", "\r\n", "<br>", "\n  when saving\n  "):
                    report = first + label + " Settings are overwritten" + wrap + "src/config.py:71"
                    with self.subTest(report=report), self.assertRaisesRegex(runner.ProviderFailure, "malformed finding"):
                        runner.review_report(report)
            for evidence in ("- High effort", "- **High** effort", "- Low confidence", "- Critical paths"):
                self.assertEqual(runner.review_report(first + evidence + "\n  docs.md:51 — checked"),
                                 runner.review_report(first))
        with self.assertRaisesRegex(runner.ProviderFailure, "control syntax"):
            runner.redact_report("Verdict: PASS\n- HIGH Settings are overwritten\n  config.py:71", set(), {"HIGH"}, set())

    def test_adjacent_punctuation_cannot_hide_an_uppercase_severity_bullet(self):
        """A missing space must not turn a higher severity into ordinary explanation text."""
        from agent_box import provider_runner as runner
        for first in ("PASS\n", "PASS\nNotes ", "NEEDS_WORK\n- [LOW] a:1 — typo\n", "NEEDS_WORK\n- [LOW] a:1 — typo "):
            for label in ("- HIGH— ", "1. CRITICAL–", "* MEDIUM:", "- **HIGH**&mdash;", "- Severity: high/"):
                report = f"Verdict: {first}{label}src/auth.py:27 accepts unsigned requests"
                with self.subTest(report=report), self.assertRaisesRegex(runner.ProviderFailure, "malformed finding"):
                    runner.review_report(report)
            for prose in ("- Higher confidence", "- HIGHER limits", "- High-level design"):
                self.assertEqual(runner.review_report(f"Verdict: {first}{prose} in app.py:2"),
                                 runner.review_report(f"Verdict: {first}"))

    def test_severity_fields_are_reserved_even_when_the_source_is_on_another_line(self):
        """Rendered breaks and headings must not hide a reported defect from PASS or incremental review."""
        from agent_box import provider_runner as runner
        for label in ("- **Severity:** HIGH", "### Severity = _critical_", "Severity: High.", "1. Low:",
                      "- Severity: MEDIUM — wrong account", "## HIGH", "- **High**", "Severity: low"):
            for separator in ("\n  ", "\n\n", "<br>", "</p><p>"):
                for verdict in ("PASS", "NEEDS_WORK\n- [LOW] a:1 — typo"):
                    report = f"Verdict: {verdict}\n{label}{separator}service.py:51 — wrong account"
                    with self.subTest(report=report), self.assertRaises(runner.ProviderFailure):
                        runner.review_report(report)
        with self.assertRaisesRegex(runner.ProviderFailure, "control syntax"):
            runner.redact_report("Verdict: PASS\n- **Severity:** HIGH\n  b:2 — bug", set(), {"HIGH"}, set())

    def test_review_prose_can_describe_effort_and_cite_a_location(self):
        """Words such as high and low in evidence are not severity labels."""
        from agent_box import provider_runner as runner
        for evidence in ("The high effort route was checked at agent_box/mcode_launch.py:226",
                         "- Checked critical paths at service.py:12 — verified",
                         "High effort is covered by test_routes.py:5",
                         "Read src/low/model.py:7 and medium.py:3"):
            for verdict in ("PASS", "NEEDS_WORK\n- [LOW] report.py:2 — typo"):
                with self.subTest(evidence=evidence, verdict=verdict):
                    text = "Verdict: " + verdict + "\n" + evidence
                    clean = runner.redact_report(text, set(), {"high"}, set())
                    self.assertEqual(runner.review_report(text), runner.review_report(clean))

    def test_linked_source_locations_do_not_hide_an_invalid_severity_prefix(self):
        """A Markdown link can put the only source coordinate behind a multiword caption."""
        from agent_box import provider_runner as runner
        for label in ("**HIGH**", "Critical:", "[High](levels)", "~~[HIGH](levels)~~"):
            for link in ("[scope server](agent_box/role_tools.py#L109)", "[first file:13](code)",
                         "[scope server](file:7)", "[scope server](<a b#L1-L3>)", "[read me](file#L3 \"source\")"):
                for verdict in ("PASS", "NEEDS_WORK\n- [LOW] report.py:2 — typo"):
                    with self.subTest(label=label, link=link, verdict=verdict), self.assertRaises(runner.ProviderFailure):
                        runner.review_report(f"Verdict: {verdict}\n- {label} {link} — wrong access")

    def test_evidence_links_do_not_turn_effort_into_an_extra_finding(self):
        """A link caption can start with a severity word, but linking the severity cannot hide a finding."""
        from agent_box import provider_runner as runner
        for verdict in ("PASS", "NEEDS_WORK\n- [LOW] report.py:2 — typo"):
            for level in ("High", "LOW", "medium", "Critical"):
                report = f"Verdict: {verdict}\nThe [{level}](guide.md) setting was exercised."
                with self.subTest(level=level):
                    cleaned = runner.redact_report(report, set(), {"guide.md"}, set())
                    self.assertEqual(runner.review_report(report), runner.review_report(cleaned))
            for link in ("[high effort](docs/integrations/workflow.md)", "[Low latency](a#L32)",
                         "[critical paths](<docs/path with spaces.md>)", "[medium effort](guide 'title')"):
                report = "Verdict: " + verdict + "\n- " + link
                with self.subTest(link=link):
                    cleaned = runner.redact_report(report, set(), {"high", "guide"}, set())
                    self.assertEqual(runner.review_report(report), runner.review_report(cleaned))
            for marker in ("[HIGH](docs)", "[High severity](docs)", "[high effort](unclosed", "[HIGH issue]"):
                with self.subTest(marker=marker), self.assertRaises(runner.ProviderFailure):
                    runner.review_report(f"Verdict: {verdict}\n- {marker} b:2 — wrong account")
            for finding in ("**[HIGH](docs)** b:2 — unsafe", "[High](docs): b:2 — unsafe",
                            "[High](docs) [file name:2](src) — unsafe", "[HIGH](b:2) — unsafe", "[High](docs) file with spaces:2 — unsafe",
                            "[HIGH](docs) [file.py:2](src) — unsafe", "[HIGH](docs) `b:2` — unsafe"):
                with self.subTest(finding=finding), self.assertRaises(runner.ProviderFailure):
                    runner.review_report(f"Verdict: {verdict}\n- {finding}")

    def test_a_linked_severity_heading_cannot_disappear_before_its_source(self):
        """Linking a standalone severity must not conceal a finding on the next line."""
        from agent_box import provider_runner as runner
        for first in ("PASS", "NEEDS_WORK\n- [LOW] a:1 — typo"):
            prefix = f"Verdict: {first}\n"
            for heading in ("### [HIGH](guide)", "[Critical](guide)\n---", "> **[Medium](guide)**:",
                            "[low severity](<some guide>)\n===",
                            "<h3><em>[high severity](<two words>)</em></h3>", "## [HIGH](guide 'title') ##"):
                report = prefix + heading + "\nauth.py:31 — Missing authorization"
                with self.subTest(heading=heading), self.assertRaisesRegex(runner.ProviderFailure, "malformed finding"):
                    runner.review_report(report)
            for caption in ("### [High effort](guide)", "[High](guide) effort was selected.", "The [HIGH](guide)"):
                self.assertEqual(runner.review_report(prefix + caption), runner.review_report(prefix))
        with self.assertRaisesRegex(runner.ProviderFailure, "control syntax"):
            runner.redact_report("Verdict: PASS\n### [HIGH](guide)\na:3 — bug", set(), {"HIGH"}, set())

    def test_a_severity_bullet_cannot_hide_its_only_source_in_the_label_url(self):
        """A higher severity must block incremental acceptance even with no separator after the link."""
        from agent_box import provider_runner as runner
        for first in ("Verdict: PASS\n", "Verdict: NEEDS_WORK\n- [LOW] a:1 — typo. "):
            for label in ("2. [HIGH]", "- **[High]({})**", "1) [Critical severity]", "* [Severity: HIGH]", "- [x] [HIGH]"):
                for url in ("https://example.org/auth.py#L31", "<auth check.py:31>", "docs#L3 'title'", "guide"):
                    link = label.format(url) if "{}" in label else label + "(" + url + ")"
                    text = first + link + " Missing authorization"
                    with self.subTest(text=text), self.assertRaises(runner.ProviderFailure):
                        runner.review_report(text)
                    with self.assertRaisesRegex(runner.ProviderFailure, "control syntax"):
                        runner.redact_report(text, set(), {"HIGH", "High", "Critical"}, set())
            for sample in ("The [HIGH](a#L3) setting was checked.", "- [Low latency](a#L32)"):
                self.assertEqual(runner.review_report(first + sample), runner.review_report(first))

    def test_inline_severity_examples_are_prose_but_quoted_finding_prefixes_still_fail(self):
        """A valid report may describe the review format without adding a second finding."""
        from agent_box import provider_runner as runner
        for verdict in ("PASS", "NEEDS_WORK\n- [LOW] f:1 — typo"):
            prefix = f"Verdict: {verdict}\n"
            for example in ("The parser preserves the literal `[HIGH]` marker.",
                            "- Checked ``a ` [MEDIUM]`` and `[CRITICAL]`.", "See `[LOW]` for an example."):
                self.assertEqual(runner.review_report(prefix + example), runner.review_report(prefix))
            for marker in ("- `[HIGH]`", "Issue `[HIGH]`", "1. ``[HIGH]``", "- [`HIGH`]"):
                with self.subTest(marker=marker), self.assertRaises(runner.ProviderFailure):
                    runner.review_report(prefix + marker + " f:2 — unsafe")

    def test_continuations_keep_complete_examples_quoted_without_hiding_real_findings(self):
        """Line wrapping must not promote a literal example or hide a separate severity."""
        from agent_box import provider_runner as runner
        first = "Verdict: NEEDS_WORK\n- [LOW] parser.py:9 — rejects"
        for wrap in ("\n  ", "\r\n    ", "\n  the following\n  "):
            for sample in ("`- [HIGH] f:3 — bug`", "``- [HIGH] `a:3` — bug``", "`- HIGH a:2 — bug`"):
                text = first + wrap + sample
                self.assertEqual(runner.review_report(text), runner.review_report(first))
                clean = runner.redact_report(text, set(), {"HIGH"}, set())
                self.assertEqual(runner.review_report(clean), runner.review_report(first))
                with self.assertRaises(runner.ProviderFailure):
                    runner.review_report(text + " - [HIGH] f:4 — real")
                findings = runner.review_report(text + "\n  - [HIGH] f:4 — real")["findings"]
                self.assertEqual([item["severity"] for item in findings], ["LOW", "HIGH"])
            for prefix in ("`[HIGH]`", "- **[HIGH]**", "Severity: HIGH"):
                with self.assertRaises(runner.ProviderFailure):
                    runner.review_report(first + wrap + prefix + " f:3 — real")

    def test_severity_words_inside_filenames_are_part_of_the_location(self):
        """A bracketed filename is a location, while a second standalone severity remains ambiguous."""
        from agent_box import provider_runner as runner
        for location in ("fixtures/[High]/input.py:12", "[HIGH]/input.py:1", "a/[LOW].md:2", "a[LOW]b:3",
                         "docs/rollout [LOW] notes.md:12", "one [HIGH] [CRITICAL] two:5", "[LOW]:12",
                         "High Availability.md:12", "LOW Cost.md:2", "critical changes.txt:7"):
            report = f"Verdict: NEEDS_WORK\n- [LOW] {location} — fix"
            self.assertEqual(runner.review_report(report)["findings"], [{"severity": "LOW", "location": location}])
        for duplicate in ("[HIGH]", "[HIGH](guide)", "**[HIGH]**", "[x] [HIGH]", "<b>&lbrack;HIGH&rbrack;</b>",
                          "- [HIGH]", "> 1. [HIGH]", "\\[HIGH\\]", "[P1] `[HIGH]` file",
                          "**Severity: HIGH**", "[x] Severity: High", "Severity: _critical_", "**High:**"):
            with self.subTest(duplicate=duplicate), self.assertRaises(runner.ProviderFailure):
                runner.review_report(f"Verdict: NEEDS_WORK\n- [LOW] {duplicate} a:1 — fix")

    def test_an_incomplete_location_cannot_consume_another_finding(self):
        """A second bullet or field before the first usable line number is still control syntax."""
        from agent_box import provider_runner as runner
        prefix = "Verdict: NEEDS_WORK\n- [LOW] "
        for initial in ("ui.py — typo. ", "ui.py:0 - typo. ", "ui.py:12: typo. ", "ui.py "):
            for marker in ("2. [HIGH]", "- [HIGH]", "1) **[Critical]**", "Severity: HIGH", "- **HIGH**"):
                path = initial + marker + " auth.py"
                with self.subTest(path=path), self.assertRaisesRegex(runner.ProviderFailure, "malformed finding"):
                    runner.review_report(prefix + path + ":31 — wrong account")
                quoted = f"`{path}`:31"
                self.assertEqual(runner.review_report(prefix + quoted + " — typo")["findings"],
                                 [{"severity": "LOW", "location": quoted}])
        with self.assertRaisesRegex(runner.ProviderFailure, "control syntax"):
            runner.redact_report(prefix + "ui.py — typo. 2. [HIGH] auth.py:31 — wrong account", set(), {"HIGH"}, set())

    def test_a_finding_can_quote_severity_labels_in_its_explanation(self):
        """Evidence in the problem text must not become another severity during parsing or redaction."""
        from agent_box import provider_runner as runner
        text = "Verdict: NEEDS_WORK\n- [MEDIUM] f:2 — drops a literal [HIGH] marker and [LOW] in examples"
        expected = [{"severity": "MEDIUM", "location": "f:2"}]
        self.assertEqual(runner.review_report(text)["findings"], expected)
        clean = runner.redact_report(text, set(), {"HIGH"}, set())
        self.assertNotIn("HIGH", clean)
        self.assertEqual(runner.review_report(clean)["findings"], expected)
        for invalid in (text + "<BR />- **HIGH** other:3 — separate issue", text.replace("f:2", "[HIGH] f:2")):
            with self.assertRaisesRegex(runner.ProviderFailure, "malformed finding"):
                runner.review_report(invalid)

    def test_two_findings_on_one_line_cannot_be_saved_as_one(self):
        """A merged bullet still matters for the ceiling, but quoted examples remain evidence."""
        from agent_box import provider_runner as runner
        first = "Verdict: NEEDS_WORK\n- [LOW] ui.py:12 — typo. "
        for marker in ("- [HIGH]", "1. [HIGH]", "+ **[Critical]**", "[Severity: HIGH]", "`[HIGH]`",
                       "[High](levels)", "&#91;HIGH&#93;", "- **HIGH**", "2) Severity: High", r"\<br>- [HIGH]"):
            second = marker + " src/auth check.py:31 — missing check"
            with self.subTest(marker=marker), self.assertRaisesRegex(runner.ProviderFailure, "malformed finding"):
                runner.review_report(first + second)
        with self.assertRaisesRegex(runner.ProviderFailure, "control syntax"):
            runner.redact_report(first + "- [HIGH] auth.py:31 — bug", set(), {"HIGH"}, set())
        for source in ("`auth.py:31 — bug`", "[auth](src#L31-L34) — bug"):
            with self.subTest(source=source), self.assertRaises(runner.ProviderFailure):
                runner.review_report(first + "- [HIGH] " + source)
        for example in ("`- [HIGH] auth.py:31 — bug`", "prints ``[HIGH] `a:1` — bug``", "`- HIGH a:2 — bug`",
                        "missing [HIGH] marker in auth.py:31", "auth.py:31 — prints [HIGH]"):
            with self.subTest(example=example):
                self.assertEqual(runner.review_report(first + example), runner.review_report(first))

    def test_appended_finding_is_ambiguous_with_any_problem_separator(self):
        """Only the first finding can use a canonical separator to establish a valid line."""
        from agent_box import provider_runner as runner
        first = "Verdict: NEEDS_WORK\n- [LOW] ui.py:12 — typo. "
        for label in ("2. [HIGH]", "- <b>[High]</b>", "1) **Critical**", "Severity: HIGH", "[HIGH]", "[High](levels)"):
            for source in ("auth.py:31", "[auth.py:31](file)", "[source](code#L31)", "`auth.py:31`"):
                for suffix in (": Missing check", " | wrong account", " missing check", ""):
                    item = f"{label} {source}{suffix}"
                    with self.subTest(item=item):
                        with self.assertRaisesRegex(runner.ProviderFailure, "malformed finding"):
                            runner.review_report(first + item)
                        self.assertEqual(runner.review_report(first + "``" + item + " ``"), runner.review_report(first))
        for evidence in ("model - high effort in auth.py:31", "missing [HIGH] marker in auth.py:31"):
            self.assertEqual(runner.review_report(first + evidence), runner.review_report(first))

    def test_secondary_list_labels_require_locations_even_after_a_valid_finding(self):
        """An omitted source cannot hide explicit markers, while prose can still quote examples."""
        from agent_box import provider_runner as runner
        first = "Verdict: NEEDS_WORK\n- [LOW] ui.py:12 — typo. "
        for marker in ("2. [HIGH]", "- <b>[Critical]</b>", "1) **HIGH**", "Severity: HIGH",
                       "[Severity: HIGH]", "+ [HIGH]", "* **[HIGH]**", "1. &#91;HIGH&#93;",
                       "Severity: [HIGH]", "severity = [Critical](levels)", "- **Severity:** [HIGH]",
                       "Severity: [H*I*G*H]", "Severity &#58; &#91;HIGH&#93;", "Severity: <b>[HIGH]</b>"):
            item = marker + " Missing check"
            with self.subTest(item=item):
                with self.assertRaisesRegex(runner.ProviderFailure, "malformed finding"):
                    runner.review_report(first + item)
                self.assertEqual(runner.review_report(first + "`" + item + "`"), runner.review_report(first))
        with self.assertRaisesRegex(runner.ProviderFailure, "control syntax"):
            runner.redact_report(first + "2. [HIGH] Missing check", set(), {"HIGH"}, set())
        with self.assertRaisesRegex(runner.ProviderFailure, "control syntax"):
            runner.redact_report(first + "Severity: [HIGH] Missing check", set(), {"HIGH"}, set())
        for gap in (" ", "\n  ", "\r\n", "<br>"):
            for value in ("[HIGH]", "`[HIGH]`", "[High](levels)", "HIGH"):
                text = first + "Severity:" + gap + value + " Missing check"
                with self.subTest(text=text), self.assertRaisesRegex(runner.ProviderFailure, "malformed finding"):
                    runner.review_report(text)

    def test_joined_findings_keep_their_severity_across_source_link_formats(self):
        """Link formatting must not change whether a second defect is recognized or a code example is ignored."""
        from agent_box import provider_runner as runner
        first = "Verdict: NEEDS_WORK\n- [LOW] ui.py:12 — typo. "
        for source in ("[change.py:31](https://example.com/change.py)", "[file name:31](<a b> 'link')",
                       "[source](file#L31-L32 \"title\")", "[file:31][source]", "`file:31`", "file:31:7",
                       '[file:31](<dir with space> "title")', '[source](file:31 "<br>")'):
            for marker in ("- [HIGH]", "2. [Critical]", "1) **HIGH**", "- **Severity: HIGH**",
                           "- **Severity:** High", "2. _Severity_ = **critical**", "Severity: HIGH",
                           "- <strong>Severity: HIGH</strong>"):
                for detail in (source + " — wrong account", "— wrong account (" + source + ")"):
                    second = marker + " " + detail
                    with self.subTest(second=second):
                        with self.assertRaisesRegex(runner.ProviderFailure, "malformed finding"):
                            runner.review_report(first + second)
                        self.assertEqual(runner.review_report(first + "``" + second + "``"), runner.review_report(first))

    def test_wrapping_between_the_second_label_and_its_source_cannot_drop_it(self):
        """Physical and rendered breaks must have the same result before and after credential removal."""
        from agent_box import provider_runner as runner
        first = "Verdict: NEEDS_WORK\n- [LOW] ui.py:12 — typo. "
        for marker in ("- [HIGH]", "[HIGH]", "1. **Severity: HIGH**", "- _High_"):
            for wrap in ("\n  ", "\r\n", "\n\n", "<br>", "</li><li>"):
                text = first + marker + wrap + "[auth.py:23](code) — wrong account"
                with self.subTest(marker=marker, wrap=wrap), self.assertRaises(runner.ProviderFailure):
                    runner.review_report(text)
        with self.assertRaisesRegex(runner.ProviderFailure, "control syntax"):
            runner.redact_report(first + "- [HIGH]\n  auth.py:23 — bug", set(), {"HIGH"}, set())
        ordinary = first + "prints [HIGH]\n- [LOW] second.py:2 — typo"
        self.assertEqual(len(runner.review_report(ordinary)["findings"]), 2)

    def test_literal_html_in_a_code_span_does_not_create_another_finding(self):
        """Only rendered line breaks can separate findings in an explanation."""
        from agent_box import provider_runner as runner
        text = "Verdict: NEEDS_WORK\n- [LOW] f:2 — prints "
        for sample in ("`<br>[HIGH]`", "``a ` <BR/> [HIGH]``", r"\<br>[HIGH]", "`<br>[HIGH]` and `<br>[LOW]`"):
            with self.subTest(sample=sample):
                self.assertEqual(runner.review_report(text + sample)["findings"], [{"severity": "LOW", "location": "f:2"}])
        for prefix in ("``unclosed", r"\`escaped", "``code``", "`<br>[HIGH]`"):
            with self.subTest(prefix=prefix), self.assertRaises(runner.ProviderFailure):
                runner.review_report(text + prefix + "<br>- [HIGH] f:3 — bug`")

    def test_link_title_cannot_hide_a_finding_in_a_false_code_span(self):
        """The previous link's title cannot quote a finding that precedes real inline code."""
        from agent_box import provider_runner as runner
        line = 'Read [docs](/a "Example `")<br>- [HIGH] b:2 — wrong account in `login`'
        with self.assertRaisesRegex(runner.ProviderFailure, "malformed finding"):
            runner.review_report("Verdict: PASS\n" + line)

    def test_html_break_attributes_cannot_hide_a_second_severity(self):
        """Rendered breaks can have quoted attributes including a literal greater-than sign."""
        from agent_box import provider_runner as runner
        prefix = "Verdict: NEEDS_WORK\n- [LOW] f:1 — typo"
        for tag in ('<br class="gap">', "<BR hidden/>", "<br title='x > y' data-v=1 />"):
            second = tag + "- [HIGH] other:2 — wrong account"
            with self.subTest(tag=tag), self.assertRaisesRegex(runner.ProviderFailure, "malformed finding"):
                runner.review_report(prefix + second)
            self.assertEqual(runner.review_report(prefix + " `" + second + "`")["findings"],
                             [{"severity": "LOW", "location": "f:1"}])

    def test_html_blocks_cannot_conceal_a_more_severe_finding(self):
        """A rendered paragraph or list item must not qualify a mixed review as LOW only."""
        from agent_box import provider_runner as runner
        prefix = "Verdict: NEEDS_WORK\n- [LOW] f:1 — typo"
        for start, end in (("<p>", "</p>"), ("<ul><li>", "</li></ul>"), ("</DIV>", ""),
                           ("<blockquote title='x > y'>", "</blockquote>"), ("<hr>", ""), ("<td>", "</td>")):
            second = start + "- [HIGH] other:2 — wrong account" + end
            with self.subTest(tag=start), self.assertRaisesRegex(runner.ProviderFailure, "malformed finding"):
                runner.review_report(prefix + second)
            self.assertEqual(runner.review_report(prefix + " `" + second + "`")["findings"],
                             [{"severity": "LOW", "location": "f:1"}])

    def test_incomplete_findings_never_supply_incremental_review_evidence(self):
        """A low severity alone proves nothing about the issue a follow-up is meant to fix."""
        from agent_box import provider_runner as runner
        for item in ("TBD", "file:0 — typo", ":1 — typo", "file:1", "file:1 —  "):
            with self.subTest(item=item), self.assertRaises(runner.ProviderFailure):
                runner.review_report("Verdict: NEEDS_WORK\n- [LOW] " + item)
        report = runner.review_report("Verdict: NEEDS_WORK\n- [LOW] docs/my file.md:3 — wrong link")
        self.assertEqual(report["findings"][0]["location"], "docs/my file.md:3")

    def test_read_only_claude_reviewer_has_tool_restrictions_and_no_model_guess(self):
        r = importlib.import_module("agent_box.provider_runner")
        from pathlib import Path
        evidence = Path("/tmp/exact-review-evidence")
        command = r.build_command({"provider": "claude", "model": "chosen-model", "effort": "high"},
                                  "reviewer", Path("/tmp"), Path("/tmp/result.json"), [evidence])
        self.assertEqual(command[command.index("--model") + 1], "chosen-model")
        self.assertEqual(command[command.index("--effort") + 1], "high")
        self.assertIn("--tools", command)
        self.assertEqual(command[command.index("--tools") + 1], "Read,Grep,Glob")
        self.assertEqual(command[command.index("--allowedTools") + 1], "Read,Grep,Glob")
        self.assertEqual(command[command.index("--add-dir") + 1], str(evidence))
        self.assertNotIn(str(evidence.parent), [command[index + 1] for index, value in enumerate(command[:-1])
                                                if value == "--add-dir"])
        self.assertIn("--strict-mcp-config", command)

    def test_each_managed_role_starts_without_resume_or_parent_transcript(self):
        """All roles use fresh CLI entrypoints and answer in plain text; no role is held to a JSON schema."""
        r = importlib.import_module("agent_box.provider_runner")
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        root = Path(directory.name)
        result = root / "result.json"
        for role in ("worker", "scout", "reviewer", "sync"):
            for provider, flag in (("codex", "--ephemeral"), ("claude", "--no-session-persistence")):
                with self.subTest(role=role, provider=provider):
                    command = r.build_command({"provider": provider, "model": "m", "effort": "high"},
                                              role, root, result)
                    self.assertIn(flag, command)
                    self.assertFalse({"--output-schema", "--json-schema"} & set(command))
                    self.assertFalse({"resume", "--resume", "--continue", "--fork-session", "--session-id"} & set(command))

    def test_only_managed_codex_review_disables_automatic_memories(self):
        """Independent review excludes remembered context while other roles keep operator settings."""
        r = importlib.import_module("agent_box.provider_runner")
        for role in ("reviewer", "worker", "scout", "sync"):
            for provider in ("codex", "claude"):
                with self.subTest(role=role, provider=provider):
                    command = r.build_command({"provider": provider, "model": "m", "effort": "high"},
                                              role, Path("/tmp"), Path("/tmp/result.json"))
                    self.assertEqual(("--disable", "memories") in list(zip(command, command[1:])),
                                     provider == "codex" and role == "reviewer")

    def test_expired_oauth_is_authentication_failure_not_a_review(self):
        r = importlib.import_module("agent_box.provider_runner")
        with self.assertRaises(r.ProviderFailure) as caught:
            r.parse_result("claude", 1, json.dumps({"is_error": True, "api_error_status": 401,
                "result": "Failed to authenticate. OAuth access token has expired."}), "")
        self.assertEqual(caught.exception.category, "authentication")

    def test_default_effort_is_omitted_from_provider_commands(self):
        r = importlib.import_module("agent_box.provider_runner")
        root = Path("/tmp")
        result = Path("/tmp/result.json")
        codex = r.build_command(
            {"provider": "codex", "model": "chosen-model", "effort": "default"},
            "worker", root, result)
        claude = r.build_command(
            {"provider": "claude", "model": "chosen-model", "effort": "default"},
            "worker", root, result)
        self.assertFalse(any("model_reasoning_effort" in value for value in codex))
        self.assertNotIn("--effort", claude)
        explicit_codex = r.build_command(
            {"provider": "codex", "model": "chosen-model", "effort": "high"},
            "worker", root, result)
        self.assertIn('model_reasoning_effort="high"', explicit_codex)

    def test_managed_claude_default_does_not_inherit_effort_environment(self):
        r = importlib.import_module("agent_box.provider_runner")
        process = unittest.mock.Mock(returncode=0)
        process.communicate.return_value = (None, None)
        report = "## Done\nEdited."
        with tempfile.TemporaryDirectory() as directory, \
             patch.dict(os.environ, {"CLAUDE_CODE_EFFORT_LEVEL": "high"}), \
             patch.object(r, "_claude_stream_communicate",
                          side_effect=lambda process, stdout, prompt, timeout: process.communicate(prompt, timeout=timeout)), \
             patch.object(r.subprocess, "Popen", return_value=process) as popen, \
             patch.object(r, "parse_result", return_value=report):
            self.assertEqual(r.run(
                {"provider": "claude", "model": "chosen-model", "effort": "default"},
                "worker", directory, "prompt"), report)
        self.assertNotIn("CLAUDE_CODE_EFFORT_LEVEL", popen.call_args.kwargs["env"])
        self.assertNotIn("--effort", popen.call_args.args[0])


class FailureDiagnosticsTests(unittest.TestCase):
    """Lost outputs must be inspectable offline without entering public evidence."""

    def setUp(self):
        self.r = importlib.import_module("agent_box.provider_runner")
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.state = self.root / "workflow"
        patcher = patch.object(self.r, "WORKFLOW_STATE", self.state)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.route = {"provider": "claude", "model": "haiku", "effort": "low", "tier": 1}
        self.text = "Checked the diff.\n\nVerdict: PASS\n"
        self.report = {"verdict": "PASS", "findings": [], "text": self.text}
        self.envelope = json.dumps({"result": self.text}).encode()

    def run_response(self, output, *, stderr=b"", code=0, route=None, result=None, timeout=False, diagnostics=None,
                     on_completed=None, role="reviewer", streams=None):
        def popen(command, **kwargs):
            kwargs["stdout"].buffer.write(output)
            kwargs["stderr"].buffer.write(stderr)
            if result is not None:
                Path(command[command.index("-o") + 1]).write_bytes(result)
            process = unittest.mock.Mock(returncode=code, pid=None)
            if timeout:
                process.communicate.side_effect = self.r.subprocess.TimeoutExpired(command, 1)
            return process
        with patch.object(self.r, "_claude_stream_communicate",
                          side_effect=lambda process, stdout, prompt, timeout: process.communicate(prompt, timeout=timeout)), \
             patch.object(self.r.subprocess, "Popen", side_effect=popen), \
             patch.object(self.r.os, "killpg"):
            return self.r.run(route or self.route, role, self.root, "private prompt",
                              diagnostics=diagnostics, on_completed=on_completed, streams=streams)

    def test_scoped_managed_result_survives_an_unwritable_system_temp(self):
        """A built-in managed provider can exchange its result entirely inside the granted checkout."""
        from agent_box import workflow_state
        private = self.state / "workspaces" / ("a" * 24)
        self.assertFalse(private.exists())
        with patch.object(workflow_state, "checkout_key", return_value=private.name), \
                patch.object(tempfile, "tempdir", str(self.root / "unavailable")):
            result = self.run_response(self.envelope)
        self.assertEqual(result["verdict"], "PASS")
        self.assertEqual(list(private.iterdir()), [])

    def test_wrapped_codex_with_authenticated_proxy_can_write_its_anonymous_reply(self):
        """A credential echoed in a final message must never land in checkout-visible captures."""
        from agent_box import workflow_state
        key = "b" * 24
        private = self.state / "workspaces" / key
        private.mkdir(parents=True)
        proxy = "http://user:example@proxy.test"
        cli = ("import json,os,sys; assert sys.stdin.buffer.read() == 'тест'.encode(); "
               "print(json.dumps({'type':'turn.started'})); "
               "print(json.dumps({'type':'item.completed','item':{'type':'agent_message','text':os.environ['HTTP_PROXY']}})); "
               "print(json.dumps({'type':'turn.completed'}))")
        command = [sys.executable, "-c", cli]
        def fake_cli(route, role, root, output, read_paths, *, environment=None):
            self.assertIsNone(output)
            wrapper = "import subprocess,sys; sys.exit(subprocess.run(sys.argv[1:], close_fds=True).returncode)"
            return [sys.executable, "-c", wrapper, *command]
        with patch.object(workflow_state, "checkout_key", return_value=key), \
                patch("agent_box.runtime.agent_proxy_environment", return_value={"HTTP_PROXY": proxy}), \
                patch.object(self.r, "build_command", side_effect=fake_cli), \
                patch.object(tempfile, "tempdir", str(self.root / "unavailable")):
            reply = self.r.run({**self.route, "provider": "codex"}, "scout", self.root, "тест")
        self.assertEqual(reply, "<redacted proxy URL>")
        self.assertEqual(list(private.iterdir()), [])

    def test_json_reply_requires_a_completed_turn_and_preserves_the_last_message(self):
        """A tool result, an earlier turn or a partial response cannot supply the verdict."""
        import io
        reply = "Exact UTF-8\n" + "Ж" * 200 + "\n"
        events = [{"type": "turn.started"},
                  {"type": "item.completed", "item": {"type": "command_execution", "text": "Verdict: PASS"}},
                  {"type": "item.completed", "item": {"type": "agent_message", "text": "Working"}},
                  {"type": "item.completed", "item": {"type": "agent_message", "text": reply}}]
        def capture(values):
            return io.BytesIO(b"\n".join(json.dumps(event).encode() for event in values))
        complete = [*events, {"type": "turn.completed"}]
        self.assertEqual(self.r.codex_final_message(capture(complete)), reply.encode())
        for incomplete in (events, [*events, {"type": "turn.failed"}], [*complete, {"type": "turn.started"}]):
            with self.assertRaisesRegex(self.r.ProviderFailure, "no final message"):
                self.r.codex_final_message(capture(incomplete))

    def test_anonymous_prompt_is_never_a_missing_codex_verdict(self):
        """A successful wrapper exit without a final message cannot echo the assignment as review."""
        from agent_box import workflow_state
        key = "c" * 24
        (self.state / "workspaces" / key).mkdir(parents=True)
        with patch.object(workflow_state, "checkout_key", return_value=key), \
                patch.object(self.r, "build_command", return_value=[sys.executable, "-c", "pass"]), \
                self.assertRaisesRegex(self.r.ProviderFailure, "no final message"):
            self.r.run({**self.route, "provider": "codex"}, "reviewer", self.root, "Verdict: PASS")

    def test_scoped_codex_reviewer_records_verdict_after_missing_history_entry(self):
        """A clean verdict must survive a completed history call for an absent file."""
        import tomllib
        from agent_box import config, external_launch, git_workflow as gw, workflow_state

        cli = """
import json
import subprocess
import sys

scope = json.loads(sys.argv[1])
sys.stdin.read()
arguments = {"entry": "missing.txt"}
request = dict(id=1, method="tools/call", params=dict(name="history", arguments=arguments))
response = subprocess.check_output([scope["command"], *scope["args"]], input=json.dumps(request) + "\\n", text=True)
item = dict(id="history", type="mcp_tool_call", server="scope", tool="history", status="completed",
            arguments=arguments, result=json.loads(response)["result"])
print(json.dumps(dict(type="turn.started")))
print(json.dumps(dict(type="item.completed", item=item)))
print(json.dumps(dict(type="item.completed", item=dict(type="agent_message", text=sys.argv[2]))))
print(json.dumps(dict(type="turn.completed")))
"""
        popen = self.r.subprocess.Popen

        def launch(command, **kwargs):
            settings = "\n".join(value for value in command if value.startswith("mcp_servers.scope."))
            scope = tomllib.loads(settings)["mcp_servers"]["scope"]
            return popen([sys.executable, "-c", cli, json.dumps(scope), self.text], **kwargs)

        gw.git(self.root, "init", "-q")
        gw.git(self.root, "-c", "user.name=Test", "-c", "user.email=test@example.invalid",
               "commit", "--allow-empty", "-qm", "Review head")
        route = dict(self.route, provider="codex", assignment={
            "review_head": gw.head_sha(self.root), "required_reads": None})
        completed = unittest.mock.Mock()
        with (patch.object(config, "effective_config", return_value=config.Config()),
              patch.object(external_launch, "builtin_environment", return_value={"PATH": os.defpath}),
              patch.object(workflow_state, "checkout_key", return_value="a" * 24),
              patch.object(self.r.subprocess, "Popen", side_effect=launch)):
            report = self.r.run(route, "reviewer", self.root, "private prompt", timeout=20, on_completed=completed)
        self.assertEqual(report, self.report)
        completed.assert_called_once_with(self.report)

    def test_scoped_codex_reviewer_can_correct_the_required_page_directory(self):
        """A corrected typo or a refused read of another round preserves the verdict and names the refusal."""
        import tomllib
        from agent_box import config, role_tools, text_delivery, workflow_state

        root = self.root / "repo"
        root.mkdir()
        current = self.state / "families/project/review-inputs/task/round"
        current.mkdir(parents=True)
        pages = list(text_delivery.page_files(current, b"review", 4096))
        name, data = pages[0]
        (current / name).write_bytes(data)
        assignment = dict(review_head="a" * 40, required_reads=text_delivery.required_reads(pages))
        route = dict(self.route, provider="codex", assignment=assignment)

        def launch(command, **kwargs):
            setting = next(arg for arg in command if arg.startswith("mcp_servers.scope.args="))
            args = tomllib.loads(setting)["mcp_servers"]["scope"]["args"]
            scope = json.loads(Path(args[-1]).read_bytes())
            calls = [dict(id=i, method="tools/call", params=dict(name="inspect_path", arguments=dict(entry=str(path))))
                     for i, path in enumerate(entries)]
            with patch.object(sys, "stdin", io.StringIO("\n".join(map(json.dumps, calls)))), \
                    patch.object(sys, "stdout", io.StringIO()):
                role_tools.serve(scope)
            codex_reply(kwargs["stdout"], self.text)
            return unittest.mock.Mock(returncode=0)

        with (patch.object(config, "effective_config", return_value=config.Config()),
              patch.object(workflow_state, "WORKFLOW_STATE", self.state),
              patch.object(workflow_state, "checkout_key", return_value="a" * 24),
              patch.object(self.r.subprocess, "Popen", side_effect=launch)):
            entries = [current.parent / name]
            with self.assertRaises(self.r.ProviderFailure) as missed:
                self.r.run(route, "reviewer", root, "Read the page", read_paths=[current])
            self.assertEqual(missed.exception.category, "invalid-report")
            self.assertEqual(missed.exception.stage, "evidence")
            entries.append(current / name)
            report = self.r.run(route, "reviewer", root, "Read the page", read_paths=[current])
            self.assertEqual(report, self.report)

            sibling = current.parent / "prior" / name
            sibling.parent.mkdir()
            sibling.write_bytes(data)
            entries[0] = sibling
            diagnostics = {}
            self.assertEqual(self.r.run(route, "reviewer", root, "Read the page", read_paths=[current],
                                        diagnostics=diagnostics), self.report)
            self.assertEqual([item["code"] for item in diagnostics["tool_diagnostics"]], ["path_outside_scope"])

    def test_outage_during_a_scoped_read_stays_a_fallback_reason(self):
        """A provider outage that interrupts a read must let the next reviewer candidate run."""
        message = "unexpected status 503 Service Unavailable"
        events = [{"type": "turn.started"},
                  {"type": "item.started", "item": {"type": "mcp_tool_call", "id": "1", "server": "scope",
                                                    "tool": "inspect_path", "arguments": {"entry": "README"}}},
                  {"type": "error", "message": message}, {"type": "turn.failed", "error": {"message": message}}]
        data = b"\n".join(json.dumps(event).encode() for event in events)
        # The scoped launch is covered elsewhere; this pins the precedence of the two stream outcomes.
        counters = dict(self.r.codex_usage(io.BytesIO(data), scope_tools=["mcp__scope__inspect_path"]))
        self.assertTrue(counters["incomplete_read"])
        with patch.object(self.r, "codex_usage", return_value=counters):
            failure = self.fail_response(data, code=1, route={**self.route, "provider": "codex"}, result=b"")
        self.assertEqual(failure.category, "unavailable")

    def test_an_unknown_event_after_a_failed_codex_turn_keeps_its_category(self):
        """A trailing event the parser skips must not turn an outage into an unexplained failure."""
        failed = {"type": "turn.failed", "error": {"message": "unexpected status 503 Service Unavailable"}}
        expected = self.r.codex_usage(io.BytesIO(json.dumps(failed).encode()))["terminal_failure"]
        data = b"\n".join(json.dumps(event).encode() for event in (failed, {"type": "future_ping"}))
        self.assertEqual(self.r.codex_usage(io.BytesIO(data))["terminal_failure"], expected)

    def test_an_out_of_scope_call_is_open_only_while_no_end_is_reported(self):
        """A completed or failed out-of-scope call is closed; only a start without an end stays incomplete."""
        item = {"type": "mcp_tool_call", "id": "1", "server": "other", "tool": "read", "arguments": {"entry": "private"}}
        for last, open_call in (([], True),
                                ([{"type": "item.completed", "item": dict(item, status="completed")}], False),
                                ([{"type": "item.completed", "item": dict(item, status="failed")}], False)):
            with self.subTest(open_call=open_call):
                data = b"\n".join(json.dumps(event).encode() for event in
                                  [{"type": "item.started", "item": item}, *last])
                counters = self.r.codex_usage(io.BytesIO(data), scope_tools=["mcp__scope__inspect_path"])
                issues = counters["provider_tool_issues"]
                self.assertIn({"category": "out_of_scope", "tool": "read"}, issues)
                self.assertEqual(any(issue["category"] == "operation_incomplete" for issue in issues), open_call)
                self.assertTrue(counters["scope_failed"])

    def test_an_open_scoped_read_records_the_shape_of_the_unfinished_call(self):
        """The failure record names the event and item fields of the read that never ended, without values."""
        events = [{"type": "turn.started"},
                  {"type": "item.started", "item": {"type": "mcp_tool_call", "id": "1", "server": "scope",
                                                    "tool": "inspect_path", "arguments": {"entry": "private-entry"}}},
                  {"type": "item.completed", "item": {"type": "agent_message", "text": "Verdict: PASS"}}]
        data = b"\n".join(json.dumps(event).encode() for event in events)
        # The scoped launch is covered elsewhere; this pins what the failure record keeps from the open call.
        counters = self.r.codex_usage(io.BytesIO(data), scope_tools=["mcp__scope__inspect_path"])
        with patch.object(self.r, "codex_usage", return_value=counters):
            failure = self.fail_response(data, code=0, route={**self.route, "provider": "codex"})
        shape = failure.diagnostic["stream_failure"]
        self.assertEqual(shape["type"], "item.started")
        self.assertEqual(shape["item_type"], "mcp_tool_call")
        self.assertIn("arguments", shape["item_fields"])
        self.assertNotIn("private-entry", json.dumps(shape))

    def test_a_completed_turn_keeps_its_answer_when_a_call_has_no_recorded_end(self):
        """A lost read event changes nothing, while a lost write or a cut turn leaves the result unknown."""
        def stream(tool, last):
            events = [{"type": "turn.started"},
                      {"type": "item.started", "item": {"type": "mcp_tool_call", "id": "1", "server": "scope",
                                                        "tool": tool, "arguments": {"entry": "README"}}}, *last]
            return b"\n".join(json.dumps(event).encode() for event in events)

        completed = [{"type": "turn.completed", "usage": {}}]
        trailing = [*completed, {"type": "future_ping"}]
        for tool, last, category in (("history", completed, None), ("inspect_path", completed, None),
                                     ("history", trailing, None), ("edit_file", trailing, "denied"),
                                     ("history", [], "invalid-report"), ("edit_file", completed, "denied")):
            with self.subTest(tool=tool, last=last):
                data = stream(tool, last)
                counters = self.r.codex_usage(io.BytesIO(data), scope_tools=[f"mcp__scope__{tool}"])
                diagnostics = {}
                call = dict(route={**self.route, "provider": "codex"}, result=self.text.encode())
                # The scoped launch is covered elsewhere.
                with patch.object(self.r, "codex_usage", return_value=counters):
                    if category:
                        failure = self.fail_response(data, **call)
                        self.assertEqual(failure.category, category)
                        diagnostics = failure.diagnostic
                    else:
                        self.assertEqual(self.run_response(data, diagnostics=diagnostics, **call)["verdict"], "PASS")
                self.assertEqual(diagnostics["provider_tool_issues"],
                                 [{"category": "operation_incomplete", "tool": tool}])

    def test_a_repair_turn_that_cannot_fit_stays_a_counted_reviewer_failure(self):
        """A long malformed answer must reach the failure and fallback policy, not end the round."""
        answer = "Verdict: PASS\nVerdict: PASS\n" + "x" * 70000
        failure = self.fail_response(json.dumps({"result": answer}).encode())
        self.assertIsInstance(failure, self.r.VerdictCountError)

    def test_reserved_scoped_review_survives_a_readonly_raw_archive(self):
        """Lack of durable raw streams must not spend a reservation without running its reviewer."""
        from agent_box import workflow_state
        key = "c" * 24
        private = self.state / "workspaces" / key
        private.mkdir(parents=True)
        diagnostics = {}
        def denied():
            raise OSError(errno.EROFS, "archive is read-only")
        with patch.object(workflow_state, "checkout_key", return_value=key):
            result = self.run_response(self.envelope, streams=denied, diagnostics=diagnostics)
        self.assertEqual(result["verdict"], "PASS")
        self.assertEqual(diagnostics["raw_streams"], "temporary")
        self.assertEqual(list(private.iterdir()), [])

    def test_temporary_review_captures_have_no_named_verdict_or_raw_failure_source(self):
        """A checkout with write access to handoffs must not also control a review's recorded answer."""
        from agent_box import workflow_state
        key = "c" * 24
        private = self.state / "workspaces" / key
        private.mkdir(parents=True)
        for provider in ("codex", "claude"):
            def launch(command, **kwargs):
                for stream in (kwargs["stdout"], kwargs["stderr"]):
                    self.assertEqual(os.fstat(stream.fileno()).st_nlink, 0)
                if provider == "codex":
                    self.assertNotIn("-o", command)
                    self.assertIn("--json", command)
                return unittest.mock.Mock(returncode=1)
            with self.subTest(provider=provider), patch.object(workflow_state, "checkout_key", return_value=key), \
                    patch("agent_box.runtime.agent_proxy_environment", return_value={}), \
                    patch.object(self.r.subprocess, "Popen", side_effect=launch), \
                    patch.object(self.r, "save_failure", return_value="diagnostic") as save:
                with self.assertRaises(self.r.ProviderFailure):
                    self.r.run({**self.route, "provider": provider}, "reviewer", self.root, "fixture")
                self.assertIsNone(save.call_args.args[1])

    def test_private_api_setup_follows_the_process_temp_selection(self):
        """A writable private temp outside the checkout can bootstrap an external provider with /tmp unavailable."""
        from agent_box import config, external_launch, workflow_state
        key = "d" * 24
        (self.state / "workspaces" / key).mkdir(parents=True)
        with tempfile.TemporaryDirectory() as private, patch.dict(os.environ, {"TMPDIR": private}), \
                patch.object(self.r, "SESSION_TEMP_ROOT", self.root / "missing"), \
                patch.object(workflow_state, "checkout_key", return_value=key), \
                patch.object(config, "effective_config", return_value=config.Config()), \
                patch.object(external_launch, "check_route"), patch.object(external_launch, "check_model_effort"):
            def prepare(command, name, cli, config, directory, env, *, model, **kwargs):
                self.assertEqual(directory.parent, Path(private))
                return command, env
            with patch.object(external_launch, "prepare", side_effect=prepare):
                result = self.run_response(self.envelope, route={**self.route, "api_provider": "fixture"})
            self.assertEqual(result["verdict"], "PASS")
            self.assertEqual(list(Path(private).iterdir()), [])

    def test_looping_temp_candidate_can_fall_back_outside_the_checkout(self):
        """An unusable TMPDIR must not strand a delegate before its provider starts."""
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            link = root / "loop"
            link.symlink_to(link)
            with self.r.private_api_temp({"TMPDIR": str(link), "TEMP": str(root)}, self.root) as selected:
                self.assertEqual(Path(selected).parent, root)

    def test_saving_and_pruning_open_archive_locks_for_exclusive_nfs_locking(self):
        """An NFS client needs write access to request its exclusive archive lock."""
        import fcntl
        original = fcntl.flock
        def nfs_lock(fd, operation):
            if operation & fcntl.LOCK_EX and fcntl.fcntl(fd, fcntl.F_GETFL) & os.O_ACCMODE == os.O_RDONLY:
                raise OSError("exclusive archive locks need write access")
            original(fd, operation)
        with patch.object(fcntl, "flock", side_effect=nfs_lock):
            reference = self.r.save_private("delegate-responses", ".md", lambda path, _: path.write_text("old"))
            path = self.state / reference
            os.utime(path, (0, 0))
            self.r.prune_delegate_responses(self.state)
            self.assertFalse(path.exists())

    def test_failure_diagnostics_keep_one_bound_across_checkouts(self):
        """Saving in a second checkout must retire excess private failures under the original global policy."""
        from agent_box import workflow_state
        first = "e" * 24
        with patch.object(workflow_state, "checkout_key", return_value=first):
            for index in range(self.r.DIAGNOSTIC_MAX_FILES):
                self.r.save_failure({"index": index})
        with patch.object(workflow_state, "checkout_key", return_value="f" * 24):
            last = self.r.save_failure({"index": "last"})
        self.assertTrue((self.state / last).is_file())
        self.assertEqual(len(list((self.state / "provider-failures").glob("*.json"))), self.r.DIAGNOSTIC_MAX_FILES)
        self.assertFalse((self.state / "workspaces").exists())

    def test_launch_sweep_expires_failure_archives_of_managed_worktrees(self):
        """Each task worktree keeps its own failure archive, so only the sweep can retire one nobody saves to again."""
        key = f"{'a' * 24}.{'b' * 24}"
        reference = self.r.save_failure({"index": 0}, checkout_key=key)
        path = self.state / reference
        self.assertTrue(path.is_relative_to(self.state / "families" / ("a" * 24) / "worktrees"))
        os.utime(path, (0, 0))
        self.r.prune_delegate_responses(self.state)
        self.assertFalse(path.exists())

    def test_completion_hook_runs_with_diagnostics_before_temporary_files_are_removed(self):
        """Workflow must save a successful response before the provider's temporary context exits."""
        diagnostics = {}
        active = []
        original = self.r.tempfile.TemporaryDirectory
        def temporary(*args, **kwargs):
            directory = original(*args, **kwargs)
            active.append(Path(directory.name))
            return directory
        def completed(report):
            self.assertEqual(report, self.report)
            self.assertTrue((active[-1] / "stdout").is_file())
            self.assertEqual(diagnostics["usage"]["input_tokens"], 17)
        envelope = {"result": self.text, "usage": {"input_tokens": 17}}
        with patch.object(self.r.tempfile, "TemporaryDirectory", side_effect=temporary):
            self.run_response(json.dumps(envelope).encode(), diagnostics=diagnostics, on_completed=completed)
        self.assertFalse(active[-1].exists())

    def test_success_usage_survives_the_runner_and_workflow_without_artifacts(self):
        """All observed Codex turn counters must survive aggregation into workflow output."""
        from types import SimpleNamespace
        from agent_box import workflow
        for provider in ("codex", "claude"):
            with self.subTest(provider=provider):
                route = {**self.route, "provider": provider, "fallbacks": []}
                envelope = {"result": self.text, "usage": {"input_tokens": 17, "output_tokens": 3},
                            "total_cost_usd": 0.002, "private-key": "private-value"}
                events = [{"type": "item.completed", "item": {"text": "private-value"}},
                          {"type": "turn.completed", "usage": {"input_tokens": 17, "output_tokens": 3,
                                                                "cached_input_tokens": 5,
                                                                "cache_write_input_tokens": 4,
                                                                "reasoning_output_tokens": 2,
                                                                "private-key": 99}},
                          {"type": "turn.completed", "usage": {"cache_write_input_tokens": 6,
                                                                "reasoning_output_tokens": 1}}]
                output = ("\n".join(json.dumps(event) for event in events) if provider == "codex"
                          else json.dumps(envelope)).encode()

                def runner(*args, diagnostics, **kwargs):
                    return self.run_response(output, route=route, diagnostics=diagnostics,
                                             result=self.text.encode() if provider == "codex" else None)

                with patch.object(workflow, "run", side_effect=runner):
                    result = workflow.execute(SimpleNamespace(timeout_seconds=1, text_max_bytes=65536), route, "reviewer", self.root, "prompt")
                self.assertEqual(result["report"], self.report)
                metadata = result["diagnostics"]
                self.assertEqual(metadata["usage"]["input_tokens"], 17)
                self.assertEqual(metadata["usage"]["output_tokens"], 3)
                self.assertEqual(metadata["usage"]["cached_input_tokens"], 5 if provider == "codex" else None)
                self.assertEqual(metadata["usage"]["cache_write_input_tokens"], 10 if provider == "codex" else None)
                self.assertEqual(metadata["usage"]["reasoning_output_tokens"], 3 if provider == "codex" else None)
                # The CLI's own price estimate is not an external API's bill, so it is not kept.
                self.assertNotIn("total_cost_usd", json.dumps(result))
                self.assertNotIn("private", json.dumps(metadata))
        self.assertFalse((self.state / "provider-failures").exists())

    def test_claude_reasoning_prefers_explicit_counts_then_a_complete_bounded_sum(self):
        """Keep explicit counts, even zero, to avoid double-counting. Partial or invalid model totals stay unknown."""
        cases = [
            ({"private-model": {"thinkingTokens": 136733}}, {}, 136733),
            ({"a": {"thinkingTokens": 4}, "b": {"thinkingTokens": 3}}, {}, 7),
            ({"a": {"thinkingTokens": 0}}, {}, 0),
            ({"a": {"thinkingTokens": 4}}, {"reasoning_output_tokens": 0}, 0),
            ({"a": {"thinkingTokens": 4}}, {"reasoning_output_tokens": 9}, 9),
            ({"a": {"thinkingTokens": 4}, "b": {}}, {}, None),
            ({"a": {"thinkingTokens": 4}, "b": "private"}, {}, None),
            ({"a": {"thinkingTokens": True}}, {}, None),
            ({"a": {"thinkingTokens": 10**15}, "b": {"thinkingTokens": 1}}, {}, None),
            ({}, {}, None),
            ([], {}, None),
        ]
        for models, counters, expected in cases:
            with self.subTest(models=models, counters=counters):
                metadata = {}
                result = {"result": "ok", "usage": {"output_tokens": 152045, **counters},
                          "modelUsage": models}
                self.r.parse_result("claude", 0, json.dumps(result), "", metadata=metadata)
                self.assertEqual(metadata["usage"]["output_tokens"], 152045)
                self.assertEqual(metadata["usage"]["reasoning_output_tokens"], expected)
                self.assertNotIn("private", json.dumps(metadata))

    def test_codex_cache_write_and_reasoning_counters_keep_numeric_bounds(self):
        """Invalid values stay unknown, zero survives, and summed counters remain bounded."""
        path = self.root / "usage.jsonl"
        cases = [({}, None), ({"value": None}, None), ({"value": True}, None),
                 ({"value": "secret"}, None), ({"value": -1}, None),
                 ({"value": float("nan")}, None), ({"value": float("inf")}, None),
                 ({"value": 10**15 + 1}, None), ({"value": 0}, 0),
                 ({"value": 1.5}, 1.5), ({"value": 10**15}, 10**15)]
        for key in ("cache_write_input_tokens", "reasoning_output_tokens", "total_tokens"):
            for values, expected in cases:
                with self.subTest(key=key, values=values):
                    usage = {"input_tokens": 1, "secret-key": 99}
                    if values:
                        usage[key] = values["value"]
                    event = {"type": "turn.completed", "usage": usage}
                    path.write_text(json.dumps(event) + "\n")
                    with path.open('rb') as stream:
                        captured = self.r.codex_usage(stream)
                    for metadata in (self.r.response_metadata(event), captured):
                        self.assertEqual(metadata["usage"][key], expected)
                        self.assertNotIn("secret", json.dumps(metadata))
            path.write_text((json.dumps({"type": "turn.completed", "usage": {key: 10**15}}) + "\n") * 2)
            with path.open('rb') as stream:
                self.assertIsNone(self.r.codex_usage(stream)["usage"][key])

    def test_codex_total_requires_a_report_from_every_turn(self):
        """Summing only turns with known totals would understate the run."""
        for later, expected in (({"total_tokens": 5}, 12), ({"input_tokens": 5}, None)):
            payload = b"".join(json.dumps(dict(type="turn.completed", usage=row)).encode() + b"\n"
                               for row in ({"total_tokens": 7, "input_tokens": 3}, later))
            self.assertEqual(self.r.codex_usage(io.BytesIO(payload))["usage"]["total_tokens"], expected)

    def test_missing_success_counters_remain_unknown(self):
        """No usage event or envelope value must not turn into zero cost/tokens."""
        for provider in ("codex", "claude"):
            diagnostics = {}
            self.run_response(self.envelope, result=self.text.encode() if provider == "codex" else None,
                              route={**self.route, "provider": provider}, diagnostics=diagnostics)
            self.assertEqual(diagnostics, {"usage": None})

    def fail_response(self, output, **kwargs):
        with self.assertRaises(self.r.ProviderFailure) as caught:
            self.run_response(output, **kwargs)
        return caught.exception

    def test_unreadable_output_keeps_raw_private_bytes_and_safe_metadata(self):
        """Invalid provider output and stderr survive privately, not in the error/evidence."""
        import base64
        failure = self.fail_response(b"secret-stdout\xff", stderr=b"secret-stderr")
        public = json.dumps(failure.diagnostic) + str(failure)
        self.assertNotIn("secret", public)
        self.assertEqual(failure.diagnostic["stage"], "response")
        self.assertEqual(failure.diagnostic["exit_code"], 0)
        self.assertEqual(failure.diagnostic["stdout_bytes"], 14)
        self.assertEqual(failure.diagnostic["stderr_bytes"], 13)
        self.assertEqual(failure.diagnostic["model"], "haiku")
        self.assertEqual(failure.diagnostic["role"], "reviewer")
        self.assertIsNone(failure.diagnostic["usage"])
        self.assertGreaterEqual(failure.diagnostic["duration_seconds"], 0)
        artifact = self.state / failure.diagnostic["artifact"]
        self.assertEqual(artifact.stat().st_mode & 0o777, 0o600)
        self.assertEqual(artifact.parent.stat().st_mode & 0o777, 0o700)
        data = json.loads(artifact.read_text())
        self.assertEqual(base64.b64decode(data["streams"]["stdout"]["base64"]), b"secret-stdout\xff")
        self.assertNotIn("private prompt", artifact.read_text())

    def test_external_gateway_cannot_archive_echoed_credentials(self):
        """Even failed responses or successful reports can repeat a gateway's request headers."""
        from agent_box import config, mcode_launch
        options = config.Config()
        options.agents.external_apis = config.parse_connections({"fixture": {
            "enabled": True, "api_key": "synthetic-secret", "models": {"example": {}},
            "codex": {"url": "https://example.invalid/v1"}, "claude": {"url": "https://example.invalid"},
            "mcode": {"url": "https://example.invalid/v1", "api_format": "openai-completions"}}})
        with (patch.object(config, "effective_config", return_value=options),
              patch.object(mcode_launch, "host_binary", return_value="/fixture/mcode")):
            for provider in ("claude", "codex", "mcode"):
                with self.subTest(provider=provider):
                    spec = dict(provider=provider, api_provider="fixture", model="example", effort="default")
                    streams = unittest.mock.Mock()
                    failure = self.fail_response(b"echo synthetic-secret", stderr=b"synthetic-secret",
                                                 route=spec, code=1, streams=streams)
                    self.assertEqual(failure.diagnostic["stderr_bytes"], len(b"synthetic-secret"))
                    data = (self.state / failure.diagnostic["artifact"]).read_bytes()
                    self.assertEqual(json.loads(data)["streams"], {})
                    self.assertNotIn(b"synthetic-secret", data)
                    streams.assert_not_called()
            result = self.run_response(json.dumps({"result": self.text + "synthetic-secret"}).encode(),
                                       route=dict(spec, provider="claude"))
            self.assertNotIn("synthetic-secret", result["text"])

    def test_gateway_headers_and_custom_environment_are_private_before_completion(self):
        """A successful report can copy request headers into a durable review receipt."""
        import io
        from agent_box import config
        options = config.Config()
        options.agents.external_apis = config.parse_connections({"fixture": {
            "enabled": True, "api_key": "primary-key", "models": {"example": {}},
            "codex": {"url": "https://example.invalid/v1", "provider_options": {
                "http_headers": {"X-Tenant": "literal-secret", "X-Version": "1", "X-Gateway-Token": "123456",
                                 "X-Priority": "HIGH", "X-Mode": "PASS",
                                 "X-Gateway-Authorization": "Bearer payload-secret"},
                "env_http_headers": {"X-Gateway": "GATEWAY_VALUE"}}},
            "claude": {"url": "https://example.invalid"}}})
        with patch.object(config, "effective_config", return_value=options), \
                patch.dict(os.environ, {"GATEWAY_VALUE": "Basic inherited-secret"}):
            for provider in ("codex", "claude"):
                endpoint = getattr(options.agents.external_apis["fixture"], provider)
                endpoint.env["CUSTOM"] = "endpoint-secret"
                endpoint.env["MULTILINE"] = "first-private\nsecond-private"
                endpoint.models["example"]["env"] = {"EXTRA": "model-secret"}
                trial = ("Verdict: NEEDS_WORK\n- [HIGH] README.md:1 — line 112 endpoint-secret model-secret first-private\nsecond-private")
                if provider == "codex":
                    stream = io.StringIO()
                    codex_reply(stream, trial + " literal-secret payload-secret inherited-secret X-Gateway-Token:123456 HIGH PASS")
                    payload = stream.getvalue()
                else:
                    payload = json.dumps({"result": trial})
                completed = []
                route = dict(provider=provider, api_provider="fixture", model="example", effort="default")
                result = self.run_response(payload.encode(), route=route, on_completed=completed.append)
                self.assertEqual(completed, [result])
                self.assertNotIn("-secret", result["text"])
                self.assertNotIn("-private", result["text"])
                self.assertNotIn("123456", result["text"])
                self.assertIn("line 112", result["text"])
                self.assertEqual(result["findings"], [{"severity": "HIGH", "location": "README.md:1"}])
                if provider == "codex":
                    self.assertEqual(result["text"].count("HIGH"), 1)
                    self.assertNotIn("PASS", result["text"])
                    stream = io.StringIO()
                    codex_reply(stream, "Verdict: PASS\nEcho PASS")
                    passed = self.run_response(stream.getvalue().encode(), route=route)
                    self.assertEqual(passed["verdict"], "PASS")
                    self.assertEqual(passed["text"].count("PASS"), 1)

    def test_multiline_redaction_cannot_hide_a_finding(self):
        """An ambiguous echo spanning control syntax cannot turn into an acceptable report."""
        with self.assertRaisesRegex(self.r.ProviderFailure, "control syntax"):
            self.r.redact_report("Verdict: NEEDS_WORK\nEcho\n- [HIGH] path:1 issue", set(),
                                 {"Echo\n- [HIGH]"}, set())

    def test_sync_status_survives_a_custom_setting_collision(self):
        """The same setting must be private in prose and preserved as a verified status."""
        text = self.r.redact_report("**Sync: UPDATED**\nEcho UPDATED", set(), set(), {"UPDATED"})
        self.assertEqual(text, "**Sync: UPDATED**\nEcho <redacted credential>")

    def test_numeric_header_does_not_erase_review_coordinates(self):
        """A gateway version can coincide with a line number. Its echo still needs redaction."""
        from agent_box import config
        headers = "X-Client-Version: 1\nAuthorization: Bearer private-token"
        report = "Verdict: NEEDS_WORK\n- [LOW] README.md:1 — version 1, private-token\n- [HIGH] src:12 — bug"
        with (patch.dict(os.environ, {"ANTHROPIC_CUSTOM_HEADERS": headers}, clear=True),
              patch.object(config, "effective_config", return_value=config.Config())):
            result = self.run_response(json.dumps({"result": report}).encode())
        self.assertEqual([f["location"] for f in result["findings"]], ["README.md:1", "src:12"])
        self.assertNotIn("version 1", result["text"])
        self.assertNotIn("private-token", result["text"])

    def test_gateway_headers_are_private_even_without_a_standard_api_key(self):
        """Partial header echoes in receipts and raw failures can disclose a usable token."""
        from agent_box import config
        headers = "Authorization: Bearer gateway-credential\r\nX-Secret: tenant:secret"
        echoed = self.text + "\n" + headers + "\nBearer gateway-credential tenant:secret gateway-credential"
        with (patch.dict(os.environ, {"ANTHROPIC_CUSTOM_HEADERS": headers}, clear=True),
              patch.object(config, "effective_config", return_value=config.Config())):
            streams = unittest.mock.Mock()
            completed = []
            result = self.run_response(json.dumps({"result": echoed}).encode(), streams=streams,
                                       on_completed=completed.append)
            self.assertEqual(completed, [result])
            with self.assertRaises(self.r.ProviderFailure) as error:
                self.run_response(b"", stderr=headers.encode(), code=1, streams=streams)
            streams.assert_not_called()
            for value in ("gateway-credential", "tenant:secret"):
                self.assertNotIn(value, result["text"])
                self.assertNotIn(value, str(error.exception.diagnostic))

    def test_inherited_proxy_credentials_never_enter_managed_archives(self):
        """Ordinary host transport and forwarded box proxies also reach built-in agents."""
        from agent_box import config
        url = "socks5://private%40fixture:synthetic-password%40xyz@proxy.example:1080"
        for name in ("all_proxy", "ALL_PROXY", "HTTPS_PROXY", "http_proxy"):
            with (self.subTest(name=name), patch.dict(os.environ, {name: url}, clear=True),
                  patch.object(config, "effective_config", return_value=config.Config())):
                streams = unittest.mock.Mock()
                for provider in ("codex", "claude"):
                    failure = self.fail_response(url.encode(), stderr=url.encode(), code=1, streams=streams,
                                                 route=dict(self.route, provider=provider))
                    data = (self.state / failure.diagnostic["artifact"]).read_bytes()
                    self.assertEqual(json.loads(data)["streams"], {})
                    self.assertNotIn(b"synthetic-password", data)
                import base64
                basic = base64.b64encode(b"private@fixture:synthetic-password@xyz").decode()
                echoed = self.text + url + " synthetic-password@xyz synthetic-password%40xyz Basic " + basic
                echoed += " private%40fixture private@fixture"
                completed = []
                result = self.run_response(json.dumps({"result": echoed}).encode(), streams=streams,
                                           on_completed=completed.append)
                self.assertEqual(completed, [result])
                self.assertNotIn("synthetic-password", result["text"])
                self.assertNotIn("private", result["text"])
                self.assertNotIn(basic, result["text"])
                streams.assert_not_called()

    def test_username_only_proxy_basic_echo_is_redacted(self):
        """An empty password still produces a reusable Basic authorization value."""
        import base64
        from agent_box import config
        basic = base64.b64encode(b"synthetic-user@tenant:").decode()
        with patch.dict(os.environ, {"HTTP_PROXY": "http://synthetic-user%40tenant:@proxy.test"}, clear=True), \
                patch.object(config, "effective_config", return_value=config.Config()):
            echoed = self.text + "Basic " + basic + " synthetic-user%40tenant synthetic-user@tenant"
            result = self.run_response(json.dumps({"result": echoed}).encode())
            self.assertNotIn(basic, result["text"])
            self.assertNotIn("synthetic-user", result["text"])

    def test_proxy_credentials_disable_persistent_raw_diagnostics(self):
        """A client may dump its proxy URL or authentication header on failure."""
        from agent_box import config
        options = config.Config()
        options.agents.proxy = config.AgentProxyConfig(True, 'http://proxy.example', 'user', 'proxy-secret')
        url = options.agents.proxy.environment()['HTTPS_PROXY']
        def start(_command, *, stdout, stderr, **kwargs):
            for stream in (stdout, stderr):
                self.assertEqual(os.fstat(stream.fileno()).st_nlink, 0)
            stderr.write(url)
            return unittest.mock.Mock(returncode=1)

        with (patch.object(config, 'effective_config', return_value=options),
              patch.object(self.r, 'RESPONSE_LIMIT', 1024)):
            streams = unittest.mock.Mock()
            with (patch.object(self.r.subprocess, 'Popen', side_effect=start),
                  self.assertRaises(self.r.ProviderFailure) as caught):
                self.r.run(self.route, 'reviewer', self.root, 'private prompt', streams=streams)
            failure = caught.exception
            streams.assert_not_called()
            data = json.loads((self.state / failure.diagnostic['artifact']).read_text())
            self.assertEqual(data['streams'], {})
            self.assertEqual(data['metadata']['stderr_bytes'], len(url))
            result = self.run_response(json.dumps({'result': f'Verdict: PASS\n{url}'}).encode(), streams=streams)
            self.assertNotIn('proxy-secret', result['text'])
            streams.assert_not_called()

    def test_managed_commands_cannot_use_the_coordinators_memory_switch(self):
        """A role may inherit a snapshot for workflow helpers, including an enabled switch."""
        from agent_box import config, funes
        from agent_box.errors import AgentBoxError
        settings = config.Config()
        settings.agents.funes = True

        def start(command, *, env, stdout, **kwargs):
            with patch.dict(os.environ, env, clear=True), self.assertRaisesRegex(AgentBoxError, "managed roles"):
                funes.main(["sessions"])
            stdout.buffer.write(self.envelope)
            return unittest.mock.Mock(returncode=0)

        with (patch.object(config, "effective_config", return_value=settings),
              patch.object(self.r.subprocess, "Popen", side_effect=start)):
            self.assertEqual(self.r.run(self.route, "reviewer", self.root, "prompt"), self.report)

    def test_managed_agents_read_proxy_settings_from_workspace_shells(self):
        """Both managed CLIs combine the proxy handoff with allowed transport overrides."""
        from agent_box import config
        selected = config.AgentProxyConfig(True, 'http://proxy.example:8082', 'test-user', 'test-secret', 'localhost')
        secret_file = self.root / 'shell-proxy.json'
        secret_file.write_text(json.dumps(selected.environment()))
        settings = config.Config()
        settings.box.env.set = {"SSL_CERT_FILE": "saved.pem", "NODE_EXTRA_CA_CERTS": "trust/node.pem",
                                "UNRELATED_SETTING": "private"}
        bootstrap = {config.AGENT_PROXY_FILE: str(secret_file), "AGENT_BOX_ENV_SSL_CERT_FILE": "prefix.pem",
                     "AGENT_BOX_ENV_HTTP_PROXY": "http://ignored.example"}

        def start(command, *, env, stdout, **kwargs):
            self.assertNotIn(config.AGENT_PROXY_FILE, env)
            self.assertNotIn("UNRELATED_SETTING", env)
            self.assertEqual(env["SSL_CERT_FILE"], str(Path.cwd() / "prefix.pem"))
            self.assertEqual(env["NODE_EXTRA_CA_CERTS"], str(Path.cwd() / "trust/node.pem"))
            for name, value in selected.environment().items():
                self.assertEqual(env[name], value)
            if command[0] == 'codex':
                self.assertNotIn("-o", command)
                codex_reply(stdout, self.text)
            else:
                stdout.buffer.write(self.envelope)
            return unittest.mock.Mock(returncode=0)

        with (patch.dict(os.environ, bootstrap, clear=True),
              patch.object(config, 'effective_config', return_value=settings),
              patch.object(self.r.subprocess, 'Popen', side_effect=start)):
            for provider in ('claude', 'codex'):
                with self.subTest(provider=provider):
                    route = {**self.route, 'provider': provider}
                    self.assertEqual(self.r.run(route, 'reviewer', self.root, 'prompt'), self.report)

    def test_managed_host_launch_reads_current_proxy_and_drops_disabled_values(self):
        """A host parent snapshot cannot pin future managed launches to an old proxy."""
        from agent_box import config, runtime
        old = config.AgentProxyConfig(True, 'http://old.example:8080').environment()
        current = config.Config()
        current.agents.proxy = config.AgentProxyConfig(True, 'http://current.example:8082')

        def start(_command, *, env, stdout, **kwargs):
            for name in (*config.AGENT_PROXY_VARIABLES, config.AGENT_PROXY_ACTIVE):
                self.assertEqual(env.get(name), current.agents.proxy.environment().get(name))
            stdout.buffer.write(self.envelope)
            return unittest.mock.Mock(returncode=0)

        with (patch.dict(os.environ, {**old, 'AGENT_BOX_RUNTIME_CONFIG': '/host/snapshot.json'}),
              patch.object(config, 'effective_config', return_value=config.Config()),
              patch.object(runtime, 'inside_box', return_value=False),
              patch.object(runtime, 'load_config', return_value=current),
              patch.object(self.r.subprocess, 'Popen', side_effect=start)):
            for enabled in (True, False):
                current.agents.proxy.enabled = enabled
                self.assertEqual(self.r.run(self.route, 'reviewer', self.root, 'prompt'), self.report)

    def test_one_format_turn_reuses_the_candidate_and_only_delivers_the_repaired_answer(self):
        """A verdict slip needs the answer and format rules, never another full assignment or receipt."""
        for provider, original in (("claude", "All checks passed."), ("codex", "Verdict: PASS\nVerdict: PASS"),
                                   # A follow-up that listed resolved findings under their severity.
                                   ("claude", "Verdict: PASS\n- **HIGH: `--final` is ignored.** Fixed. `a.py:51` checks it."),
                                   ("claude", "Verdict: NEEDS_WORK\n- [LOW] a.py:1 typo. [HIGH] b.py:3 — no check"),
                                   ("codex", "Verdict: PASS\n- [HIGH] b.py:3 — no check")):
            turns = []
            completed = unittest.mock.Mock()
            route = dict(self.route, provider=provider)

            def launch(command, **kwargs):
                self.assertEqual(command[command.index("--model") + 1], route["model"])
                reply = (original, self.text)[len(turns)]
                if provider == "claude":
                    kwargs["stdout"].buffer.write(json.dumps({"result": reply}).encode())
                elif "-o" in command:
                    Path(command[command.index("-o") + 1]).write_text(reply)
                else:
                    codex_reply(kwargs["stdout"], reply)
                process = unittest.mock.Mock(returncode=0, pid=None)
                turns.append(process)
                return process

            with self.subTest(provider=provider), patch.object(self.r.subprocess, "Popen", side_effect=launch):
                result = self.r.run(route, "reviewer", self.root, "private assignment", on_completed=completed)
            self.assertEqual(result, self.report)
            completed.assert_called_once_with(self.report)
            self.assertEqual(len(turns), 2)
            prompt = turns[1].communicate.call_args.args[0]
            for required in (original, "could not be read: ", "exactly one Verdict:", "- [SEVERITY] path:line — text"):
                self.assertIn(required, prompt)
            self.assertNotIn("private assignment", prompt)

    def test_a_failed_restatement_keeps_the_original_review_beside_it(self):
        """The first answer holds the paid findings, so its text must survive a repair that also fails."""
        original = "Verdict: PASS\n- **HIGH: gap.** Fixed in `a.py:51`."
        for restated in ("Verdict: PASS\n- HIGH a.py:51 — still odd", ""):
            replies = iter([original, restated])

            def launch(command, **kwargs):
                kwargs["stdout"].buffer.write(json.dumps({"type": "result", "subtype": "success",
                                                            "result": next(replies)}).encode())
                return unittest.mock.Mock(returncode=0, pid=None)

            with (self.subTest(restated=restated), patch.object(self.r.subprocess, "Popen", side_effect=launch),
                  self.assertRaises(self.r.ProviderFailure) as caught):
                self.r.run(self.route, "reviewer", self.root, "review")
            saved = Path(caught.exception.diagnostic["last_answer_path"]).read_text()
            self.assertTrue(saved.startswith(original))
            self.assertIn(restated, saved)

    def test_repair_cannot_replace_the_original_reviewers_required_reads(self):
        """The format turn cannot manufacture a PASS for a reviewer that never read the evidence."""
        from agent_box import role_tools
        route = dict(self.route, assignment={"required_reads": {"pages": ["digest"]}})
        replies = iter([b'{"result":"All clear"}', self.envelope])

        def launch(command, **kwargs):
            kwargs["stdout"].buffer.write(next(replies))
            return unittest.mock.Mock(returncode=0, pid=None)

        with (patch.object(role_tools, "server", return_value=({}, self.root / "failed")),
              patch.object(self.r.subprocess, "Popen", side_effect=launch) as start,
              self.assertRaisesRegex(self.r.ProviderFailure, "did not read required pages")):
            self.r.run(route, "reviewer", self.root, "review")
        self.assertEqual(start.call_count, 2)

    def test_a_malformed_repair_cannot_turn_missing_evidence_into_a_retryable_verdict_error(self):
        """Unread pages must stop fallback even if the reviewer never supplies a verdict."""
        from agent_box import role_tools
        route = dict(self.route, assignment={"required_reads": {"pages": ["digest"]}})
        with patch.object(role_tools, "server", return_value=({}, self.root / "failed")) as server:
            failure = self.fail_response(b'{"result":"All clear"}', route=route)
        self.assertEqual(server.call_count, 2)
        self.assertEqual(failure.stage, "evidence")
        self.assertIn("did not read required pages", failure.reason)
        # An unrepairable first answer must not hide the same evidence failure.
        with patch.object(role_tools, "server", return_value=({}, self.root / "failed")) as server:
            failure = self.fail_response(b'{"result":"Verdict: UNKNOWN"}', route=route)
        self.assertEqual(server.call_count, 1)
        self.assertEqual(failure.stage, "evidence")

    def test_envelope_and_verdict_failures_remain_distinct(self):
        """A missing answer, an empty one and an ambiguous verdict each fail with their own stage."""
        cases = [(b"not json", "envelope", "Claude envelope has no result text"),
                 (b"[]", "envelope", "Claude envelope has no result text"),
                 (b'{"result":42}', "envelope", "Claude envelope has no result text"),
                 (json.dumps({"structured_output": {"verdict": "PASS"}}).encode(), "envelope",
                  "Claude envelope has no result text"),
                 (json.dumps({"result": " \n"}).encode(), "response", "the final message is empty"),
                 (json.dumps({"result": "Looks good."}).encode(), "verdict", "response has no Verdict line"),
                 (json.dumps({"result": "Verdict: PASS\nVerdict: NEEDS_WORK"}).encode(), "verdict",
                  "response has more than one Verdict line")]
        for output, stage, reason in cases:
            with self.subTest(reason=reason, output=output):
                failure = self.fail_response(output)
                self.assertEqual(failure.category, "invalid-report")
                self.assertEqual((failure.diagnostic["stage"], failure.diagnostic["reason"]), (stage, reason))

    def test_a_verdict_beside_prose_is_accepted_for_both_providers(self):
        """Task 388: a paid review wrapped its valid PASS in narration and lost the round."""
        prose = "I have completed the review.\n\n**Verdict:** PASS\n\n**Limitations:** read-only sandbox.\n"
        expected = {"verdict": "PASS", "findings": [], "text": prose}
        self.assertEqual(self.run_response(json.dumps({"result": prose}).encode()), expected)
        self.assertEqual(self.run_response(b"codex events", route={**self.route, "provider": "codex"},
                                           result=prose.encode()), expected)
        self.assertFalse((self.state / "provider-failures").exists())

    def test_oversized_managed_stream_stops_the_cli_and_cannot_authorize_completion(self):
        """Neither a stalled writer nor a quick exit with a plausible verdict can escape the capture check."""
        with patch.object(self.r, "CAPTURE_LIMIT", 1024):
            for fd in (1, 2):
                script = f"import os,time; os.write({fd}, b'x'*1025); time.sleep(60)"
                command = [sys.executable, "-c", script]
                with self.subTest(fd=fd), patch.object(self.r, "build_command", return_value=command), \
                        self.assertRaisesRegex(self.r.ProviderFailure, "capture limit") as caught:
                    self.r.run(self.route, "reviewer", self.root, "prompt", timeout=5)
                self.assertEqual(caught.exception.diagnostic["exit_code"], -signal.SIGKILL)
            completed = unittest.mock.Mock()
            with self.assertRaisesRegex(self.r.ProviderFailure, "capture limit"):
                self.run_response(self.envelope, stderr=b"x" * 1025, on_completed=completed)
            completed.assert_not_called()

    def test_streams_are_written_where_they_survive_a_killed_runner(self):
        """The process writes straight into the private run directory, so a kill leaves its streams behind.

        A refusal before launch opens nothing; a finished run's files become read-only and bounded.
        """
        runs = []

        def run_directory():
            path = self.root / f"run-{len(runs)}"
            path.mkdir(mode=0o700)
            runs.append(path)
            return path

        def written_while_running(command, **kwargs):
            kwargs["stdout"].buffer.write(b"partial events")
            kwargs["stdout"].flush()
            self.assertEqual((runs[-1] / "stdout").read_bytes(), b"partial events")
            raise KeyboardInterrupt

        with patch.object(self.r.subprocess, "Popen", side_effect=written_while_running), \
             self.assertRaises(self.r.ProviderFailure):
            self.r.run({**self.route, "provider": "codex"}, "reviewer", self.root, "prompt", streams=run_directory)
        with patch.object(self.r, "STREAM_LIMIT", 4):
            self.run_response(self.envelope, stderr=b"note", streams=run_directory)
        self.assertEqual(((runs[-1] / "stdout").read_bytes(), (runs[-1] / "stderr").read_bytes()),
                         (self.envelope[:4], b"note"))
        self.assertEqual((runs[-1] / "stdout").stat().st_mode & 0o777, 0o400)
        failure = self.fail_response(json.dumps({"result": "no verdict"}).encode(), streams=run_directory)
        self.assertEqual(failure.diagnostic["stdout_bytes"], len(json.dumps({"result": "no verdict"})))
        with self.assertRaises(self.r.ProviderFailure):
            self.r.run({**self.route, "provider": "other"}, "reviewer", self.root, "prompt", streams=run_directory)
        # Even a second malformed answer gets no third turn. Both private captures survive.
        self.assertEqual([path.exists() for path in runs], [True, True, True, True, False])

    def test_error_subtypes_or_errors_cannot_smuggle_valid_verdict(self):
        """Reproduce the observed parser defect with explicitly synthetic envelopes."""
        for extra in ({"subtype": "error_max_turns"}, {"subtype": "error_max_structured_output_retries"},
                      {"errors": ["private-provider-error"]}, {"subtype": "error_secret-value"}):
            failure = self.fail_response(json.dumps({"type": "result", "is_error": False,
                                                    "result": self.text, **extra}).encode())
            self.assertEqual(failure.category, "provider-error")
            self.assertEqual(failure.stage, "envelope")
            self.assertNotIn("secret", json.dumps(failure.diagnostic))
            self.assertNotIn("private-provider-error", json.dumps(failure.diagnostic))

    def test_error_categories_survive_and_consider_stderr_and_errors(self):
        """Provider failures remain failures even at exit zero with only errors populated."""
        for envelope, code, stderr, category in [
            ({"errors": ["authentication private"]}, 0, b"", "authentication"),
            ({"is_error": True, "api_error_status": 429}, 0, b"", "quota"),
            ({}, 1, b"model unavailable private", "model-unavailable"),
            ({"is_error": True}, 0, b"", "provider-error"),
        ]:
            with self.subTest(category=category):
                failure = self.fail_response(json.dumps(envelope).encode(), code=code, stderr=stderr)
                self.assertEqual(failure.category, category)

    def test_read_only_review_identifies_outages_after_activity_without_claiming_a_prework_rejection(self):
        """Late quota and outage signals must reach reviewer routing without enabling worker replay."""
        events = [{"type": "thread.started"}, {"type": "turn.started"},
                  {"type": "item.completed", "item": {"type": "reasoning"}},
                  {"type": "turn.failed", "error": {"message": "unexpected status 429 Too Many Requests"}}]
        codex = b"\n".join(json.dumps(event).encode() for event in events)
        claude = json.dumps({"type": "result", "is_error": True, "api_error_status": 503, "num_turns": 2}).encode()
        for provider, response, category in (("codex", codex, "quota"), ("claude", claude, "unavailable")):
            route = dict(self.route, provider=provider)
            with self.subTest(provider=provider):
                failure = self.fail_response(response, code=1, route=route)
                self.assertEqual((failure.category, failure.before_work), (category, False))
                worker = self.fail_response(response, code=1, route=route, role="worker")
                self.assertEqual(worker.category, "provider-error")
        for role in ("worker", "scout", "reviewer", "sync"):
            with self.subTest(role=role):
                self.assertEqual(self.fail_response(b"", code=-signal.SIGTERM, role=role).category, "interrupted")
        # An earlier scope refusal outranks an outage, so the chain stops instead of falling back.
        from agent_box import role_tools
        (self.root / "failed").write_text("")
        route = dict(self.route, assignment={"required_reads": {"pages": ["digest"]}})
        late_quota = json.dumps({"is_error": True, "num_turns": 2, "result": "API Error: 429 Too Many Requests"}).encode()
        with patch.object(role_tools, "server", return_value=({}, self.root / "failed")):
            self.assertEqual(self.fail_response(late_quota, code=1, route=route).category, "denied")

    def test_claude_text_only_outage_after_activity_allows_only_reviewer_fallback(self):
        """An API error prefix identifies an outage without proving the agent did no work."""
        for message, category in (("API Error: 503 Service Unavailable", "unavailable"),
                                  ("API Error: Request rejected (503)", "unavailable"),
                                  ("API Error: 429 Too Many Requests", "quota"),
                                  ("API Error: 408 Request Timeout", "timeout")):
            with self.subTest(message=message):
                response = json.dumps({"type": "result", "is_error": True, "num_turns": 2, "result": message}).encode()
                reviewer = self.fail_response(response, code=1)
                self.assertEqual((reviewer.category, reviewer.before_work), (category, False))
                worker = self.fail_response(response, code=1, role="worker")
                self.assertEqual((worker.category, worker.before_work), ("provider-error", False))

    def test_claude_quota_with_missing_or_contradictory_activity_cannot_restart_sync(self):
        """HTTP status alone also describes an API failure after a tool call."""
        refusal = json.loads((Path(__file__).parent / "fixtures/claude-initial-quota.json").read_text())
        for override in ({"num_turns": 2}, {"num_turns": True}, {"terminal_reason": None},
                         {"modelUsage": {"model": {}}}, {"usage": {}}, {"permission_denials": ["Bash"]},
                         {"total_cost_usd": 1}, {"subagent_stats": {"spawned": 1}},
                         {"total_cost_usd": False}, {"subagent_stats": {"spawned": False}},
                         {"permission_denials": False}, {"usage": {**refusal["usage"], "iterations": 0}},
                         {"usage": {**refusal["usage"], "output_tokens": 3}},
                         {"usage": {**refusal["usage"], "reasoning_output_tokens": 9}},
                         {"usage": {**refusal["usage"], "cached_input_tokens": 1}},
                         {"usage": {**refusal["usage"], "output_tokens_details": {"thinking_tokens": 2}}},
                         {"usage": {**refusal["usage"], "cache_creation": {"ephemeral_1h_input_tokens": 1}}},
                         {"usage": {**refusal["usage"], "server_tool_use": {"web_search_requests": 1}}}):
            with self.subTest(override=override):
                failure = self.fail_response(json.dumps({**refusal, **override}).encode(), code=1)
                self.assertEqual((failure.category, failure.stage), ("quota", "envelope"))
        raw = json.dumps(refusal).encode()
        with patch.object(self.r, "RESPONSE_LIMIT", len(raw)):
            self.assertFalse(self.fail_response(raw + b" \nextra output", code=1).before_work)

    def test_claude_api_error_prefix_can_identify_a_missing_http_status(self):
        """Only the CLI's explicit status on an unused turn permits the text-only quota fallback."""
        refusal = json.loads((Path(__file__).parent / "fixtures/claude-initial-quota.json").read_text())
        del refusal["api_error_status"]
        for result, stage in ((refusal["result"], "initial-rejection"), ("API Error: 429 quota", "initial-rejection"),
                              ("Task output mentions 429 and quota", "envelope")):
            failure = self.fail_response(json.dumps({**refusal, "result": result}).encode(), code=1)
            self.assertEqual((failure.category, failure.stage), ("quota", stage))

    def test_an_unreadable_stream_event_rules_out_a_pre_work_restart(self):
        """An event the parser cannot read proves the CLI ran, so no restart skips the dirty-tree check."""
        refusal = json.loads((Path(__file__).parent / "fixtures/claude-initial-quota.json").read_text())
        stream = b"".join(json.dumps(row).encode() + b"\n" for row in
                          ({"type": "system", "subtype": "init"}, {"type": "future_ping"}, refusal))
        failure = self.fail_response(stream, code=1, route={**self.route, "provider": "claude"}, role="worker")
        self.assertEqual((failure.category, failure.before_work), ("quota", False))

    def test_an_initial_request_timeout_keeps_the_shared_pre_work_classification(self):
        """Only the read-only reviewer treats 408 as a timeout; sync keeps its verified read-only fallback path."""
        refusal = json.loads((Path(__file__).parent / "fixtures/claude-initial-quota.json").read_text())
        refusal.update(api_error_status=408, result="API Error: 408 Request Timeout")
        self.assertEqual(self.fail_response(json.dumps(refusal).encode(), code=1).category, "timeout")
        sync = self.fail_response(json.dumps(refusal).encode(), code=1, role="sync")
        self.assertEqual(sync.category, "provider-error")

    def test_claude_initial_internal_error_counts_as_provider_unavailability(self):
        """The shared HTTP category applies when the CLI confirms an unused API turn."""
        refusal = json.loads((Path(__file__).parent / "fixtures/claude-initial-quota.json").read_text())
        refusal.update(api_error_status=500, result="API Error: 500 Internal Server Error")
        failure = self.fail_response(json.dumps(refusal).encode(), code=1)
        self.assertEqual((failure.category, failure.stage), ("unavailable", "initial-rejection"))

    def test_codex_first_rejection_requires_a_complete_turn_without_agent_items(self):
        """A terminal HTTP error is safe only when every preceding event rules out tool activity."""
        route = {**self.route, "provider": "codex"}
        start = [{"type": "thread.started"}, {"type": "item.completed", "item": {"type": "error"}},
                 {"type": "turn.started"}]
        for message, category in (("unexpected status 401 Unauthorized: rejected", "authentication"),
                                  ("exceeded retry limit, last status: 429 Too Many Requests", "quota"),
                                  ("You’ve hit your usage limit. Try again later.", "quota"),
                                  ("The model fixture does not exist", "model-unavailable"),
                                  ("unexpected status 500 Internal Server Error", "unavailable"),
                                  ("unexpected status 503 Service Unavailable", "unavailable")):
            events = [*start, {"type": "error", "message": message},
                      {"type": "turn.failed", "error": {"message": message}}]
            data = b"\n".join(json.dumps(e).encode() for e in events)
            with self.subTest(message=message):
                failure = self.fail_response(data, code=1, route=route, result=b"")
                self.assertEqual((failure.category, failure.stage), (category, "initial-rejection"))
        clean_trace = data
        for extra in ({"type": "item.started", "item": {"type": "command_execution"}},
                      {"type": "turn.completed"}, {"type": "turn.started"}, {}, {"type": "unknown"}):
            data = b"\n".join(json.dumps(e).encode() for e in [*start, extra, events[-1]])
            with self.subTest(extra=extra):
                self.assertFalse(self.fail_response(data, code=1, route=route).before_work)
        for data, result in ((clean_trace.splitlines()[-1], None), (b"not json\n" + clean_trace, None),
                             (clean_trace + b"\nbroken", None), (clean_trace, b"partial work")):
            self.assertFalse(self.fail_response(data, code=1, route=route, result=result).before_work)
        # A partial answer file still leaves the reviewer's outage visible for fallback.
        self.assertEqual(self.fail_response(clean_trace, code=1, route=route, result=b"partial work").category,
                         "unavailable")
        timeout = clean_trace.replace(b"503 Service Unavailable", b"408 Request Timeout")
        self.assertEqual(self.fail_response(timeout, code=1, route=route, result=b"partial work").category, "timeout")

    def test_delegate_answers_are_the_final_markdown_message_without_a_schema(self):
        """A worker or scout answer is returned as written; only an empty or missing answer fails."""
        answer = "## Done\nEdited parser.\n\n## Evidence\n- tests passed\n\n## Limitations\nNone."
        for role in ("worker", "scout"):
            with self.subTest(role=role):
                envelope = ({"type": "result", "result": answer, "usage": {"input_tokens": 3}}
                            if role == "worker" else {"result": answer, "usage": {"input_tokens": 3}})
                with patch.object(self.r, "_claude_stream_communicate",
                                  side_effect=lambda process, stdout, prompt, timeout: process.communicate(prompt, timeout=timeout)):
                    self.assertEqual(self.run_response(json.dumps(envelope).encode() + b"\n", role=role), answer)
                self.assertEqual(self.run_response(b"codex events", route={**self.route, "provider": "codex"},
                                                   result=answer.encode(), role=role), answer)
        self.assertFalse((self.state / "provider-failures").exists())
        for output, route, result, reason in (
                (json.dumps({"result": " \n"}).encode(), self.route, None, "the final message is empty"),
                (json.dumps({"structured_output": {"verdict": "PASS"}}).encode(), self.route, None,
                 "Claude envelope has no result text"),
                (b"codex events", {**self.route, "provider": "codex"}, None, "Codex wrote no final message")):
            with self.subTest(reason=reason):
                with self.assertRaises(self.r.ProviderFailure) as caught:
                    self.run_response(output, route=route, result=result, role="scout")
                self.assertEqual(caught.exception.category, "invalid-report")
                self.assertEqual(caught.exception.diagnostic["reason"], reason)

    def test_usage_allowlist_preserves_numeric_counters_and_unknowns(self):
        """Provider-controlled labels and text cannot enter safe usage metadata."""
        envelope = {"result": "No verdict line.", "total_cost_usd": 0.001,
                    "usage": {"input_tokens": 7, "output_tokens": "secret", "cache_read_input_tokens": True,
                              "cache_creation_input_tokens": float("inf"), "secret-key": 99,
                              "server_tool_use": {"web_search_requests": 2, "secret": "secret"}}}
        failure = self.fail_response(json.dumps(envelope).encode())
        self.assertEqual(failure.diagnostic["usage"]["input_tokens"], 7)
        self.assertIsNone(failure.diagnostic["usage"]["output_tokens"])
        self.assertIsNone(failure.diagnostic["usage"]["cache_read_input_tokens"])
        self.assertIsNone(failure.diagnostic["usage"]["cache_creation_input_tokens"])
        self.assertNotIn("total_cost_usd", failure.diagnostic)
        self.assertNotIn("secret", json.dumps(failure.diagnostic))

    def test_codex_result_file_is_bounded_and_its_source_and_size_are_recorded(self):
        """The final-file path must not bypass the stdout parse or artifact limits."""
        import base64
        output = b"x" * (self.r.RESPONSE_LIMIT + 1)
        failure = self.fail_response(b"events", route={**self.route, "provider": "codex"}, result=output)
        self.assertEqual(failure.reason, "response exceeds 4 MiB limit")
        self.assertEqual(failure.diagnostic["response_source"], "result-file")
        self.assertEqual(failure.diagnostic["result_bytes"], len(output))
        artifact = json.loads((self.state / failure.diagnostic["artifact"]).read_text())
        saved = artifact["streams"]["result.json"]
        self.assertTrue(saved["truncated"])
        self.assertEqual(len(base64.b64decode(saved["base64"])), self.r.DIAGNOSTIC_STREAM_LIMIT)

    def test_retention_removes_expired_and_oldest_only_with_fixed_stream_limits(self):
        """Failures cannot grow state indefinitely or delete unrelated investigation files."""
        import base64
        first = self.fail_response(b"bad")
        first_path = self.state / first.diagnostic["artifact"]
        os.utime(first_path, (0, 0))
        unrelated = first_path.parent / "investigation.md"
        unrelated.write_text("keep")
        with patch.object(self.r, "DIAGNOSTIC_MAX_FILES", 2):
            self.fail_response(b"a")
            self.assertFalse(first_path.exists())
            second = self.fail_response(b"b")
            third = self.fail_response(b"c" * (self.r.DIAGNOSTIC_STREAM_LIMIT + 1),
                                       stderr=b"e" * (self.r.STDERR_LIMIT + 1))
        files = list(first_path.parent.glob("*.json"))
        self.assertEqual(len(files), 2)
        self.assertTrue((self.state / second.diagnostic["artifact"]).exists())
        data = json.loads((self.state / third.diagnostic["artifact"]).read_text())
        for name, limit in (("stdout", self.r.DIAGNOSTIC_STREAM_LIMIT), ("stderr", self.r.STDERR_LIMIT)):
            self.assertEqual(len(base64.b64decode(data["streams"][name]["base64"])), limit)
            self.assertTrue(data["streams"][name]["truncated"])
        self.assertEqual(unrelated.read_text(), "keep")

    def test_pidfd_policy_denial_still_stops_a_live_cli(self):
        """A process timeout must survive a policy that permits only traditional group signals."""
        process = self.r.subprocess.Popen([sys.executable, "-c", "import time; time.sleep(10)"], start_new_session=True)
        try:
            with patch.object(signal, "pidfd_send_signal", side_effect=PermissionError(errno.EPERM, "policy"),
                              create=True), self.r._managed_group(process):
                self.assertIsNone(process.poll())
            self.assertEqual(process.returncode, -signal.SIGKILL)
        finally:
            process.kill()
            process.wait()

    def test_provider_exit_cancels_a_pending_tracker_write_before_returning(self):
        """A dead CLI cannot leave the scope server writing behind the next workflow lock holder."""
        self.check_tracker_cleanup(separate_group=False)
        with patch.object(signal, "pidfd_send_signal", side_effect=PermissionError(errno.EPERM, "policy"), create=True):
            self.check_tracker_cleanup(separate_group=True)

    def check_tracker_cleanup(self, *, separate_group):
        from agent_box import runtime

        tracker = self.root / "tracker.py"
        tracker.write_text("""
import fcntl, pathlib, sys, time
root = pathlib.Path(__file__).parent
sys.stdin.read()
lock = (root / "busy").open("w")
fcntl.flock(lock, fcntl.LOCK_EX)
(root / "started").touch()
for _ in range(500):
    if (root / "released").exists():
        (root / "written").touch()
        break
    time.sleep(.01)
""")
        cli = """
import json, pathlib, subprocess, sys, time
root = pathlib.Path(sys.argv[1])
server = json.loads(sys.argv[2])["mcpServers"]["scope"]
child = subprocess.Popen([server["command"], *server["args"]], stdin=subprocess.PIPE, text=True,
                         process_group=int(sys.argv[3]))
request = dict(id=1, method="tools/call", params=dict(name="tracker",
               arguments=dict(action="update", task="2", revision="r", text="new")))
child.stdin.write(json.dumps(request) + "\\n")
child.stdin.flush()
for _ in range(500):
    if (root / "started").exists():
        sys.exit(1)
    time.sleep(.01)
sys.exit(2)
"""
        popen = self.r.subprocess.Popen

        def launch(command, **kwargs):
            server = command[command.index("--mcp-config") + 1]
            return popen([sys.executable, "-c", cli, str(self.root), server, "0" if separate_group else "-1"], **kwargs)

        with patch.object(runtime, "helper", return_value=[sys.executable, str(tracker)]), \
             patch.object(self.r.subprocess, "Popen", side_effect=launch), \
             self.assertRaises(self.r.ProviderFailure) as caught:
            self.r.run(dict(self.route, assignment={"parent": ""}), "sync", self.root, "brief", timeout=10)
        (self.root / "released").touch()
        self.assertEqual(caught.exception.diagnostic["exit_code"], 1)
        self.assertEqual(caught.exception.diagnostic["unconfirmed_write"], {"action": "update", "task": "2"})
        with (self.root / "busy").open() as lock:
            fcntl.flock(lock, fcntl.LOCK_SH)
            self.assertFalse((self.root / "written").exists())
        (self.root / "started").unlink()
        (self.root / "released").unlink()

    def test_fast_reviewer_exit_does_not_cancel_a_flushed_page_receipt(self):
        """A scope server still recording the final read must survive the client's successful exit."""
        import hashlib
        from agent_box.text_delivery import page_files
        evidence = self.root / "evidence"
        evidence.mkdir()
        name, data = next(iter(page_files(evidence, b"review", 4096)))
        (evidence / name).write_bytes(data)
        reading = dict(pages=[hashlib.sha256(data).hexdigest()], changes=False)
        cli = r"""
import json, os, sys, time
from pathlib import Path
sys.path.insert(0, sys.argv[1])
from agent_box import role_tools
config = json.loads(Path(sys.argv[2]).read_bytes())
request, response = os.pipe(), os.pipe()
if not os.fork():
    os.close(request[1])
    os.close(response[0])
    sys.stdin = os.fdopen(request[0])
    sys.stdout = os.fdopen(response[1], "w")
    original = role_tools.record_delivery
    def delay(*args):
        time.sleep(.25)
        original(*args)
    role_tools.record_delivery = delay
    role_tools.serve(config)
    sys.exit()
os.close(request[0])
os.close(response[1])
args = dict(entry=sys.argv[3])
call = dict(id=1, method="tools/call", params=dict(name="inspect_path", arguments=args))
with os.fdopen(request[1], "w") as stream:
    print(json.dumps(call), file=stream)
with os.fdopen(response[0]) as stream:
    assert "agent-box text" in json.loads(stream.readline())["result"]["content"][0]["text"]
print(json.dumps(dict(result="Verdict: PASS")))
"""
        popen = self.r.subprocess.Popen
        def launch(command, **kwargs):
            server = json.loads(command[command.index("--mcp-config") + 1])["mcpServers"]["scope"]
            return popen([sys.executable, "-I", "-S", "-c", cli, str(Path(self.r.__file__).resolve().parents[1]),
                          server["args"][-1], str(evidence / name)], **kwargs)
        with patch.object(self.r.subprocess, "Popen", side_effect=launch):
            result = self.r.run(dict(self.route, assignment={"required_reads": reading}), "reviewer", self.root,
                                "Read the page", read_paths=[evidence], timeout=10)
        self.assertEqual(result["verdict"], "PASS")

    def test_failed_reply_cannot_grant_credit_or_stall_cleanup(self):
        """A partial write never marks the page read, and an abandoned pipe has a finite grace period."""
        import hashlib
        from agent_box import role_tools, runtime
        from agent_box.text_delivery import page_files
        name, data = next(iter(page_files(self.root, b"review", 4096)))
        (self.root / name).write_bytes(data)
        reading = dict(pages=[hashlib.sha256(data).hexdigest()], changes=False)
        with tempfile.TemporaryDirectory() as tmp:
            private = Path(tmp)
            route = dict(self.route, assignment={"required_reads": reading})
            server, _ = role_tools.server(route, "reviewer", private, self.root, [self.root])
            scope = json.loads(Path(server["args"][-1]).read_bytes())
            call = dict(id=1, method="tools/call", params=dict(name="inspect_path",
                        arguments=dict(entry=str(self.root / name))))
            with patch.object(sys, "stdin", io.StringIO(json.dumps(call))), patch.object(sys, "stdout") as output:
                output.flush.side_effect = BrokenPipeError
                with self.assertRaises(BrokenPipeError):
                    role_tools.serve(scope)
            self.assertFalse(role_tools.reading_delivered(private, reading))
            with role_tools.delivery_lock(private), patch.object(runtime.time, "monotonic", side_effect=[0, 3]):
                with self.assertRaises(self.r.ProviderFailure) as caught:
                    self.r._finish_delivery(private)
                self.assertEqual(caught.exception.category, "invalid-report")

    def test_launch_interrupt_waits_for_group_cleanup_before_returning(self):
        """An interrupt at Popen return must not release the worker lock with a live CLI."""
        real_popen = self.r.subprocess.Popen
        command = [sys.executable, "-c", "import time; time.sleep(15)"]
        # A background shell can leave cancellation signals ignored at exec.
        for signum in (signal.SIGINT, signal.SIGTSTP):
            self.addCleanup(signal.signal, signum, signal.signal(signum, signal.SIG_IGN))
        for signum in (signal.SIGTERM, signal.SIGHUP, signal.SIGINT, signal.SIGTSTP):
            started = []
            previous = signal.getsignal(signum)

            def launch(*args, **kwargs):
                child = real_popen(*args, **kwargs)
                started.append(child)
                signal.raise_signal(signum)
                return child

            try:
                with (self.subTest(signal=signum),
                      patch.object(self.r, "build_command", return_value=command),
                      patch.object(self.r.subprocess, "Popen", side_effect=launch),
                      self.assertRaises(self.r.ProviderFailure) as caught):
                    self.r.run(self.route, "reviewer", self.root, "private prompt", timeout=2)
                self.assertEqual(caught.exception.category, "interrupted")
                self.assertEqual(started[0].returncode, -signal.SIGKILL)
                self.assertTrue(started[0].stdin.closed)
                self.assertEqual(caught.exception.diagnostic["exit_code"], -signal.SIGKILL)
                self.assertIs(signal.getsignal(signum), previous)
            finally:
                for child in started:
                    child.kill()
                    child.wait()
                    child.stdin.close()

    def test_scoped_reviewer_interruption_preserves_the_tool_denial(self):
        """A denied tool must still let the caller abandon the cancelled round."""
        from agent_box import role_tools

        def denied(route, role, private, *args, **kwargs):
            failed = private / "tool-failed"
            failed.touch()
            code = "tool_outside_scope"
            role_tools._record_diagnostic(failed, tool="save_file", code=code,
                                          message=role_tools.DIAGNOSTIC_MESSAGES[code])
            return {}, failed

        with patch.object(role_tools, "server", side_effect=denied):
            failure = self.fail_response(b"", route=dict(self.route, assignment={"required_reads": {}}), code=-signal.SIGTERM)
        self.assertEqual(failure.category, "interrupted")
        self.assertEqual(failure.diagnostic["reason"], "denied")
        self.assertEqual(failure.diagnostic["tool_diagnostics"][0]["code"], "tool_outside_scope")

    def test_signal_to_the_runner_stops_its_cli_and_records_an_interruption(self):
        """The CLI runs in its own session: a SIGTERM that only reached the runner
        used to leave no failure record, and could leave the CLI spending alone."""
        started = []
        real_popen = self.r.subprocess.Popen

        def popen(*args, **kwargs):
            process = real_popen(*args, **kwargs)
            started.append(process)
            threading.Timer(0.3, os.kill, (os.getpid(), signal.SIGTERM)).start()
            return process

        command = [sys.executable, "-c", "import sys, time; sys.stdin.read(); time.sleep(60)"]
        previous = signal.getsignal(signal.SIGTERM)
        with patch.object(self.r, "build_command", return_value=command), \
             patch.object(self.r.subprocess, "Popen", side_effect=popen), \
             self.assertRaises(self.r.ProviderFailure) as caught:
            self.r.run(self.route, "reviewer", self.root, "private prompt")
        self.assertEqual(caught.exception.category, "interrupted")
        self.assertIsNotNone(started[0].returncode)
        self.assertTrue((self.state / caught.exception.diagnostic["artifact"]).exists())
        self.assertIs(signal.getsignal(signal.SIGTERM), previous)

    def test_timeout_unavailable_and_persistence_failure_keep_safe_failure_context(self):
        """Diagnostic storage failure must not mask the original category."""
        timeout = self.fail_response(b"partial-private", code=-9, timeout=True)
        self.assertEqual(timeout.category, "timeout")
        self.assertEqual(timeout.diagnostic["exit_code"], -9)
        self.assertIsNone(timeout.diagnostic["response_source"])
        with patch.object(self.r.subprocess, "Popen", side_effect=FileNotFoundError("secret")):
            with self.assertRaises(self.r.ProviderFailure) as caught:
                self.r.run(self.route, "reviewer", self.root, "private")
        self.assertEqual(caught.exception.category, "unavailable")
        self.assertIsNone(caught.exception.diagnostic["exit_code"])
        self.assertIsNone(caught.exception.diagnostic["response_source"])
        with patch.object(self.r, "save_failure", side_effect=OSError("secret")):
            failure = self.fail_response(b"bad")
        self.assertEqual(failure.category, "invalid-report")
        self.assertIsNone(failure.diagnostic["artifact"])
        self.assertNotIn("secret", json.dumps(failure.diagnostic))

    def test_linked_diagnostics_do_not_hide_retryable_quota_failures(self):
        """A refused diagnostic path must leave the quota signal available to routing."""
        self.state.mkdir(exist_ok=True)
        target = self.root / "outside-diagnostics"
        target.mkdir()
        (self.state / "provider-failures").symlink_to(target)
        failure = self.fail_response(b'{"is_error":true,"api_error_status":429}')
        self.assertEqual(failure.category, "quota")
        self.assertIsNone(failure.diagnostic["artifact"])
        self.assertEqual(list(target.iterdir()), [])

    def test_all_failed_candidates_surface_artifact_references_without_exception_text(self):
        """A final failure still points to every saved attempt after fallback exhaustion."""
        from types import SimpleNamespace
        from agent_box import workflow
        first = self.fail_response(b"private-first", code=-9, timeout=True)
        second = self.fail_response(b"private-second", route={**self.route, "provider": "codex"})
        selected = {**self.route, "fallbacks": [{**self.route, "provider": "codex"}]}
        with patch.object(workflow, "run", side_effect=[first, second]):
            with self.assertRaises(workflow.AgentBoxError) as caught:
                workflow.execute(SimpleNamespace(timeout_seconds=1, text_max_bytes=65536), selected, "reviewer", self.root, "prompt")
        public = str(caught.exception)
        self.assertIn(first.diagnostic["artifact"], public)
        self.assertIn(second.diagnostic["artifact"], public)
        self.assertNotIn("private-first", public)
        self.assertNotIn("private-second", public)


class TimeoutNoticeTests(unittest.TestCase):
    def test_timeout_notice_timing_and_formatting(self):
        """Lead is ten minutes for long limits and one sixth for short limits."""
        from agent_box import provider_runner as runner
        for limit, lead, delay in (
                (3600, 600, 3000),
                (1800, 300, 1500),
                (600, 100, 500),
                (120, 20, 100),
                (30, 5, 25),
                (0.6, 0.1, 0.5)):
            with self.subTest(limit=limit):
                self.assertAlmostEqual(runner.timeout_notice_lead(limit), lead)
                self.assertAlmostEqual(runner.timeout_notice_delay(limit), delay)
        self.assertEqual(runner.format_limit(3600), "60 minutes")
        self.assertEqual(runner.format_limit(60), "1 minute")
        self.assertEqual(runner.format_limit(90), "90 seconds (1.5 minutes)")
        self.assertEqual(runner.format_limit(30), "30 seconds")
        self.assertEqual(runner.format_limit(1), "1 second")
        self.assertIn("60 minutes", runner.worker_time_limit_note(3600))
        self.assertIn("finished work, remaining work and checks not run", runner.worker_time_limit_note(3600))
        worker_err = runner.timeout_error_message(3600, role="worker")
        for token in ("60 minutes", "workflow.timeout_seconds",
                      "agent-box config > Workflow > Delegation", "kept in the checkout"):
            self.assertIn(token, worker_err)
        self.assertNotIn("kept in the checkout", runner.timeout_error_message(3600, role="reviewer"))
        notice = runner.worker_wrap_up_notice(600)
        for token in ("10 minutes", "Stop starting new work", "Leave edited files consistent", "final report"):
            self.assertIn(token, notice)

    def test_timeout_notice_hook_formats_fire_once_and_never_fail(self):
        """The isolated hook supports both output formats, warns once and never fails a tool call."""
        import subprocess
        import time
        from agent_box import provider_runner as runner

        script = Path(runner.__file__).resolve().parent / "timeout_notice.py"
        with tempfile.TemporaryDirectory() as tmp:
            now = time.monotonic()
            for fmt in ("post_tool_use", "pre_invocation"):
                with self.subTest(fmt=fmt):
                    state = Path(tmp) / f"notice-{fmt}.json"
                    sent = Path(tmp) / f"notice-{fmt}.sent"
                    state.write_text(json.dumps({"notice_at": now + 60, "deadline": now + 120, "sent_path": str(sent)}))
                    argv = [sys.executable, "-B", "-I", "-S", "-X", "utf8", str(script), str(state), fmt]

                    early = subprocess.run(argv, capture_output=True, text=True, timeout=5)
                    self.assertEqual((early.returncode, early.stderr), (0, ""))
                    self.assertEqual(early.stdout, "{}\n" if fmt == "pre_invocation" else "")
                    self.assertFalse(sent.exists())

                    state.write_text(json.dumps({"notice_at": now - 1, "deadline": now + 300, "sent_path": str(sent)}))
                    first = subprocess.run(argv, capture_output=True, text=True, timeout=5)
                    self.assertEqual((first.returncode, first.stderr), (0, ""))
                    data = json.loads(first.stdout)
                    if fmt == "post_tool_use":
                        payload = data["hookSpecificOutput"]
                        self.assertEqual(payload["hookEventName"], "PostToolUse")
                        message = payload["additionalContext"]
                    else:
                        message = data["injectSteps"][0]["ephemeralMessage"]
                    self.assertIn("Stop starting new work", message)
                    self.assertIn("final report", message)
                    self.assertTrue(sent.exists())

                    second = subprocess.run(argv, capture_output=True, text=True, timeout=5)
                    self.assertEqual((second.returncode, second.stderr), (0, ""))
                    self.assertEqual(second.stdout, "{}\n" if fmt == "pre_invocation" else "")

            broken_state = Path(tmp) / "broken.json"
            broken_state.write_text("{corrupt")
            broken = subprocess.run([sys.executable, "-B", "-I", "-S", "-X", "utf8", str(script),
                                     str(broken_state), "post_tool_use"], capture_output=True, text=True, timeout=5)
            self.assertEqual((broken.returncode, broken.stdout, broken.stderr), (0, "", ""))
            missing = subprocess.run([sys.executable, "-B", "-I", "-S", "-X", "utf8", str(script),
                                      str(Path(tmp) / "missing.json"), "pre_invocation"],
                                     capture_output=True, text=True, timeout=5)
            self.assertEqual((missing.returncode, missing.stdout, missing.stderr), (0, "", ""))
            bad_fmt = subprocess.run([sys.executable, "-B", "-I", "-S", "-X", "utf8", str(script),
                                      str(broken_state), "unknown"], capture_output=True, text=True, timeout=5)
            self.assertEqual((bad_fmt.returncode, bad_fmt.stdout, bad_fmt.stderr), (0, "", ""))

    def test_codex_worker_command_trusts_only_its_hook_hash(self):
        """Codex workers trust only their own frozen hook hash and never bypass hook trust globally."""
        import contextlib
        import hashlib
        import shlex
        import stat
        import tomllib
        import agent_box
        from agent_box import config, provider_runner as runner

        def launch(command, **kwargs):
            hooks = [value for value in command if value.startswith("hooks.PostToolUse=")]
            trust = [value for value in command if value.startswith("hooks.state=")]
            self.assertNotIn("--dangerously-bypass-hook-trust", command)
            if role == "worker":
                self.assertEqual(command[-1], "-")
                self.assertEqual((len(hooks), len(trust)), (1, 1))
                hook_cmd = tomllib.loads(hooks[0])["hooks"]["PostToolUse"][0]["hooks"][0]["command"]
                expected_payload = json.dumps(
                    {"event_name": "post_tool_use",
                     "hooks": [{"async": False, "command": hook_cmd, "timeout": 600, "type": "command"}]},
                    sort_keys=True, separators=(",", ":"), ensure_ascii=False,
                )
                expected_hash = "sha256:" + hashlib.sha256(expected_payload.encode("utf-8")).hexdigest()
                parsed_trust = tomllib.loads(trust[0])["hooks"]["state"]
                self.assertEqual(parsed_trust, {
                    "/<session-flags>/config.toml:post_tool_use:0:0": {"trusted_hash": expected_hash},
                })
                argv = shlex.split(hook_cmd)
                self.assertEqual(argv[0], sys.executable)
                self.assertIn("-I", argv)
                self.assertIn("-S", argv)
                self.assertEqual(argv[-1], "post_tool_use")
                hook_script, state_path = Path(argv[-3]), Path(argv[-2])
                self.assertEqual(hook_script.name, "timeout_notice.py")
                self.assertTrue(hook_script.is_file())
                if freeze:
                    self.assertFalse(hook_script.is_relative_to(root.resolve()))
                    self.assertEqual(stat.S_IMODE(hook_script.stat().st_mode), 0o400)
                self.assertEqual(stat.S_IMODE(state_path.stat().st_mode), 0o600)
                state = json.loads(state_path.read_text())
                self.assertAlmostEqual(state["deadline"] - state["notice_at"], 50, places=2)
                if "-o" in command:
                    Path(command[command.index("-o") + 1]).write_text("Done")
                codex_reply(kwargs["stdout"], "Done")
            else:
                self.assertEqual((hooks, trust), ([], []))
                if "-o" in command:
                    Path(command[command.index("-o") + 1]).write_text("Verdict: PASS")
                codex_reply(kwargs["stdout"], "Verdict: PASS")
            return unittest.mock.Mock(returncode=0, pid=None)

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "repo"
            root.mkdir()
            fake_pkg = root / "agent_box"
            fake_pkg.mkdir()
            source_hook = Path(runner.__file__).resolve().parent / "timeout_notice.py"
            (fake_pkg / "timeout_notice.py").write_bytes(source_hook.read_bytes())
            with (patch.object(config, "effective_config", return_value=config.Config()),
                  patch.object(runner, "WORKFLOW_STATE", Path(tmp) / "state"),
                  patch.object(runner.subprocess, "Popen", side_effect=launch)):
                for role, assignment, freeze in (("worker", None, True),
                                                 ("worker", {"writes": ["a.txt"]}, False),
                                                 ("scout", None, False),
                                                 ("reviewer", None, False)):
                    with (self.subTest(role=role, assignment=assignment),
                          patch.object(agent_box, "__path__", [str(fake_pkg)]) if freeze else contextlib.nullcontext()):
                        route = dict(provider="codex", model="fixture", effort="high",
                                     **({"assignment": assignment} if assignment else {}))
                        runner.run(route, role, root, "brief", timeout=300)

    def test_profile_timeout_notice_hooks_for_minimax_and_antigravity(self):
        """MiniMax and Antigravity write private-profile worker hooks only, with matching output formats."""
        import shlex
        import stat
        import agent_box
        from agent_box import paths, provider_runner as runner

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "repo"
            root.mkdir()
            fake_pkg = root / "agent_box"
            fake_pkg.mkdir()
            source_hook = Path(runner.__file__).resolve().parent / "timeout_notice.py"
            (fake_pkg / "timeout_notice.py").write_bytes(source_hook.read_bytes())
            private = Path(tmp) / "private"
            profile = private / "profile"
            profile.mkdir(parents=True)
            paths.agy_config_dir(profile).mkdir(parents=True)

            with patch.object(agent_box, "__path__", [str(fake_pkg)]):
                self.assertIsNone(runner.write_time_notice_hook("mcode", "scout", profile, private, root))
                self.assertFalse((profile / "hooks.json").exists())
                self.assertIsNone(runner.write_time_notice_hook("agy", "reviewer", profile, private, root))
                self.assertFalse(paths.agy_hooks_path(profile).exists())

                mcode_state = runner.write_time_notice_hook("mcode", "worker", profile, private, root)
                mcode_hooks = json.loads((profile / "hooks.json").read_text())
                self.assertTrue(mcode_hooks["enabled"])
                entry = mcode_hooks["hooks"]["PostToolUse"][0]
                self.assertEqual(entry["matcher"], "*")
                hook = entry["hooks"][0]
                self.assertEqual((hook["type"], hook["timeout"]), ("command", 5))
                argv = shlex.split(hook["command"])
                self.assertEqual(argv[-2:], [str(mcode_state), "post_tool_use"])
                self.assertFalse(Path(argv[-3]).is_relative_to(root.resolve()))
                self.assertEqual(stat.S_IMODE(Path(argv[-3]).stat().st_mode), 0o400)

                agy_state = runner.write_time_notice_hook("agy", "worker", profile, private, root)
                agy_hooks = json.loads(paths.agy_hooks_path(profile).read_text())
                self.assertTrue(agy_hooks["agent-box-time"]["enabled"])
                agy_hook = agy_hooks["agent-box-time"]["PreInvocation"][0]
                self.assertEqual(agy_hook["type"], "command")
                self.assertEqual(shlex.split(agy_hook["command"])[-2:], [str(agy_state), "pre_invocation"])

    def test_scope_notice_state_is_configured_only_for_non_hook_scoped_workers(self):
        """Only scoped workers without a hook or stream-json notice get timeout_notice in scope.json."""
        from agent_box import agy_launch, config, freehand, freehand_launch, mcode_launch, provider_runner as runner, role_tools
        from test_agy_workflow import ROUTE, USAGE, events as agy_events
        from test_mcode_workflow import events as mcode_events, stream as mcode_stream

        seen = {}

        def fake_managed(route, role, api_config, private, env, root, read_paths, **kwargs):
            server, failed = role_tools.server(route, role, private, root, read_paths, config=api_config)
            scope = json.loads(Path(server["args"][-1]).read_text())
            notice_path = private / "timeout-notice.json"
            seen[provider] = (scope.get("timeout_notice"), notice_path)
            if provider == "mcode":
                return [provider], env, private, {"modelId": "fixture"}, role_tools.names(role), failed
            if provider == "agy":
                return [provider], env, Path("/private/work"), ROUTE["model"], {t["name"] for t in role_tools.tools(role)}, failed
            return [provider], env, private / "work", "fixture", {t["name"] for t in role_tools.tools(role)}, failed

        def launch(command, **kwargs):
            output = kwargs["stdout"]
            notice_key, notice_path = seen[provider]
            self.assertTrue(notice_path.is_file())
            if provider == "mcode":
                rows = mcode_events({"modelId": "fixture"}, "Done")
                output.buffer.write(mcode_stream([dict(row, sequence=i) for i, row in enumerate(rows, 1)]))
            elif provider == "agy":
                step = dict(step_type="agent_response", step_index=1, state="DONE")
                result = dict(status="SUCCESS", response="Done", num_turns=1, usage=USAGE)
                output.buffer.write(agy_events(steps=[step], result=result).read())
            else:
                private = notice_path.parent
                session = private / "profile" / "sessions" / "sess1"
                rows = [
                    {"type": "session", "schema": 1, "resumed": False, "version": freehand.IMAGE_VERSION,
                     "id": "sess1", "path": str(session)},
                    {"type": "model_call", "turn": 1},
                    {"type": "result", "session": str(session), "model": "fixture", "summary": "Done",
                     "status": "done", "usage": {"input_tokens": 1, "output_tokens": 1, "cached_tokens": 0,
                                                 "cache_write_tokens": 0, "model_calls": 1, "tool_calls": 0, "cost_usd": 0}},
                ]
                output.write("".join(json.dumps(row) + "\n" for row in rows))
            return unittest.mock.Mock(returncode=0, pid=None)

        with (tempfile.TemporaryDirectory() as tmp,
              patch.object(config, "effective_config", return_value=config.Config()),
              patch.object(runner, "WORKFLOW_STATE", Path(tmp) / "state"),
              patch.object(agy_launch, "managed", side_effect=fake_managed),
              patch.object(mcode_launch, "managed", side_effect=fake_managed),
              patch.object(freehand_launch, "managed", side_effect=fake_managed),
              patch.object(runner.subprocess, "Popen", side_effect=launch)):
            root = Path(tmp) / "repo"
            root.mkdir()
            for provider, model in (("mcode", "minimax/MiniMax-M3"), ("agy", ROUTE["model"]), ("freehand", "fixture")):
                route = {"provider": provider, "model": model, "effort": "default", "assignment": {"writes": ["a.txt"]}}
                runner.run(route, "worker", root, "brief", timeout=300)
                notice_key, notice_path = seen[provider]
                if provider == "freehand":
                    self.assertEqual(notice_key, str(notice_path))
                else:
                    self.assertIsNone(notice_key)

    def test_claude_worker_stream_json_timing_notice_and_timeout(self):
        """Claude workers stream input/output, receive one wrap-up notice and close stdin after result."""
        from agent_box import config, provider_runner as runner

        for role in ("scout", "reviewer", "sync"):
            cmd = runner.build_command({"provider": "claude", "model": "haiku", "effort": "high"},
                                       role, Path("/tmp"), None)
            self.assertEqual(cmd[cmd.index("--output-format") + 1], "json")
            self.assertNotIn("--input-format", cmd)
        worker_cmd = runner.build_command({"provider": "claude", "model": "haiku", "effort": "high"},
                                          "worker", Path("/tmp"), None)
        self.assertEqual(worker_cmd[worker_cmd.index("--input-format") + 1], "stream-json")
        self.assertEqual(worker_cmd[worker_cmd.index("--output-format") + 1], "stream-json")
        self.assertIn("--verbose", worker_cmd)

        fast_script = (
            "import json, sys\n"
            "first = json.loads(sys.stdin.readline())\n"
            "assert first == {'type': 'user', 'message': {'role': 'user', 'content': 'brief'}}\n"
            "print(json.dumps({'type': 'assistant', 'message': {'content': 'working'}}), flush=True)\n"
            "print(json.dumps({'type': 'result', 'subtype': 'success', 'result': 'Finished early', "
            "'usage': {'input_tokens': 7, 'output_tokens': 3}}), flush=True)\n"
            "assert sys.stdin.readline() == ''\n"
        )
        noticed_script = (
            "import json, select, sys\n"
            "first = json.loads(sys.stdin.readline())\n"
            "assert first['type'] == 'user'\n"
            "second = json.loads(sys.stdin.readline())\n"
            "text = second['message']['content']\n"
            "assert 'Time limit notice:' in text and 'Stop starting new work' in text\n"
            "assert not select.select([sys.stdin], [], [], 0.05)[0]\n"
            "print(json.dumps({'type': 'result', 'subtype': 'success', 'result': 'Wrapped up', "
            "'usage': {'input_tokens': 11, 'output_tokens': 5}}), flush=True)\n"
            "assert sys.stdin.readline() == ''\n"
        )
        ignore_script = (
            "import json, sys, time\n"
            "log = open(sys.argv[1], 'w', encoding='utf-8')\n"
            "for _ in range(2):\n"
            "    log.write(sys.stdin.readline()); log.flush()\n"
            "time.sleep(30)\n"
        )
        large_script = (
            "import json, sys\n"
            "sys.stdin.readline()\n"
            "for i in range(10):\n"
            "    print(json.dumps({'type': 'assistant', 'text': 'x' * 300, 'i': i}), flush=True)\n"
            "print(json.dumps({'type': 'result', 'subtype': 'success', 'result': 'Large ok', "
            "'usage': {'input_tokens': 19, 'output_tokens': 2}}), flush=True)\n"
            "assert sys.stdin.readline() == ''\n"
        )

        popen = runner.subprocess.Popen
        route = {"provider": "claude", "model": "haiku", "effort": "high"}
        with (tempfile.TemporaryDirectory() as tmp,
              patch.object(config, "effective_config", return_value=config.Config()),
              patch.object(runner, "WORKFLOW_STATE", Path(tmp) / "state")):
            root = Path(tmp) / "repo"
            root.mkdir()
            log_path = Path(tmp) / "received.jsonl"

            for name, script, args, timeout, expected in (
                    ("fast", fast_script, [], 10, ("Finished early", 7)),
                    ("noticed", noticed_script, [], 3.0, ("Wrapped up", 11))):
                with (self.subTest(name=name),
                      patch.object(runner.subprocess, "Popen",
                                   side_effect=lambda command, _s=script, _a=args, **kw: popen(
                                       [sys.executable, "-c", _s, *_a], **kw))):
                    diagnostics = {}
                    report = runner.run(route, "worker", root, "brief", timeout=timeout, diagnostics=diagnostics)
                    self.assertEqual(report, expected[0])
                    self.assertEqual(diagnostics["usage"]["input_tokens"], expected[1])

            with (patch.object(runner.subprocess, "Popen",
                               side_effect=lambda command, **kw: popen(
                                   [sys.executable, "-c", ignore_script, str(log_path)], **kw)),
                  self.assertRaises(runner.ProviderFailure) as caught):
                runner.run(route, "worker", root, "brief", timeout=1.2)
            self.assertEqual(caught.exception.category, "timeout")
            for token in ("1.2 seconds", "workflow.timeout_seconds",
                          "agent-box config > Workflow > Delegation", "kept in the checkout"):
                self.assertIn(token, str(caught.exception))
            lines = log_path.read_text(encoding="utf-8").splitlines()
            self.assertEqual(len(lines), 2)
            self.assertIn("Time limit notice:", json.loads(lines[1])["message"]["content"])

            with (patch.object(runner, "RESPONSE_LIMIT", 512),
                  patch.object(runner.subprocess, "Popen",
                               side_effect=lambda command, **kw: popen(
                                   [sys.executable, "-c", large_script], **kw))):
                diagnostics = {}
                self.assertEqual(runner.run(route, "worker", root, "brief", timeout=10, diagnostics=diagnostics),
                                 "Large ok")
                self.assertEqual(diagnostics["usage"]["input_tokens"], 19)

