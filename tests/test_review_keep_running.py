"""Managed review receipts outlive a lost command, including anonymous Codex replies."""
import json
import multiprocessing
import os
from pathlib import Path
import select
import shlex
import signal
import sys
import time
from unittest.mock import patch

from agent_box import config, mcode_launch, provider_runner, workflow, workflow_state
from agent_box.errors import AgentBoxError
from workflow_fixtures import BINDING, WorkflowCase, candidate


# A real subprocess talks to the assigned scope server. Require the supervisor
# to deliver the tools even when the waiting command has already disappeared.
CODEX = r"""
import json, os, subprocess, sys, time, tomllib
from pathlib import Path

base = Path(__file__).parent
mode = (base / "mode").read_text()
probe = sys.argv[1:] == ["--version"]
if not probe:
    with (base / "calls").open("a") as calls:
        print(os.getpid(), file=calls)
    sys.stdin.read()
    print(json.dumps({"type": "turn.started"}), flush=True)
if probe or mode not in ("fallback", "repair"):
    (base / "active").touch()
    deadline = time.monotonic() + 20
    while not (base / "finish").exists():
        assert time.monotonic() < deadline
        time.sleep(.01)
if probe:
    print("0.9.2")
    sys.exit()

if mode not in ("unread", "fallback"):
    settings = "\n".join(arg for arg in sys.argv if arg.startswith(("mcp_servers.scope.command=", "mcp_servers.scope.args=")))
    server = tomllib.loads(settings)["mcp_servers"]["scope"]
    package = Path(json.loads(Path(server["args"][-1]).read_text())["paths"][0])
    entries = [*sorted(package.glob("page-*.txt")), package / "changed-paths.txt", package / "full.diff"]
    calls = [dict(id=i, method="tools/call", params=dict(name="inspect_path", arguments=dict(entry=str(path))))
             for i, path in enumerate(entries)]
    subprocess.run([server["command"], *server["args"]], check=True, text=True, stdout=subprocess.DEVNULL,
                   input="".join(json.dumps(call) + "\n" for call in calls), timeout=10)

report = "Verdict: PASS\n"
if mode == "findings":
    report = "Verdict: NEEDS_WORK\n- [HIGH] edit.py:1 — first\n- [LOW] edit.py:2 — second\n"
elif mode in ("malformed", "repair"):
    report = "No verdict."
print(json.dumps(dict(type="item.completed", item=dict(type="agent_message", text=report))))
if mode != "incomplete":
    print(json.dumps(dict(type="turn.completed")))
if "-o" in sys.argv:
    Path(sys.argv[sys.argv.index("-o") + 1]).write_text(report)
if mode == "failed":
    sys.exit(1)
"""


class KeepRunningReviewTests(WorkflowCase):
    def setUp(self):
        super().setUp()
        self.base = Path(self.directory.name)
        self.config.workflow.review.policy = "always"
        (self.root / "edit.py").write_text("a = 1\nb = 2\n")
        workflow.gw.git(self.root, "add", "edit.py")
        workflow.gw.git(self.root, "commit", "-m", "review fixture")
        cli = self.base / "fixture-codex"
        cli.write_text(f"#!{sys.executable}\n" + CODEX)
        cli.chmod(0o700)
        self.selected = {**candidate("codex", "fixture", "high"), "fallbacks": []}
        self.enterContext(patch.object(workflow, "candidates", return_value=self.selected))
        self.enterContext(patch.object(config, "effective_config", return_value=self.config))
        self.enterContext(patch.object(provider_runner.shutil, "which",
                                       side_effect=lambda name, path=None: str(cli) if name in ("codex", "mcode") else name))
        self.enterContext(patch.object(provider_runner, "SESSION_TEMP_ROOT", self.base))
        self.enterContext(patch.dict(os.environ, CODEX_API_KEY="fixture-only"))

    def wait_until(self, ready):
        deadline = time.monotonic() + 15
        while not ready():
            self.assertLess(time.monotonic(), deadline, "Timed out waiting for review fixture")
            time.sleep(.01)

    def launch(self, mode="pass", *, keep=True, closed=()):
        (self.base / "mode").write_text(mode)
        reader, writer = os.pipe()
        self.output = self.enterContext(os.fdopen(reader, "rb"))

        def command():
            os.setsid()
            signal.signal(signal.SIGINT, signal.SIG_IGN)
            # Leave a third reference open as an agent launcher might.
            os.dup2(writer, 1)
            os.dup2(writer, 2)
            for fd in closed:
                os.close(fd)
            flags = ["--keep-running"] if keep else []
            raise SystemExit(workflow.main(["review", "1", "--managed", *flags]))

        self.command = multiprocessing.get_context("fork").Process(target=command)
        self.command.start()
        os.close(writer)
        self.addCleanup(self.release)
        self.wait_until(lambda: (self.base / "active").exists() or self.command.exitcode is not None)
        if self.command.exitcode is not None:
            self.fail(self.output.read().decode())
        return workflow.read_review_state(self.root, BINDING, self.task)["pending"]

    def release(self):
        (self.base / "finish").touch()
        self.command.join(15)
        self.assertIsNotNone(self.command.exitcode)

        def finished():
            try:
                with workflow_state.lock(self.root, "review", task=self.task.id):
                    return True
            except workflow_state.BusyWorkflowLock:
                return False
        self.wait_until(finished)

    def lose_waiter(self, number=signal.SIGTERM):
        os.killpg(self.command.pid, number)
        self.command.join(5)
        self.assertEqual(self.command.exitcode, -number)
        self.assertTrue(select.select([self.output], [], [], 1)[0], "Reviewer retained the caller's output pipe")
        self.assertEqual(self.output.read(1), b"")

    def test_late_findings_reconcile_once_after_waiter_group_termination(self):
        """Even with stdin closed the supervisor must retain the lock, serve reads and save a late reply."""
        round_id = self.launch("findings", closed=(0,))
        self.lose_waiter()
        command = workflow.reconcile_command(self.task, round_id)
        review = self.run_workflow("inspect", "1")["review"]
        self.assertEqual(review["pending_round"]["status"], "running")
        pid = (self.base / "calls").read_text().strip()
        inherited = [fd.readlink().name for fd in Path(f"/proc/{pid}/fd").iterdir() if int(fd.name) > 2]
        self.assertEqual(inherited, [f"review-{workflow_state.family_lock_key(self.task.id)}.lock"])
        self.assertEqual(review["result_command"], command)
        lookup = ("review-result", "1", "--round=" + round_id)
        with self.assertRaisesRegex(AgentBoxError, "still running.*" + command):
            self.run_workflow(*lookup)
        with self.assertRaisesRegex(AgentBoxError, "Another local review"):
            self.run_workflow("review", "1", "--managed")
        self.release()
        self.assertEqual(self.run_workflow("inspect", "1")["review"]["result_command"], command)
        with self.assertRaisesRegex(AgentBoxError, "already saved"):
            self.run_workflow("review", "1", "--managed")
        saved = self.run_workflow(*lookup)
        self.assertEqual(saved["reconciliation"]["status"], "saved")
        self.assertEqual(saved["verdict"], "NEEDS_WORK")
        self.assertEqual(saved["findings"], {"HIGH": 1, "LOW": 1})
        self.assertEqual(saved["raw_streams"], "temporary")
        self.assertNotIn("stream_path", saved)
        for _ in range(2):
            result = self.run_workflow(*lookup, "--reconcile")
            self.assertEqual(result["reconciliation"]["status"], "applied")
            self.assertEqual(result["review_budget"]["used"], 1)
        self.assertEqual(len((self.base / "calls").read_text().splitlines()), 1)

    def test_killed_waiter_cannot_approve_a_new_commit(self):
        """A later PASS is useful history, even when a different head needs review."""
        with patch.dict(os.environ, CODEX_API_KEY=""):
            round_id = self.launch()
        self.lose_waiter(signal.SIGKILL)
        workflow.gw.git(self.root, "commit", "--allow-empty", "-m", "new head")
        self.release()
        result = self.run_workflow("review-result", "1", "--round=" + round_id, "--reconcile")
        self.assertTrue((Path(result["stream_path"]) / "1" / "result.json").exists())
        self.assertEqual((result["verdict"], result["reconciliation"]["status"]), ("PASS", "stale"))
        self.assertNotIn("review", workflow.read_evidence(self.root, self.task))

    def test_healthy_waiter_returns_the_applied_verdict(self):
        """A foreground caller still gets the complete JSON result on its original command."""
        round_id = self.launch()
        self.release()
        result = json.load(self.output)
        self.assertEqual(self.command.exitcode, 0)
        self.assertEqual((result["round"], result["verdict"]), (round_id, "PASS"))
        self.assertEqual(result["reconciliation"]["status"], "applied")
        self.assertEqual(result["review_budget"]["used"], 1)
        self.assertFalse(self.delegation_input(result).exists())

    def test_foreground_failure_keeps_provider_diagnostics(self):
        """Closed stdin and stderr must leave the anonymous error file usable by both processes."""
        self.launch("failed", closed=(0, 2))
        self.release()
        result = json.load(self.output)
        self.assertEqual(self.command.exitcode, 2)
        self.assertIn("no attempt spent", result["error"])
        self.assertEqual(result["failures"][0]["category"], "provider-error")
        self.assertNotIn("fixture-only", str(result))

    def test_selection_can_still_return_a_native_handoff(self):
        """An automatic native choice needs its complete input and no detached process."""
        self.selected.update(candidate("claude", "m", "high"))
        with patch.object(workflow.review_supervisor, "run", side_effect=AssertionError("unexpected fork")):
            opened = self.run_workflow("review", "1", "--keep-running")
            self.assertEqual(opened["launch"], "native")
            self.assertTrue(self.delegation_input(opened).exists())
            recorded = self.native_result(round_id=opened["round"])
            self.assertEqual(recorded["reconciliation"]["status"], "applied")

    def test_native_retries_keep_the_managed_wait_policy(self):
        """A fallback after either native launch must preserve the caller's scope and supervision."""
        self.selected.update(candidate("claude", "m", "high"))
        self.config.workflow.review.models.append(candidate("codex", "backup", "high"))
        self.config.workflow.review.other_vendor_first = True
        for flags in ((), ("--native",)):
            with self.subTest(flags=flags):
                opened = self.run_workflow("review", "1", *flags, "--author", "codex", "--keep-running",
                                           "--brief", str(self.review_brief), "--whole-diff")
                for key, pending in (("managed_retry", None), ("fallback_command", opened["round"])):
                    command = shlex.split(opened[key])
                    self.assertEqual(command.count("--keep-running"), 1)
                    retry = workflow.parser().parse_args(command[2:])
                    self.assertTrue(retry.managed and retry.whole_diff)
                    pinned = retry.retry_model and workflow.model_spec(retry.retry_model)
                    self.assertEqual(pinned, "claude:m:high" if key == "managed_retry" else None)
                    self.assertEqual((retry.brief, retry.author, retry.round), (str(self.review_brief), ["codex"], pending))
                self.native_result(round_id=opened["round"])

    def assert_cancelled(self, number, *, keep):
        self.selected["fallbacks"] = [candidate("codex", "backup", "high")]
        round_id = self.launch(keep=keep)
        os.killpg(self.command.pid, number)
        self.command.join(10)
        self.assertEqual(self.command.exitcode, 2)
        self.assertEqual(json.load(self.output)["failures"][0]["category"], "interrupted")
        state = workflow.read_review_state(self.root, BINDING, self.task)
        self.assertEqual((state["abandoned_round"], state["used"], state["failures"]), (round_id, 0, 0))
        self.assertEqual(len((self.base / "calls").read_text().splitlines()), 1)
        with self.assertRaisesRegex(AgentBoxError, "abandoned"):
            self.run_workflow("review-result", "1", "--round=" + round_id, "--reconcile")

    def test_ctrl_c_cancels_an_active_kept_review(self):
        """The foreground process group can still explicitly stop its detached reviewer."""
        self.assert_cancelled(signal.SIGINT, keep=True)

    def test_default_sigterm_still_cancels(self):
        """A caller that did not opt in keeps ordinary cancellation on termination."""
        self.assert_cancelled(signal.SIGTERM, keep=False)

    def pause_setup(self, *, repair=False):
        prepare = provider_runner.managed_environment

        def pause(env):
            if not repair or (self.base / "calls").exists():
                (self.base / "active").touch()
                self.wait_until((self.base / "finish").exists)
            return prepare(env)

        return patch.object(provider_runner, "managed_environment", side_effect=pause)

    def test_waiter_loss_during_provider_setup_prevents_dispatch(self):
        """The reservation can exist before a provider has started any paid work."""
        with self.pause_setup():
            round_id = self.launch()
            self.lose_waiter()
            self.release()
        self.assertFalse((self.base / "calls").exists())
        state = workflow.read_review_state(self.root, BINDING, self.task)
        self.assertEqual((state["abandoned_round"], state["used"], state["failures"]), (round_id, 0, 0))

    def test_waiter_loss_during_repair_setup_preserves_invalid_answer(self):
        """An undispatched restatement cannot erase the original malformed review."""
        with self.pause_setup(repair=True):
            self.assert_unanswered("repair", 1)

    def test_waiter_loss_during_fallback_probe_preserves_invalid_answer(self):
        """An unread PASS counts once even if the next CLI is still checking its version at waiter loss."""
        with patch.object(mcode_launch, "builtin", return_value=("fixture", {})):
            self.assert_unanswered("fallback", 1, fallback=candidate("mcode", "minimax/MiniMax-M4", "high"))

    def assert_unanswered(self, mode, streak, *, fallback=None):
        self.selected["fallbacks"] = [fallback or candidate("codex", "backup", "high")]
        round_id = self.launch(mode)
        self.lose_waiter()
        self.release()
        with self.assertRaisesRegex(AgentBoxError, "ended without a verdict"):
            self.run_workflow("review-result", "1", "--round=" + round_id, "--reconcile")
        state = workflow.read_review_state(self.root, BINDING, self.task)
        self.assertEqual((state["used"], state["failures"]), (0, streak))
        self.assertEqual(len((self.base / "calls").read_text().splitlines()), 1)

    def test_late_pass_without_required_reading_is_rejected(self):
        """A successful turn cannot replace missing delivery evidence."""
        self.assert_unanswered("unread", 1)

    def test_lost_waiter_never_points_to_an_older_pass(self):
        """Lookup must describe the missing response even with a usable older receipt."""
        self.native_round()
        earlier = self.native_result()
        round_id = self.launch("failed")
        self.lose_waiter()
        self.release()
        review = self.run_workflow("inspect", "1")["review"]
        self.assertEqual(review["last_result"]["round"], earlier["round"])
        self.assertEqual(review["result_command"], f"agent-box workflow review-result 1 --round={round_id}")
        self.assertEqual(review["budget"]["used"], 1)
        with self.assertRaisesRegex(AgentBoxError, "ended without a verdict"):
            self.run_workflow("review-result", "1")

    def test_late_incomplete_turn_never_becomes_a_receipt(self):
        """A final agent message without a completed turn cannot approve a revision."""
        self.assert_unanswered("incomplete", 0)

    def test_late_format_failure_cannot_dispatch_a_repair_or_fallback(self):
        """Once the waiter exits, even a repair would be a new provider request."""
        self.assert_unanswered("malformed", 1)
