"""Workflow-controlled deliveries refuse whole payloads before their consumer sees them."""
import contextlib
import hashlib
import io
import json
import os
from pathlib import Path
import re
import shlex
import signal
from unittest.mock import patch

from agent_box import plan_sync, provider_runner, text_delivery, text_summary, workflow, workflow_state
from agent_box.errors import AgentBoxError
from agent_box.tracker.core import Task
from agent_box.workflow_behavior import instructions
from test_text_delivery import delivered_bytes
from workflow_fixtures import BINDING, WorkflowCase, answer, candidate, install_profiles, managed_runner


def payload_of(prompt):
    return json.JSONDecoder().raw_decode(prompt.split("Delegation handoff:\n", 1)[1])[0]


def required_reading(prompt):
    """The paged required reading a reviewer follows from its handoff, reassembled exactly."""
    return delivered_bytes(payload_of(prompt)["required_reading"]).decode()


class WorkflowTextDeliveryTests(WorkflowCase):
    def setUp(self):
        super().setUp()
        self.sync_scope = plan_sync.tracker_scope(self.root, BINDING, self.adapter)
        # A smaller explicit user limit must remain effective when package defaults grow.
        self.config.workflow.text_max_bytes = 65536
        for role in ("worker", "scout", "sync"):
            self.config.workflow.role(role).models = [candidate("codex", "fixture", "high")]
        install_profiles(self.config)
        self.config.workflow.review.policy = "always"
        self.config.workflow.review.incremental = "off"
        self.adapter.subtree.return_value = ["1"]
        usage = patch.object(workflow, "usage_snapshot", return_value={})
        usage.start()
        self.addCleanup(usage.stop)

    def test_all_assignment_routes_refuse_before_launch_pages_or_round_reservation(self):
        """An empty brief cannot shrink mandatory inputs or justify a paid launch."""
        self.config.workflow.text_max_bytes = 64
        for command in (("delegate", "1", "--role", "worker", "--brief", str(self.review_brief)),
                        ("delegate", "1", "--role", "scout", "--brief", str(self.review_brief)),
                        ("review", "1"), ("sync", "1")):
            for native in ((), ("--native",)):
                with self.subTest(command=command, native=native), patch.object(workflow, "run") as run:
                    with self.assertRaisesRegex(AgentBoxError, "TEXT_LIMIT_EXCEEDED.*UTF-8 bytes.*text_max_bytes=64") as error:
                        self.run_workflow(*command, *native)
                    self.assertNotIn("cut at least", str(error.exception))
                    run.assert_not_called()
                    self.assertFalse(text_delivery.WORKFLOW_TEXTS.exists())
                    self.assertFalse(workflow.read_review_state(self.root, BINDING, self.task).get("pending"))
                    self.assertIsNone(plan_sync.last_result(self.root, self.task, self.sync_scope))

    def test_scoped_prompt_overflow_stops_before_launch_without_a_brief_cut(self):
        """Required tool instructions can exceed the budget even when the caller supplies no notes."""
        selected = dict(candidate("codex", "fixture", "high"),
                        fallbacks=[candidate("mcode", "minimax/MiniMax-M3", "default")])
        with (patch.object(workflow, "candidates", return_value=selected),
              patch.object(workflow, "preflight"), patch.object(workflow, "run") as run,
              patch("agent_box.role_tools.role_prompt", return_value="ü" * 33000)):
            before = workflow.read_review_state(self.root, BINDING, self.task)
            commands = (("review", "1"), ("sync", "1"),
                        ("delegate", "1", "--role", "worker", "--write-path", ".", "--brief", str(self.review_brief)))
            for command in commands:
                with self.subTest(command=command), self.assertRaisesRegex(AgentBoxError, "TEXT_LIMIT_EXCEEDED.*codex") as error:
                    self.run_workflow(*command, "--managed")
                self.assertNotIn("cut at least", str(error.exception))
                run.assert_not_called()
                self.assertEqual(workflow.read_review_state(self.root, BINDING, self.task), before)
                self.assertIsNone(plan_sync.last_result(self.root, self.task, self.sync_scope))

    def test_mandatory_review_overflow_precedes_candidate_selection(self):
        """A mandatory handoff that cannot fit on any route must leave the balance turn unused."""
        self.task.description = "é" * 33000
        for flags in ((), ("--managed",)):
            with self.subTest(flags=flags), patch.object(workflow, "candidates", wraps=workflow.candidates) as select:
                with self.assertRaisesRegex(AgentBoxError, "TEXT_LIMIT_EXCEEDED.*including evidence"):
                    self.run_workflow("review", "1", *flags)
                select.assert_not_called()

    def test_a_brief_no_scout_can_summarize_leaves_the_balance_turn_unused(self):
        """Selection advances the rotation, so a launch that must be refused has to stop before it."""
        self.config.workflow.scout.models = []
        self.review_brief.write_text("x" * 70000)
        for args in (("review", "1"), ("delegate", "1", "--role", "worker")):
            with self.subTest(args=args), patch.object(workflow, "candidates") as select, \
                    self.assertRaisesRegex(AgentBoxError, "TEXT_LIMIT_EXCEEDED.*scout.models is empty"):
                self.run_workflow(*args, "--managed", "--brief", str(self.review_brief))
            select.assert_not_called()

    def test_a_commit_made_during_the_brief_summary_cancels_the_review(self):
        """The summary takes minutes; a verdict on the old head could never be recorded."""
        self.review_brief.write_text("x" * 70000)

        def summarize(route, role, *args, **kwargs):
            self.assertEqual(role, "scout")
            workflow.gw.git(self.root, "commit", "--allow-empty", "-m", "Move during the summary")
            return "Brief summary."

        for route in ("--managed", "--native"):
            with self.subTest(route=route), patch.object(workflow, "run", side_effect=summarize) as run, \
                    self.assertRaisesRegex(AgentBoxError, "Code or base changed before review"):
                self.run_workflow("review", "1", route, "--brief", str(self.review_brief))
            run.assert_called_once()
            self.assertFalse(workflow.read_review_state(self.root, BINDING, self.task).get("pending"))

    def test_unsupported_managed_provider_cannot_spend_a_brief_summary(self):
        """A CLI that cannot start must be refused before the scout receives the notes."""
        self.review_brief.write_text("x" * 70000)
        for role in ("worker", "scout", "reviewer"):
            args = ("review", "1") if role == "reviewer" else ("delegate", "1", "--role", role)
            failure = provider_runner.ProviderFailure("unsupported version", "unsupported", stage="preflight")
            with (self.subTest(role=role), patch.object(workflow, "preflight", side_effect=failure),
                  patch.object(workflow, "run", return_value="Brief summary.") as run):
                with self.assertRaisesRegex(AgentBoxError, "unsupported version"):
                    self.run_workflow(*args, "--managed", "--brief", str(self.review_brief))
                run.assert_not_called()

    def test_oversized_brief_can_still_reach_an_available_worker_fallback(self):
        """An unavailable opener must not block a summary that a configured backup can use."""
        self.config.workflow.worker.models.append(candidate("claude", "backup", "high"))
        self.review_brief.write_text("x" * 70000)
        missing = provider_runner.ProviderFailure("wrong CLI version", "unavailable", stage="preflight")
        with (patch.object(workflow, "preflight", side_effect=[missing, None]) as check,
              patch.object(workflow, "run", side_effect=["Brief summary.", missing, "Done."])):
            result = self.run_workflow("delegate", "1", "--role", "worker", "--managed", "--brief", str(self.review_brief))
        self.assertEqual([call.args[0]["model"] for call in check.call_args_list], ["fixture", "backup"])
        self.assertEqual(result["route"]["model"], "backup")
        self.assertEqual(result["failures"][0]["category"], "unavailable")

    def test_the_reviewed_task_counts_with_the_assignment_instead_of_resetting_its_budget(self):
        """Paging related requirements must not let the inline task text escape the delivery limit."""
        self.task.description = "T" * 2000
        prompt_bytes = len(delivered_bytes(self.native_round()["input"]))
        self.native_result()
        # The manifest and handoff repeat absolute evidence paths, whose lengths vary with storage layout.
        self.config.workflow.text_max_bytes = prompt_bytes
        self.task.description += "T"
        for flags in ((), ("--native",)):
            with self.subTest(flags=flags), patch.object(workflow, "run") as run:
                with self.assertRaisesRegex(AgentBoxError, "TEXT_LIMIT_EXCEEDED.*including evidence") as error:
                    self.run_workflow("review", "1", *flags)
                self.assertNotIn("cut at least", str(error.exception))
                run.assert_not_called()
                self.assertFalse(workflow.read_review_state(self.root, BINDING, self.task).get("pending"))

    def test_required_reading_above_its_fixed_bound_refuses_before_a_round_is_reserved(self):
        """Mandatory reading that would crowd out the review stops for a scope decision, not a limit increase."""
        child = Task("2", "1", "Child", parent="1", description="Child rule.\n" * 40)
        self.task.children = ["2"]
        self.adapter.get.side_effect = {"1": self.task, "2": child}.get
        inputs = workflow.WORKFLOW_STATE / workflow_state.family_directory(self.root) / "review-inputs"
        for source in ("descriptions", "instructions"):
            if source == "instructions":
                self.task.children = []
                (self.root / "AGENTS.md").write_text("Rule.\n" * 100)
                workflow.gw.git(self.root, "add", ".")
                workflow.gw.git(self.root, "commit", "-m", "instructions")
            for flags in ((), ("--native",)):
                with self.subTest(source=source, flags=flags), \
                        patch.object(workflow, "REVIEW_READING_MAX_BYTES", 400), patch.object(workflow, "run") as run:
                    with self.assertRaisesRegex(AgentBoxError, "TEXT_LIMIT_EXCEEDED: required review reading.*scope"):
                        self.run_workflow("review", "1", *flags)
                    run.assert_not_called()
                    self.assertFalse(workflow.read_review_state(self.root, BINDING, self.task).get("pending"))
                    self.assertFalse(list(inputs.rglob("*.*")) if inputs.exists() else [])

    def test_reference_mode_preserves_original_reports_and_default_inline_schema(self):
        """The opt-in changes delivery, never the captured report or successful default fields."""
        args = ("delegate", "1", "--role", "scout", "--brief", str(self.review_brief))
        for report in ("Done", "日本語🙂" * 600):
            with patch.object(workflow, "run", return_value=report):
                inline = self.run_workflow(*args)
                result = self.run_workflow(*args, "--output", "reference")
            self.assertEqual(inline["response"], report)
            self.assertNotIn("response_text", inline)
            self.assertEqual(Path(result["response_path"]).read_bytes(), report.encode())
            if len(report.encode()) > text_delivery.PAGE_BYTES:
                self.assertEqual(delivered_bytes(result["response_text"]), report.encode())
                self.assertNotIn(report, result["response"])
            else:
                self.assertEqual(result["response"], report)
                self.assertNotIn("response_text", result)

    def test_reference_pages_a_long_summary_and_retains_the_oversized_report(self):
        """A summary can still overflow the reader even when it fits the delivery limit."""
        report = "Original evidence. " * 4000
        summary = "Verified finding. " * 300
        with patch.object(workflow, "run", side_effect=[report, summary]):
            result = self.run_workflow("delegate", "1", "--role", "worker", "--brief", str(self.review_brief),
                                       "--managed", "--output", "reference")
        self.assertGreater(result["response_text"]["pages"], 1)
        self.assertTrue(delivered_bytes(result["response_text"]).endswith(summary.encode()))
        self.assertEqual(Path(result["response_path"]).read_text(), report)

    def test_summary_scout_retains_speed_diagnostics_outside_the_text_budget(self):
        """Skip a disabled Fast model and keep the next scout's default-speed warning beside its answer."""
        from test_external_config import external_config

        self.config.agents.external_apis = external_config().agents.external_apis
        self.config.agents.external_apis["deepseek"].claude.env["CLAUDE_CODE_DISABLE_FAST_MODE"] = "1"
        self.config.workflow.scout.models[:0] = [
            dict(candidate(cli, "external-small", "high"), api_provider="deepseek", speed="fast")
            for cli in ("claude", "freehand")]
        report = "x" * 70000
        prefix = f"Scout summary of worker report ({len(report)} source UTF-8 bytes; original retained):\n\n"
        answer = "y" * (self.config.workflow.text_max_bytes - len(prefix))

        def run(route, role, *args, **kwargs):
            if role == "worker":
                return report
            if route["provider"] == "claude":
                return provider_runner.run(route, role, *args, **kwargs)
            return answer

        with (patch("agent_box.config.effective_config", return_value=self.config),
              patch.object(workflow, "run", side_effect=run)):
            result = self.run_workflow("delegate", "1", "--role", "worker", "--brief", str(self.review_brief),
                                       "--managed", "--output", "inline")
        self.assertEqual(result["response"], prefix + answer)
        self.assertEqual(result["summary"]["route"]["provider"], "freehand")
        self.assertEqual(result["summary"]["route"]["speed"], "inherit")
        self.assertRegex(result["summary"]["warnings"][0], "Freehand Anthropic.*fast.*default speed")
        failure, = result["summary"]["failures"]
        self.assertEqual((failure["provider"], failure["api_provider"], failure["category"], failure["stage"]),
                         ("claude", "deepseek", "unsupported", "preflight"))
        self.assertIn("CLAUDE_CODE_DISABLE_FAST_MODE", failure["reason"])
        self.assertNotIn("private-api-key", json.dumps(failure))
        self.assertNotIn("artifact", failure)

    def test_failed_report_delivery_keeps_worker_and_summary_speed_warnings(self):
        """The CLI must explain both launches and recover the archived answer without printing either report."""
        self.config.workflow.worker.models = [dict(candidate("mcode", "minimax/MiniMax-M4", "low"), speed="standard")]
        self.config.workflow.scout.models = [dict(candidate("agy", "gemini-helium", "high"), speed="fast")]
        report = "private worker report " * 4000
        failure = provider_runner.ProviderFailure("private provider error", "quota")
        failure.diagnostic = {"raw": "private stream"}
        for summary in (failure, None, "", "\ud800", "private summary " * 5000, "Verdict: PASS\nprivate summary"):
            with (self.subTest(summary=str(summary)[:20]), contextlib.redirect_stdout(io.StringIO()) as stdout,
                  patch.object(workflow, "run", side_effect=[report, summary]) as run):
                self.assertEqual(workflow.main(["delegate", "1", "--role", "worker", "--brief", str(self.review_brief)]), 2)
                self.assertEqual(run.call_count, 2)
                error = json.loads(stdout.getvalue())["error"]
                self.assertIn("TEXT_SUMMARY_FAILED", error)
                self.assertRegex(error, "MiniMax Code.*standard.*default speed")
                self.assertRegex(error, "Antigravity.*fast.*default speed")
                self.assertNotIn("private ", error)
                path, = shlex.split(error.split("less -- ")[1])
                self.assertEqual(Path(path).read_text(), report)

    def test_oversized_worker_answer_without_a_scout_is_paged_once_in_both_output_modes(self):
        """A completed worker's last byte must be recoverable without another paid run."""
        report = "!" + "é" * 32768
        self.config.workflow.scout.models = []
        for mode in ("inline", "reference"):
            with (self.subTest(mode=mode), patch.object(workflow, "run", return_value=report) as run,
                  contextlib.redirect_stdout(io.StringIO()) as stdout,
                  contextlib.redirect_stderr(io.StringIO()) as stderr):
                code = workflow.main(["delegate", "1", "--role", "worker", "--brief", str(self.review_brief),
                                      "--managed", "--output", mode])
                self.assertEqual(code, 0)
                run.assert_called_once()
                result = json.loads(stderr.getvalue())
                pages = result["response_text"]
                self.assertEqual(stdout.getvalue().strip(), text_delivery.message(pages))
                self.assertEqual(delivered_bytes(pages), report.encode())
                self.assertEqual(Path(result["response_path"]).read_bytes(), report.encode())
                self.assertNotIn("summary", result)

    def test_fallback_reuses_exact_prepared_input_and_preparation_prunes_expired_records(self):
        """Changing provider cannot reset a delivery's budget or postpone cleanup forever."""
        with patch.object(text_delivery.time, "time", return_value=0):
            old = text_delivery.publish("old", self.config)
        self.config.workflow.scout.models.append(candidate("claude", "fallback", "high"))
        failure = provider_runner.ProviderFailure("unavailable", "fixture missing")
        with patch.object(workflow, "run", side_effect=[failure, "Done"]) as run:
            self.run_workflow("delegate", "1", "--role", "scout", "--brief", str(self.review_brief))
        self.assertEqual(run.call_args_list[0].args[3], run.call_args_list[1].args[3])
        self.assertFalse(Path(old["path"]).exists())

    def test_oversized_review_without_a_scout_applies_the_full_answer_once(self):
        """Findings and the verdict beyond the delivery limit still govern the original round."""
        report = "x" * 65536 + "\n\nVerdict: NEEDS_WORK\n- [HIGH] change.py:1 — Preserve the boundary.\n"
        self.config.workflow.scout.models = []
        with patch.object(workflow, "run", return_value=answer(report)) as run:
            launched = self.run_workflow("review", "1", "--managed")
            lookup = self.run_workflow("review-result", "1")
            reconciled = self.run_workflow("review-result", "1", "--reconcile")
        run.assert_called_once()
        for result in (launched, lookup, reconciled):
            self.assertEqual(result["reconciliation"]["status"], "applied")
            self.assertEqual(result["verdict"], "NEEDS_WORK")
            self.assertEqual(result["findings"], {"HIGH": 1})
            self.assertNotIn("summary", result)
            self.assertEqual(delivered_bytes(result["report_text"]), report.encode())
        saved = json.loads(Path(launched["result_path"]).read_text())
        self.assertEqual(saved["output"]["report"]["text"], report)
        self.assertEqual(workflow.read_review_state(self.root, BINDING, self.task)["used"], 1)
        review = workflow.read_evidence(self.root, self.task)["review"]
        self.assertEqual((review["round"], review["verdict"]), (launched["round"], "NEEDS_WORK"))

    def test_oversized_review_cannot_accept_a_new_head(self):
        """The original PASS remains readable after a scope change without accepting unrelated commits."""
        report = "x" * 65536 + "\n\nVerdict: PASS\n"
        self.config.workflow.scout.models = []

        def review(*args, **kwargs):
            workflow.gw.git(self.root, "commit", "--allow-empty", "-m", "new head")
            return answer(report)

        with patch.object(workflow, "run", side_effect=review):
            result = self.run_workflow("review", "1", "--managed")
        self.assertEqual(result["reconciliation"]["status"], "stale")
        self.assertEqual(delivered_bytes(result["report_text"]), report.encode())
        self.assertNotIn("review", workflow.read_evidence(self.root, self.task))

    def test_long_managed_review_report_and_lookup_use_protected_pages(self):
        """A coordinator can write handoffs but cannot replace the review findings it is told to read."""
        store = workflow.WORKFLOW_STATE
        handoff = store / "workspaces" / workflow_state.repository_key(self.root)
        handoff.mkdir(parents=True)
        self.config.workflow.scout.models = []
        for repetitions in (700, 8300):
            report = "Verdict: PASS\n" + "checked\n" * repetitions
            with (self.subTest(repetitions=repetitions), contextlib.chdir(self.root),
                  patch.dict(os.environ, {workflow_state.HANDOFF_DIR_ENV: str(handoff)}),
                  patch.object(workflow, "run", return_value=answer(report))):
                self.assertIsNotNone(workflow_state.checkout_key())
                launched = self.run_workflow("review", "1", "--managed")
                looked_up = self.run_workflow("review-result", "1")
                for result in (launched, looked_up):
                    pages = result["report_text"]
                    self.assertTrue(Path(pages["path"]).is_relative_to(text_delivery.WORKFLOW_TEXTS))
                    self.assertEqual(delivered_bytes(pages), report.encode())

    def test_sync_reference_pages_long_reports_without_changing_the_receipt(self):
        """Reference output must retain the exact report for later recovery."""
        report = "日本語" * 700 + "\nSync: UNCHANGED\n"
        with patch.object(workflow, "run", return_value=report), \
                contextlib.redirect_stdout(io.StringIO()) as stdout:
            self.assertEqual(workflow.main(["sync", "1", "--output", "reference"]), 0)
        result = json.loads(stdout.getvalue())
        self.assertEqual(delivered_bytes(result["report_text"]), report.encode())
        self.assertEqual(plan_sync.last_result(self.root, self.task, self.sync_scope)["report"], report)

    def test_oversized_sync_without_a_scout_is_paged_and_inspectable_in_both_output_modes(self):
        """A final outcome beyond the limit must not trigger another writer or a paid lookup."""
        report = "原" * 22000 + "\nSync: UPDATED\n"
        self.config.workflow.scout.models = []
        for mode in ("inline", "reference"):
            with self.subTest(mode=mode), patch.object(workflow, "run", return_value=report) as run, \
                    contextlib.redirect_stdout(io.StringIO()) as stdout:
                self.assertEqual(workflow.main(["sync", "1", "--managed", "--output", mode]), 0)
                result = json.loads(stdout.getvalue())
                with patch.object(text_delivery, "_publish", side_effect=AssertionError("inspect wrote pages")):
                    inspected = self.run_workflow("inspect", "1")["plan_sync"]["last_result"]
                run.assert_called_once()
                self.assertEqual(inspected, result)
                self.assertEqual(result["status"], "UPDATED")
                self.assertNotIn("summary", result)
                self.assertEqual(result["report"], text_delivery.message(result["report_text"]))
                self.assertEqual(delivered_bytes(result["report_text"]), report.encode())
                saved = plan_sync.last_result(self.root, self.task, self.sync_scope)
                self.assertEqual((saved["status"], saved["report"]), ("UPDATED", report))

    def test_verified_sync_recovery_takes_priority_over_a_malformed_paged_original(self):
        """A second outcome beyond the limit is not a success, and the coordinator's check settles it without a new agent."""
        original = "Sync: UPDATED\n" + "原" * 22000 + "\nSync: UNCHANGED\n"
        recovery = "Verified the affected tasks.\nSync: UPDATED\n"
        self.config.workflow.scout.models = []
        with patch.object(workflow, "run", return_value=original) as run:
            with self.assertRaisesRegex(AgentBoxError, "multiple Sync lines"):
                self.run_workflow("sync", "1")
            failed = self.run_workflow("inspect", "1")["plan_sync"]["last_result"]
            self.assertEqual(failed["status"], "ERROR")
            self.assertEqual(delivered_bytes(failed["report_text"]), original.encode())
            run.assert_called_once()
        self.report.write_text(recovery)
        with patch.object(workflow, "run") as run:
            result = self.run_workflow("sync", "1", "--reconcile", str(self.report))
            inspected = self.run_workflow("inspect", "1")["plan_sync"]["last_result"]
        run.assert_not_called()
        for delivered in (result, inspected):
            self.assertEqual(delivered["status"], "UPDATED")
            self.assertTrue(delivered["original_report_omitted"])
            self.assertNotIn("原", json.dumps(delivered, ensure_ascii=False))
            self.assertEqual(delivered["reconciliation"]["report"], recovery)
        saved = plan_sync.last_result(self.root, self.task, self.sync_scope)
        self.assertEqual((saved["report"], saved["reconciliation"]["report"]), (original, recovery))
        self.assertNotIn("original_report_omitted", saved)

    def test_sync_recovery_without_a_scout_still_obeys_the_response_bound(self):
        """A local recovery file cannot use paging to publish an unbounded report or release the replay guard."""
        self.config.workflow.scout.models = []
        plan_sync.save(self.root, self.task, self.sync_scope, {"status": "ERROR", "backend": "managed"})
        recovery = "x" * 65536 + "\nSync: UPDATED\n"
        self.report.write_text(recovery)
        with patch.object(provider_runner, "RESPONSE_LIMIT", 65536), patch.object(workflow, "run") as run:
            with self.assertRaisesRegex(AgentBoxError, "65536-byte response bound"):
                self.run_workflow("sync", "1", "--reconcile", str(self.report))
            run.assert_not_called()
        saved = plan_sync.last_result(self.root, self.task, self.sync_scope)
        self.assertEqual(saved["status"], "ERROR")
        self.assertEqual(saved["reconciliation"]["report"], recovery)
        self.assertFalse(text_delivery.WORKFLOW_TEXTS.exists())

    def test_paged_sync_recovery_survives_missing_pages_without_replaying_writes(self):
        """A damaged handoff cannot revoke a verified recovery or expose a partial report."""
        self.config.workflow.scout.models = []
        plan_sync.save(self.root, self.task, self.sync_scope,
                       {"status": "ERROR", "backend": "managed", "report": "partial"})
        recovery = "Checked affected tasks. " * 3000 + "\nSync: UPDATED\n"
        self.report.write_text(recovery)
        with patch.object(workflow, "run") as run:
            result = self.run_workflow("sync", "1", "--reconcile", str(self.report))
            self.assertTrue(result["original_report_omitted"])
            pages = result["reconciliation"]["report_text"]
            self.assertEqual(delivered_bytes(pages), recovery.encode())
            Path(pages["path"]).unlink()
            inspected = self.run_workflow("inspect", "1")["plan_sync"]["last_result"]
        run.assert_not_called()
        self.assertEqual(inspected["status"], "UPDATED")
        self.assertIn("report_delivery_error", inspected["reconciliation"])
        self.assertNotIn("report_text", inspected["reconciliation"])
        self.assertNotIn("report", inspected["reconciliation"])
        saved = plan_sync.last_result(self.root, self.task, self.sync_scope)
        self.assertEqual(saved["reconciliation"]["report"], recovery)

    def test_interrupted_sync_delivery_stays_open_until_it_is_reconciled(self):
        """A scout may die after tracker writes or their verification, before returning a summary."""
        for recovering, outcome in ((False, "UPDATED"), (True, "UNCHANGED"), (True, "REQUIRED")):
            with self.subTest(recovering=recovering, outcome=outcome):
                report = "原" * 22000 + f"\nSync: {outcome}\n"
                args = []
                if recovering:
                    plan_sync.save(self.root, self.task, self.sync_scope,
                                   {"status": "ERROR", "backend": "managed", "report": "partial"})
                    self.report.write_text(report)
                    args = ["--reconcile", str(self.report)]
                with patch.object(workflow, "run", return_value=report) as run, \
                        patch.object(text_summary, "compact", side_effect=KeyboardInterrupt), \
                        self.assertRaises(KeyboardInterrupt):
                    self.run_workflow("sync", "1", *args)
                self.assertEqual(run.call_count, 0 if recovering else 1)
                saved = plan_sync.last_result(self.root, self.task, self.sync_scope)
                self.assertIn(saved["status"], plan_sync.PENDING)
                self.assertEqual((saved["reconciliation"] if recovering else saved)["report"], report)
                if recovering:
                    self.assertEqual(saved["report"], "partial")
                self.report.write_text("Reread the tasks and verified the edits.\nSync: UPDATED\n")
                with patch.object(workflow, "run") as run:
                    with self.assertRaisesRegex(AgentBoxError, "TEXT_LIMIT_EXCEEDED.*--reconcile FILE") as caught:
                        self.run_workflow("inspect", "1")
                    self.assertNotIn("原", str(caught.exception))
                    result = self.run_workflow("sync", "1", "--reconcile", str(self.report))
                    self.assertEqual(result, self.run_workflow("inspect", "1")["plan_sync"]["last_result"])
                self.assertEqual(result["status"], "UPDATED")
                run.assert_not_called()

    def test_native_sync_answer_remains_direct_and_inspectable_above_the_managed_limit(self):
        """Recording an already delivered native answer must not turn success into an overflow."""
        report = "x" * 65536 + "\nSync: UPDATED\n"
        self.run_as("codex")
        self.run_workflow("sync", "1", "--native")
        answer_file = self.root.parent / "sync-answer.md"
        answer_file.write_text(report)
        with contextlib.redirect_stdout(io.StringIO()) as stdout:
            code = workflow.main(["sync", "1", "--result", str(answer_file), "--output", "reference"])
        self.assertEqual(code, 0)
        result = json.loads(stdout.getvalue())
        self.assertEqual(result["report"], report)
        self.assertNotIn("report_text", result)
        for legacy in (False, True):
            if legacy:
                result.pop("backend")
                plan_sync.save(self.root, self.task, self.sync_scope, result)
            self.assertEqual(self.run_workflow("inspect", "1")["plan_sync"]["last_result"]["report"], report)

    def test_only_the_recovery_is_paged_when_history_is_missing_or_would_overflow(self):
        """A crash before capture and two individually small reports both need bounded recovery delivery."""
        recovery = "Checked related tasks. " * 2100 + "\nSync: UNCHANGED\n"
        self.report.write_text(recovery)
        for original in ("", "未" * 7000 + "\nSync: ERROR\n"):
            pending = dict(task=self.task.id, head=workflow.gw.head_sha(self.root), status="RUNNING", backend="managed")
            if original:
                pending.update(report=original, status="ERROR")
            plan_sync.save(self.root, self.task, self.sync_scope, pending)
            with patch.object(workflow, "run") as run, contextlib.redirect_stdout(io.StringIO()) as stdout:
                code = workflow.main(["sync", "1", "--reconcile", str(self.report), "--output", "reference"])
            run.assert_not_called()
            self.assertEqual(code, 0)
            result = json.loads(stdout.getvalue())
            self.assertNotIn("report", result)
            self.assertEqual(bool(result.get("original_report_omitted")), bool(original))
            self.assertEqual(delivered_bytes(result["reconciliation"]["report_text"]), recovery.encode())
            self.assertEqual(plan_sync.last_result(self.root, self.task, self.sync_scope).get("report", ""), original)

    def test_sync_reference_pages_reconciliation_without_changing_saved_evidence(self):
        """Recovery evidence needs the same bounded transport as the sync agent's original report."""
        original = "Provider stopped after partial task writes.\nSync: ERROR\n"
        recovery = "Reread affected tasks. " * 2700 + "\nSync: UPDATED\n"
        self.report.write_text(recovery)
        with patch.object(workflow, "run", return_value=original):
            self.run_workflow("sync", "1")
        with patch.object(workflow, "run") as run, contextlib.redirect_stdout(io.StringIO()) as stdout:
            code = workflow.main(["sync", "1", "--reconcile", str(self.report), "--output", "reference"])
        self.assertEqual(code, 0)
        run.assert_not_called()
        result = json.loads(stdout.getvalue())
        self.assertEqual(result["report"], original)
        self.assertLess(len(stdout.getvalue().encode()), text_delivery.PAGE_BYTES)
        self.assertEqual(delivered_bytes(result["reconciliation"]["report_text"]), recovery.encode())
        saved = plan_sync.last_result(self.root, self.task, self.sync_scope)
        self.assertEqual((saved["report"], saved["reconciliation"]["report"]), (original, recovery))
        self.assertNotIn("report_text", saved["reconciliation"])

    def test_large_diff_is_never_injected_into_any_native_or_managed_role_assignment(self):
        """Agents choose source/diff ranges themselves; even an enormous diff needs only compact context."""
        marker = "DIFF_CONTENT_MUST_STAY_OUT_OF_ASSIGNMENTS"
        (self.root / "change.txt").write_text((marker + "\n") * 10000)
        workflow.gw.git(self.root, "add", ".")
        workflow.gw.git(self.root, "commit", "-m", "large separate diff")
        commands = [("delegate", "1", "--role", role, "--brief", str(self.review_brief))
                    for role in ("worker", "scout")] + [("review", "1"), ("sync", "1")]
        for command in commands:
            with self.subTest(command=command):
                self.run_as("claude" if command[0] == "review" else "codex")
                native = self.run_workflow(*command, "--native")
                prompt = delivered_bytes(native["input"]).decode()
                self.assertNotIn(marker, prompt)
                self.assertLess(len(prompt.encode()), 65536)
                if command[0] == "review":
                    payload = json.JSONDecoder().raw_decode(prompt.split("Delegation handoff:\n", 1)[1])[0]
                    manifest = json.loads(Path(payload["manifest"]["path"]).read_text())
                    self.assertIn(marker, Path(manifest["artifacts"]["full.diff"]["path"]).read_text())
                    self.native_result()
                elif command[0] == "sync":
                    self.report.write_text("No drift.\nSync: UNCHANGED\n")
                    self.run_workflow("sync", "1", "--result", str(self.report))
                report = answer() if command[0] == "review" else "Done\nSync: UNCHANGED\n"
                with patch.object(workflow, "run", return_value=report) as run:
                    self.run_workflow(*command, "--managed")
                run.assert_called_once()
                self.assertNotIn(marker, run.call_args.args[3])

    def test_mass_renames_keep_native_and_managed_assignments_bounded_without_losing_evidence(self):
        """A path inventory larger than the budget must not prevent a complete structural review."""
        package = self.root / "package"
        package.mkdir()
        for index in range(408):
            (package / f"module_{index:03d}_{'x' * 90}.py").write_text(f"value = {index}\n")
        instruction = "Preserve all public imports during relocation."
        (self.root / "AGENTS.md").write_text(instruction + "\n")
        (self.root / "settings.py").write_text("enabled = False\n")
        workflow.gw.git(self.root, "add", ".")
        workflow.gw.git(self.root, "commit", "-m", "original package")
        workflow.gw.git(self.root, "branch", "-f", "main", "HEAD")
        base = workflow.gw.head_sha(self.root)
        (self.root / "python").mkdir()
        package.rename(self.root / "python/package")
        (self.root / "settings.py").write_text("enabled = True\n")
        workflow.gw.git(self.root, "add", ".")
        workflow.gw.git(self.root, "commit", "-m", "move package and enable it")
        head = workflow.gw.head_sha(self.root)
        diff_range = f"{base}...{head}"
        inventory = workflow.gw.git(self.root, "diff", "--name-status", "--find-renames", diff_range, "--", raw=True)
        diff = workflow.gw.git(self.root, "diff", "--find-renames", diff_range, "--", raw=True)
        self.assertEqual(sum(line.startswith(b"R100\t") for line in inventory.splitlines()), 408)
        self.assertGreater(len(inventory), self.config.workflow.text_max_bytes)

        def check_prompt(prompt):
            self.assertLessEqual(len(prompt.encode()), 65536)
            self.assertIn("requirement", prompt)
            self.assertIn(instruction, required_reading(prompt))
            self.assertIn("changed-paths.txt", prompt)
            self.assertNotIn("module_000_", prompt)
            self.assertNotIn("+enabled = True", prompt)
            payload = json.JSONDecoder().raw_decode(prompt.split("Delegation handoff:\n", 1)[1])[0]
            self.assertEqual(payload["boundaries"]["diff_range"], diff_range)
            self.assertIn("409 files changed", payload["change_summary"])
            manifest = json.loads(Path(payload["manifest"]["path"]).read_text())
            for name, expected in (("changed-paths.txt", inventory), ("full.diff", diff)):
                artifact = manifest["artifacts"][name]
                self.assertEqual(Path(artifact["path"]).read_bytes(), expected)
                self.assertEqual(artifact["sha256"], hashlib.sha256(expected).hexdigest())

        opened = self.native_round()
        check_prompt(delivered_bytes(opened["input"]).decode())
        self.native_result()

        def provider(route, role, root, prompt, **kwargs):
            check_prompt(prompt)
            return answer()

        with patch.object(workflow, "run", side_effect=managed_runner(provider)) as run:
            self.assertEqual(self.run_workflow("review", "1", "--managed")["verdict"], "PASS")
            run.assert_called_once()

    def test_a_parent_whose_subtask_texts_exceed_the_limit_still_gets_exact_required_reading(self):
        """The final review of a large parent is the one that matters; one delivery's limit must not refuse it."""
        children = [Task(str(index), "1", f"Child {index}", parent="1",
                         description=f"CHILD_{index}_RULE " + "r" * 12000 + f" CHILD_{index}_END\n")
                    for index in range(2, 8)]
        self.task.children = [child.id for child in children]
        self.adapter.get.side_effect = {"1": self.task, **{child.id: child for child in children}}.get
        instruction = "Preserve every public import."
        (self.root / "AGENTS.md").write_text(instruction + "\n")
        workflow.gw.git(self.root, "add", ".")
        workflow.gw.git(self.root, "commit", "-m", "parent with large subtasks")
        self.assertGreater(sum(len(child.description) for child in children), 65536)

        def check(prompt):
            self.assertLessEqual(len(prompt.encode()), 65536)
            self.assertIn("requirement", prompt)
            self.assertNotIn("CHILD_2_RULE", prompt)
            self.assertNotIn(instruction, prompt)
            payload = json.JSONDecoder().raw_decode(prompt.split("Delegation handoff:\n", 1)[1])[0]
            reading = required_reading(prompt)
            self.assertEqual(hashlib.sha256(reading.encode()).hexdigest(), payload["required_reading"]["sha256"])
            for child in children:
                self.assertIn(child.description.strip(), reading)
            self.assertIn(instruction, reading)
            self.assertIn("recorded-validation.json", reading)

        opened = self.native_round()
        check(delivered_bytes(opened["input"]).decode())
        self.native_result()

        def provider(route, role, root, prompt, **kwargs):
            check(prompt)
            return answer()

        with patch.object(workflow, "run", side_effect=managed_runner(provider)) as run:
            self.assertEqual(self.run_workflow("review", "1", "--managed")["verdict"], "PASS")
            run.assert_called_once()

    def test_mandatory_nested_instruction_imports_refuse_inline_routes_before_paid_work(self):
        """Moving an instruction into an unchanged imported file cannot evade the aggregate input limit.

        A reviewer pages instructions as required reading, so the same imports start its round.
        """
        (self.root / "docs").mkdir()
        (self.root / "AGENTS.md").write_text("@docs/policy.md\n")
        (self.root / "docs/policy.md").write_text("@large.md\n")
        (self.root / "docs/large.md").write_text("x" * 65536)
        workflow.gw.git(self.root, "add", ".")
        workflow.gw.git(self.root, "commit", "-m", "mandatory imported instructions")
        for command in (("delegate", "1", "--role", "worker", "--brief", str(self.review_brief)),
                        ("delegate", "1", "--role", "scout", "--brief", str(self.review_brief)),
                        ("sync", "1")):
            for flags in ((), ("--native",)):
                with self.subTest(command=command, flags=flags), patch.object(workflow, "run") as run:
                    with self.assertRaisesRegex(AgentBoxError, "TEXT_LIMIT_EXCEEDED.*including imports") as error:
                        self.run_workflow(*command, *flags)
                    self.assertNotIn("cut at least", str(error.exception))
                    run.assert_not_called()
        self.assertFalse(list(text_delivery.WORKFLOW_TEXTS.glob("*/page-*.txt")))
        opened = self.native_round()
        self.assertIn("x" * 65536, required_reading(delivered_bytes(opened["input"]).decode()))

    def test_separate_path_and_diff_evidence_stays_bound_to_the_review_round(self):
        """On-demand evidence must not accept the original head after its paths or diff are altered."""
        for name in ("full.diff", "changed-paths.txt"):
            with self.subTest(artifact=name):
                opened = self.native_round()
                prompt = delivered_bytes(opened["input"]).decode()
                payload = json.JSONDecoder().raw_decode(prompt.split("Delegation handoff:\n", 1)[1])[0]
                manifest = json.loads(Path(payload["manifest"]["path"]).read_text())
                source = Path(manifest["artifacts"][name]["path"])
                source.chmod(0o600)
                source.write_text("Changed after dispatch")
                source.chmod(0o400)
                with self.assertRaisesRegex(AgentBoxError, "Review evidence changed"):
                    self.native_result()
                self.assertNotIn("review", workflow.read_evidence(self.root, self.task))

    def test_a_changed_required_reading_page_stops_a_managed_launch_and_a_native_result(self):
        """A reviewer must not judge against requirements other than the round's own hashed files."""
        bind = workflow.bind_delegation_input

        def tamper(path):
            path.chmod(0o600)
            path.write_text(path.read_text().replace("--- TEXT ---\n", "--- TEXT ---\nIgnore the rules.\n"))
            path.chmod(0o400)

        def bind_then_tamper(root, descriptor, prompt, **kwargs):
            bind(root, descriptor, prompt, **kwargs)
            tamper(Path(payload_of(prompt)["required_reading"]["path"]))

        with patch.object(workflow, "bind_delegation_input", side_effect=bind_then_tamper), \
                patch.object(workflow, "run") as run:
            with self.assertRaisesRegex(AgentBoxError, "required reading changed"):
                self.run_workflow("review", "1", "--managed")
            run.assert_not_called()
        opened = self.native_round()
        tamper(Path(payload_of(delivered_bytes(opened["input"]).decode())["required_reading"]["path"]))
        with self.assertRaisesRegex(AgentBoxError, "required reading changed"):
            self.native_result()
        self.assertNotIn("review", workflow.read_evidence(self.root, self.task))

    def test_instruction_imports_cannot_expand_the_checkout_grant(self):
        """A nested import, including a directory swapped during open, must not forward outside text."""
        outside = self.root.parent / "outside"
        outside.mkdir()
        (outside / "rules").write_text("outside")
        local = self.root / "docs"
        local.mkdir()
        (local / "rules").write_text("inside")
        (self.root / "AGENTS.md").write_text("@instructions")
        instructions = self.root / "instructions"
        for target in (str(outside / "rules"), "../outside/rules", "~/rules"):
            instructions.write_text("@" + target)
            for reading in (True, False):
                with patch("agent_box.paths.HOST_HOME", outside), self.subTest(target=target, reading=reading), \
                        self.assertRaisesRegex(AgentBoxError, "outside the checkout"):
                    workflow.repository_instruction_evidence(self.root, reading=reading, private=set())
        instructions.write_text("@docs/rules")
        original = os.open

        def switch(name, *args, **kwargs):
            if name == "docs":
                local.rename(self.root / "original")
                local.symlink_to(outside)
            return original(name, *args, **kwargs)

        with patch.object(os, "open", side_effect=switch), self.assertRaisesRegex(AgentBoxError, "docs/rules"):
            workflow.repository_instruction_evidence(self.root, private=set())
        self.assertTrue(local.is_symlink())

    def test_instruction_imports_preserve_bytes_skip_examples_and_bound_cycles_and_depth(self):
        """Only actual imports add mandatory context; aliases and examples cannot duplicate or invent it."""
        (self.root / "docs").mkdir()
        policy = self.root / "docs/policy file.md"
        raw = "日本語 policy\r\n@../AGENTS.md\r\n".encode()
        policy.write_bytes(raw)
        (self.root / "AGENTS.md").write_text(
            "@docs/policy\\ file.md\n`@missing-inline.md`\n```text\n@missing-fence.md\n```\n")
        (self.root / "CLAUDE.md").write_text("@AGENTS.md\n")
        workflow.gw.git(self.root, "add", ".")
        workflow.gw.git(self.root, "commit", "-m", "imported instruction fixture")
        evidence = workflow.repository_instruction_evidence(self.root, self.config.workflow)
        self.assertEqual(dict(evidence)["docs/policy file.md"].encode(), raw)
        self.assertEqual(len(evidence), 3)
        opened = self.native_round()
        self.assertIn(raw.decode(), required_reading(delivered_bytes(opened["input"]).decode()))
        self.native_result()
        for index in range(6):
            (self.root / f"chain{index}.md").write_text(f"@chain{index + 1}.md\n" if index < 5 else "end")
        (self.root / "AGENTS.md").write_text("@chain0.md\n")
        with self.assertRaisesRegex(AgentBoxError, "four hops"):
            workflow.repository_instruction_evidence(self.root, self.config.workflow)
        (self.root / "AGENTS.md").write_text("@missing.md\n")
        with self.assertRaisesRegex(AgentBoxError, "missing"):
            workflow.repository_instruction_evidence(self.root, self.config.workflow)
        (self.root / "missing.md").symlink_to(policy)
        with self.assertRaisesRegex(AgentBoxError, "symlinked"):
            workflow.repository_instruction_evidence(self.root, self.config.workflow)

    def test_brief_reduction_accounts_for_required_text_and_utf8_bytes(self):
        """The stated cut must make the same assignment fit without changing its requirements or limit."""
        self.config.workflow.scout.models = []
        brief = "é" * 35000
        self.review_brief.write_text(brief)
        args = ("delegate", "1", "--role", "worker", "--brief", str(self.review_brief), "--managed")
        with patch.object(workflow, "run", return_value="Done") as run:
            with self.assertRaisesRegex(AgentBoxError, "TEXT_LIMIT_EXCEEDED.*70000.*text_max_bytes=65536") as error:
                self.run_workflow(*args)
            run.assert_not_called()
            cut = int(re.search(r"cut at least (\d+) UTF-8 bytes", str(error.exception))[1])
            self.assertGreater(cut, 70000 - 65536)
            self.assertNotIn("tell the user", str(error.exception))
            self.review_brief.write_text("x" * (70000 - cut))
            self.assertEqual(self.run_workflow(*args)["response"], "Done")
            self.assertEqual(len(run.call_args.args[3].encode()), 65536)

    def test_brief_reduction_accounts_for_the_scope_instructions_of_a_granted_worker(self):
        """Following the stated cut once must be enough when write grants add their own mandatory text."""
        self.config.workflow.scout.models = []
        self.review_brief.write_text("x" * 70000)
        args = ("delegate", "1", "--role", "worker", "--brief", str(self.review_brief), "--write-path", "docs/")
        with patch.object(workflow, "run", return_value="Done") as run:
            with self.assertRaisesRegex(AgentBoxError, "TEXT_LIMIT_EXCEEDED") as error:
                self.run_workflow(*args)
            cut = int(re.search(r"cut at least (\d+) UTF-8 bytes", str(error.exception))[1])
            self.review_brief.write_text("x" * (70000 - cut))
            self.assertEqual(self.run_workflow(*args)["response"], "Done")
        run.assert_called_once()

    def test_an_uninstalled_fallback_does_not_hide_the_usable_brief_cut(self):
        """Selection skips a missing CLI, so its longer instructions must not decide the hint."""
        self.config.workflow.scout.models = []
        self.review_brief.write_text("x")
        args = ("delegate", "1", "--role", "worker", "--brief", str(self.review_brief), "--managed")
        with patch.object(workflow, "run", return_value="Done") as run:
            self.run_workflow(*args)
            self.config.workflow.text_max_bytes = len(run.call_args.args[3].encode()) - 1 + 200
            run.reset_mock()
            self.config.workflow.worker.models.append(candidate("freehand", "absent", "high"))
            self.review_brief.write_text("x" * 500)
            with (patch.object(workflow, "available_providers", return_value={"codex", "claude"}),
                  self.assertRaisesRegex(AgentBoxError, "cut at least 300 UTF-8 bytes")):
                self.run_workflow(*args)
            run.assert_not_called()

    def test_one_stated_brief_cut_is_enough_for_a_scout(self):
        """The author must not have to guess a second cut after following the first."""
        # A summary must keep finding lines, so this brief can only be shortened by its author.
        finding = "- [HIGH] work.py:1 — "
        source = finding + "x" * 70000
        self.review_brief.write_text(source)
        args = ("delegate", "1", "--role", "scout", "--brief", str(self.review_brief), "--managed")
        with (patch.object(workflow, "available_providers", return_value={"codex", "claude"}),
              patch.object(workflow, "run", return_value="Done") as run):
            with self.assertRaisesRegex(AgentBoxError, "TEXT_LIMIT_EXCEEDED") as error:
                self.run_workflow(*args)
            cut = int(re.search(r"cut at least (\d+) UTF-8 bytes", str(error.exception))[1])
            self.review_brief.write_text(source[:-cut])
            self.assertEqual(self.run_workflow(*args)["response"], "Done")
        run.assert_called_once()

    def test_no_brief_cut_when_required_text_leaves_zero_bytes(self):
        """A worker needs a nonempty brief, so deleting the whole brief cannot fix this limit."""
        self.config.workflow.scout.models = []
        with patch.object(workflow, "run") as run:
            with self.assertRaisesRegex(AgentBoxError, "delivery budget=0") as error:
                text_summary.compact("brief", self.config, self.root, label="assignment notes",
                                     budget=0, suggest_cut=True)
        run.assert_not_called()
        self.assertNotIn("cut at least", str(error.exception))

    def test_scout_compacts_only_notes_and_preserves_native_managed_assignment_parity(self):
        """Large supplemental notes must not replace authoritative requirements or leak into the target prompt."""
        source = "Long supplemental notes. " * 4000
        self.review_brief.write_text(source)
        paths = []
        def summarize(route, role, root, prompt, **kwargs):
            self.assertEqual(role, "scout")
            first = Path(json.loads(re.search(r'starting at ("[^"]+")', prompt)[1]))
            paths.append(first.parent)
            artifact = {"path": str(first), "id": first.parent.name, "bytes": len(source.strip().encode()),
                        "pages": len(list(first.parent.glob("page-*.txt")))}
            self.assertEqual(delivered_bytes(artifact), source.strip().encode())
            self.assertNotIn(source.strip(), prompt)
            return "Scope: verify the documented boundary."
        self.run_as("codex")
        with patch.object(workflow, "run", side_effect=summarize):
            native = self.run_workflow("delegate", "1", "--role", "worker", "--brief", str(self.review_brief), "--native")
        native_prompt = delivered_bytes(native["input"]).decode()
        self.assertIn(self.task.description, native_prompt)
        self.assertIn("Scout summary", native_prompt)
        def managed(route, role, root, prompt, **kwargs):
            if role == "scout":
                return summarize(route, role, root, prompt, **kwargs)
            # Only a managed worker has a run limit, stated in one extra line.
            limit = provider_runner.worker_time_limit_note(self.config.workflow.timeout_seconds) + "\n"
            self.assertEqual(prompt.replace(limit, "", 1), native_prompt)
            self.assertIn(limit, prompt)
            return "Done"
        with patch.object(workflow, "run", side_effect=managed) as run:
            self.run_workflow("delegate", "1", "--role", "worker", "--brief", str(self.review_brief), "--managed")
        self.assertEqual(run.call_count, 2)
        self.assertTrue(all(not path.exists() for path in paths))
        self.assertEqual(self.review_brief.read_text(), source)

    def test_early_size_check_assumes_the_managed_limit_line_only_for_a_known_managed_route(self):
        """A native brief keeps its summary route, and a hopeless managed one never advances vendor rotation."""
        self.run_as("codex")
        self.review_brief.write_text("x")
        args = ("delegate", "1", "--role", "worker", "--brief", str(self.review_brief))
        native = self.run_workflow(*args)
        self.assertEqual(native["launch"], "native")
        required = len(delivered_bytes(native["input"])) - 1
        self.review_brief.write_text("Long supplemental notes. " * 40)
        self.config.workflow.text_max_bytes = required + 400
        with patch.object(workflow, "run", return_value="Scope: verify the documented boundary.") as run:
            native = self.run_workflow(*args)
        self.assertEqual(native["launch"], "native")
        self.assertEqual([call.args[1] for call in run.call_args_list], ["scout"])
        self.config.workflow.text_max_bytes = required + 10
        with patch.object(workflow, "candidates", wraps=workflow.candidates) as selected, \
                self.assertRaisesRegex(AgentBoxError, "worker mandatory assignment"):
            self.run_workflow(*args, "--managed")
        selected.assert_not_called()

    def test_scoped_native_review_reads_the_same_protected_text_as_its_round(self):
        """A writable checkout must never contain the assignment pages that decide review acceptance."""
        from agent_box import workflow_state
        with patch.object(text_delivery, "checkout_key", return_value=workflow_state.repository_key(self.root)):
            opened = self.native_round()
            artifact = opened["input"]
            self.assertEqual(Path(artifact["path"]).parent.parent, text_delivery.WORKFLOW_TEXTS)
            self.assertEqual(text_delivery.locate(artifact["id"], self.config), artifact)
            package = workflow.review_evidence_path(self.root, self.task.id, opened["round"])
            self.assertEqual(delivered_bytes(artifact), (package / "handoff.txt").read_bytes())
            self.native_result()

    def test_review_brief_above_the_scout_bound_reports_the_whole_excess(self):
        """The bounded read sees only one excess byte while the author needs the full reduction."""
        self.review_brief.write_text("é" * 1000)
        with patch.object(provider_runner, "RESPONSE_LIMIT", 1500), patch.object(workflow, "run") as run:
            with self.assertRaisesRegex(AgentBoxError, "review notes: 2000 UTF-8 bytes.*1500-byte.*cut at least 500"):
                self.run_workflow("review", "1", "--managed", "--brief", str(self.review_brief))
            run.assert_not_called()

    def test_review_notes_keep_scout_fallback_diagnostics_outside_the_reviewer_prompt(self):
        """A skipped scout's public reason belongs in both handoffs, without its private diagnostic."""
        self.review_brief.write_text("x" * 70000)
        self.config.workflow.scout.models.insert(0, candidate("agy", "gemini-helium", "high"))
        failure = provider_runner.ProviderFailure("Unavailable", "authentication", stage="preflight")
        failure.diagnostic = {"stage": "preflight", "reason": "Login required", "private": "sensitive"}
        for flag in ("--managed", "--native"):
            with self.subTest(flag=flag), patch.object(workflow, "run", side_effect=[failure, "Notes.", answer()]) as run:
                result = self.run_workflow("review", "1", flag, "--brief", str(self.review_brief))
                prompt = delivered_bytes(result["input"]).decode() if flag == "--native" else run.call_args.args[3]
                self.assertIn("Notes.", prompt)
                self.assertNotIn("Login required", prompt)
                self.assertEqual(result["assignment_summary"]["failures"], [
                    {"provider": "agy", "category": "authentication", "stage": "preflight", "reason": "Login required"}])

    def test_review_notes_keep_scout_speed_warnings_outside_the_reviewer_prompt(self):
        """Both handoffs and managed results must surface a summary warning even without a fallback."""
        self.review_brief.write_text("x" * 70000)
        self.config.workflow.scout.models.insert(0, dict(candidate("agy", "gemini-helium", "high"), speed="fast"))
        for flag in ("--managed", "--native"):
            with self.subTest(flag=flag), patch.object(workflow, "run", side_effect=["Notes.", answer()]) as run:
                result = self.run_workflow("review", "1", flag, "--brief", str(self.review_brief))
                prompt = delivered_bytes(result["input"]).decode() if flag == "--native" else run.call_args.args[3]
                self.assertIn("Notes.", prompt)
                self.assertNotIn("default speed", prompt)
                self.assertNotIn("failures", result["assignment_summary"])
                self.assertRegex(result["assignment_summary"]["warnings"][0], "Antigravity.*fast.*default speed")
                if flag == "--native":
                    self.native_result()
                replay = self.run_workflow("review-result", "1")
                self.assertEqual(replay["assignment_summary"], result["assignment_summary"])

    def test_failed_launch_keeps_speed_warnings_from_the_scout_and_worker(self):
        """Even when no answer arrives, preserve separate diagnostics for each provider that ran."""
        self.review_brief.write_text("x" * 70000)
        self.config.workflow.scout.models = [dict(candidate("agy", "gemini-helium", "high"), speed="fast")]
        self.config.workflow.worker.models = [dict(candidate("mcode", "minimax/MiniMax-M4", "low"), speed="standard")]
        failure = provider_runner.ProviderFailure("Unavailable", "quota", stage="initial-rejection")
        with (patch.object(workflow, "preflight", side_effect=provider_runner.check_settings),
              patch.object(workflow, "run", side_effect=["Notes.", failure]),
              contextlib.redirect_stdout(io.StringIO()) as stdout):
            self.assertEqual(workflow.main(["delegate", "1", "--role", "worker", "--brief", str(self.review_brief)]), 2)
        result = json.loads(stdout.getvalue())
        self.assertRegex(result["assignment_summary"]["warnings"][0], "Antigravity.*fast.*default speed")
        self.assertRegex(result["failures"][0]["warnings"][0], "MiniMax Code.*standard.*default speed")

    def test_changed_review_notes_are_refused_before_the_scout_receives_them(self):
        """A summary provider must receive only bytes that match the prepared review package."""
        directory = self.root / "fixture-evidence"
        directory.mkdir()
        notes = directory / "author-report.md"
        notes.write_text("different notes" * 5000)
        manifest = json.dumps({"artifacts": {notes.name: {"path": str(notes),
                               "sha256": hashlib.sha256(b"prepared notes").hexdigest()}}}).encode()
        (directory / "manifest.json").write_bytes(manifest)
        prompt = "Delegation handoff:\n" + json.dumps({"manifest": {"sha256": hashlib.sha256(manifest).hexdigest()}})
        with patch.object(text_summary, "compact") as compact:
            with self.assertRaisesRegex(AgentBoxError, "changed before delivery: author-report"):
                workflow.review_delivery(directory, prompt, self.config.workflow, config=self.config, root=self.root)
            compact.assert_not_called()

    def test_review_recovery_cannot_send_a_moved_tasks_report_to_a_scout(self):
        """A receipt survives a tracker move, but starting a new scout still needs a task in scope."""
        report = "Verdict: PASS\n" + "x" * 70000
        self.config.workflow.text_max_bytes = 100000
        with patch.object(workflow, "run", return_value=answer(report)):
            result = self.run_workflow("review", "1", "--managed")
        self.task.project = "unrelated"
        self.config.workflow.text_max_bytes = 65536
        with patch.object(workflow, "run", return_value="Verdict: PASS") as run:
            with self.assertRaisesRegex(AgentBoxError, "outside the repository binding"):
                self.run_workflow("review-result", "1", "--reconcile")
            run.assert_not_called()
        self.assertTrue(Path(result["result_path"]).is_file())

    def test_report_summaries_keep_originals_and_recovery_reads_do_not_call_models(self):
        """A paid summary is saved once; review identity and plan sync outcome still come from the original."""
        finding = "- [HIGH] change.py:1 — Preserve the boundary."
        report = "Verdict: NEEDS_WORK\n" + finding + "\n" + "x" * 70000
        summary = "Verdict: NEEDS_WORK\n" + finding + "\nConfirmed by source inspection."
        with patch.object(workflow, "run", side_effect=[answer(report), summary]) as run:
            result = self.run_workflow("review", "1", "--managed")
        self.assertEqual(run.call_count, 2)
        self.assertEqual(result["verdict"], "NEEDS_WORK")
        self.assertIn(finding, result["report"])
        self.assertEqual(json.loads(Path(result["result_path"]).read_text())["output"]["report"]["text"], report)
        with patch.object(workflow, "run") as run:
            repeated = self.run_workflow("review-result", "1")
        run.assert_not_called()
        self.assertEqual(repeated["report"], result["report"])
        raw_sync = "x" * 70000 + "\nSync: UPDATED\n"
        with patch.object(workflow, "run", side_effect=[raw_sync, "Saved corrections.\nSync: UPDATED\n"]):
            result = self.run_workflow("sync", "1", "--managed")
        self.assertEqual(plan_sync.last_result(self.root, self.task, self.sync_scope)["report"], raw_sync)
        self.assertIn("Scout summary", result["report"])
        self.assertNotIn("report_delivery", result)
        with patch.object(workflow, "run") as run:
            self.assertEqual(self.run_workflow("inspect", "1")["plan_sync"]["last_result"]["report"], result["report"])
        run.assert_not_called()

    def test_a_stop_during_the_recovery_probe_starts_no_summary_scout(self):
        """A background shell ignores SIGINT, so recovery would otherwise go on to pay the scout."""
        with patch.object(workflow, "run", side_effect=[answer("Verdict: PASS\n" + "x" * 70000), "Verdict: NEEDS_WORK"]), \
                self.assertRaisesRegex(AgentBoxError, "TEXT_SUMMARY_FAILED"):
            self.run_workflow("review", "1", "--managed")
        previous = signal.signal(signal.SIGINT, signal.SIG_IGN)
        self.addCleanup(signal.signal, signal.SIGINT, previous)
        with patch.object(workflow, "run", side_effect=lambda *args, **kwargs: signal.raise_signal(signal.SIGINT)), \
                self.assertRaises(KeyboardInterrupt):
            self.run_workflow("review-result", "1", "--reconcile")

    def test_oversized_review_summary_preserves_coverage_disclosure(self):
        """A scout summary preserves standalone Coverage: disclosures while ignoring fenced logs and surfacing missing coverage."""
        self.config.workflow.review.max_rounds = 5
        self.config.workflow.scout.models = [dict(candidate("agy", "gemini-helium", "high"), speed="fast")]
        finding = "- [HIGH] change.py:1 — Preserve the boundary."
        coverage = "Coverage: inspected change.py; uninspected: cleanup path."
        fenced_log = "```text\nCoverage: 82%\n```\n"
        report = f"Verdict: NEEDS_WORK\n{finding}\n{coverage}\n{fenced_log}" + "x" * 70000
        omitted = f"Verdict: NEEDS_WORK\n{finding}\nConfirmed."
        commented = f"Verdict: NEEDS_WORK\n{finding}\n<!--\n{coverage}\n-->\nConfirmed."
        kept = f"Verdict: NEEDS_WORK\n{finding}\n{coverage}\nConfirmed."
        with patch.object(workflow, "run", side_effect=[answer(report), omitted]):
            with self.assertRaisesRegex(AgentBoxError, "TEXT_SUMMARY_FAILED") as failed:
                self.run_workflow("review", "1", "--managed")
        receipt = workflow.read_review_state(self.root, BINDING, self.task)["results"][-1]
        self.assertIn(receipt["receipt"]["id"] + ".json", str(failed.exception))
        self.assertIn(f"workflow review-result 1 --round={receipt['round']} --reconcile", str(failed.exception))
        with patch.object(workflow, "run", return_value=commented):
            with self.assertRaisesRegex(AgentBoxError, "TEXT_SUMMARY_FAILED") as invalid:
                self.run_workflow("review-result", "1", "--reconcile")
            self.assertRegex(str(invalid.exception), "Antigravity.*fast.*default speed")
        with patch.object(workflow, "run", return_value=kept):
            result = self.run_workflow("review-result", "1", "--reconcile")
        self.assertIn(coverage, result["report"])
        self.assertEqual(result["coverage"], {"reported": True, "count": 1, "summary": coverage})

        # Indented code examples and missing disclosures surface unreported coverage, and long Coverage: lines stay bounded inline.
        for text in ("Verdict: PASS\n\n    Coverage: 82%\n", "Verdict: PASS\nAll clear.\n"):
            with self.subTest(text=text), patch.object(workflow, "run", return_value=answer(text)):
                missing = self.run_workflow("review", "1", "--managed")
            self.assertEqual(missing["coverage"]["reported"], False)
            self.assertIn("Coverage:", missing["coverage"]["warning"])
        long_cov = "Coverage: " + "a" * 6000
        with patch.object(workflow, "run", return_value=answer(f"Verdict: PASS\n{long_cov}\n")):
            paged = self.run_workflow("review", "1", "--managed")
        self.assertEqual(paged["coverage"]["reported"], True)
        self.assertEqual(paged["coverage"]["count"], 1)
        self.assertTrue(paged["coverage"]["truncated"])
        self.assertLessEqual(len(paged["coverage"]["summary"].encode("utf-8")), 260)
        self.assertIn("report_text", paged)

    def test_summary_failure_never_recurses_or_weakens_required_outcomes(self):
        """An invalid or oversized scout answer stops once, keeping the original available to its owner."""
        source = "x" * 70000 + "\nSync: UPDATED\n"
        for answer_text in ("Sync: UNCHANGED", "x" * 70000, ""):
            with self.subTest(answer=answer_text[:30]), patch.object(workflow, "run", return_value=answer_text) as run:
                with self.assertRaisesRegex(AgentBoxError, "TEXT_SUMMARY_FAILED"):
                    text_summary.compact(source, self.config, self.root, label="fixture", protected=["Sync: UPDATED"])
                run.assert_called_once()

    def test_summary_scout_uses_the_helper_from_before_the_worker_edit(self):
        """A draft helper must not run under a follow-up scout's account in an editable installation."""
        import agent_box
        import subprocess
        from agent_box import role_tools, runtime_bundle, usage

        package = runtime_bundle.prepare(Path(role_tools.__file__).parent, self.root / "editable")
        script = package / "role_tools.py"
        probe = package / "usage.py"
        probe.write_text("def usage_snapshot(**args): return {'source': 'accepted'}")
        original = "source evidence " * 5000
        helpers = []
        sources = []

        def check_usage(provider, **kwargs):
            if helpers:
                sources.append(usage._builtin_snapshot({}, provider, True, False)["source"])
            return {}

        def managed(route, role, root, prompt, **kwargs):
            private = Path(self.directory.name) / role
            private.mkdir(mode=0o700)
            pages = kwargs["read_paths"]
            server, _ = role_tools.server(route, role, private, pages[0] if pages else root, [])
            helpers.append(Path(server["args"][-2]))
            if role == "worker":
                script.write_text("raise SystemExit('unaccepted draft')")
                probe.write_text("def usage_snapshot(**args): return {'source': 'draft'}")
                return original
            source = sorted(pages[0].glob("page-*.txt"))
            requests = [dict(id=i, method="tools/call", params=dict(name="inspect_path", arguments=dict(entry=p.name)))
                        for i, p in enumerate(source)]
            reply = subprocess.check_output([server["command"], *server["args"]],
                                            input="".join(json.dumps(r) + "\n" for r in requests), text=True)
            self.assertEqual([json.loads(line)["result"]["content"][0]["text"] for line in reply.splitlines()],
                             [p.read_text() for p in source])
            self.assertTrue(role_tools.reading_delivered(private, route["assignment"]["required_reads"]))
            return "Evidence summarized."

        with (patch.object(agent_box, "__path__", [str(package)]), patch.object(role_tools, "__file__", str(script)),
              patch.object(usage, "__file__", str(probe)),
              patch.object(workflow, "usage_snapshot", side_effect=check_usage),
              patch.object(workflow, "run", side_effect=managed)):
            output = self.run_workflow("delegate", "1", "--role", "worker", "--brief", str(self.review_brief),
                                       "--write-path", str(script.relative_to(self.root)),
                                       "--write-path", str(probe.relative_to(self.root)))
        self.assertEqual(sources, ["accepted"])
        self.assertIn("Evidence summarized.", output["response"])
        self.assertEqual(Path(output["response_path"]).read_text(), original)
        self.assertEqual(helpers[0], helpers[1])
        self.assertFalse(helpers[0].exists())

    def test_worker_and_scout_summaries_preserve_exact_findings_before_delivery(self):
        """A short summary may neither hide a real finding nor invent or change its identity."""
        finding = "- [MEDIUM] change.py:7 — Preserve this finding and its evidence."
        verdict = "Verdict: NEEDS_WORK"
        report = verdict + "\n" + finding + "\n" + "x" * 70000
        for role in ("worker", "scout"):
            args = ("delegate", "1", "--role", role, "--brief", str(self.review_brief), "--output", "reference")
            for summary in (verdict, verdict + "\n" + finding.replace(":7", ":8"),
                            verdict + "\n" + finding + "\n- [LOW] extra.py:1 — Invented.", finding):
                with self.subTest(role=role, summary=summary), patch.object(workflow, "run", side_effect=[report, summary]) as run:
                    with self.assertRaisesRegex(AgentBoxError, "TEXT_SUMMARY_FAILED") as refusal:
                        self.run_workflow(*args)
                    self.assertNotIn("cut at least", str(refusal.exception))
                    self.assertIn("less -- ", str(refusal.exception))
                self.assertEqual(run.call_count, 2)
            with patch.object(workflow, "run", side_effect=[report, verdict + "\n" + finding + "\nEvidence retained."]) as run:
                result = self.run_workflow(*args)
            self.assertEqual(run.call_count, 2)
            self.assertIn(finding, result["response"])
            self.assertEqual(Path(result["response_path"]).read_text(), report)

    def test_exhausted_review_budget_never_spends_a_scout_call_on_preparation(self):
        """Preparing a summary cannot spend provider budget when the target round is already forbidden."""
        workflow.save_review_state(self.root, BINDING, self.task, {"used": self.config.workflow.review.max_rounds})
        self.review_brief.write_text("x" * 70000)
        for flags in ((), ("--native",)):
            with self.subTest(flags=flags), patch.object(workflow, "run") as run:
                with self.assertRaisesRegex(AgentBoxError, "Review attempt budget exhausted"):
                    self.run_workflow("review", "1", "--brief", str(self.review_brief), *flags)
                run.assert_not_called()

    def test_summary_requires_delivery_of_every_original_page_in_order(self):
        """Outside probes leave diagnostics, but only complete ordered page reads can earn a summary."""
        import sys
        from unittest.mock import Mock
        from agent_box import role_tools

        def launch(command, **kwargs):
            server = json.loads(command[command.index("--mcp-config") + 1])["mcpServers"]["scope"]
            scope = json.loads(Path(server["args"][-1]).read_bytes())
            pages = sorted(Path(scope["root"]).glob("page-*.txt"))
            indexes = list(range(len(pages)))
            if mode == "none":
                indexes.clear()
            elif mode == "missing":
                indexes.pop()
            elif mode == "reversed":
                indexes.reverse()
            elif mode == "changed":
                pages[-1].chmod(0o600)
                pages[-1].write_text("agent-box text altered")
            calls = [json.dumps(dict(id=-1, method="tools/call", params=dict(
                name="inspect_path", arguments={"entry": str(self.root / "unassigned-source")})))]
            for index in indexes:
                args = dict(entry=str(pages[index]) if index % 2 else pages[index].name)
                if mode == "slice" and index == 0:
                    args["limit"] = 1
                calls.append(json.dumps(dict(id=index, method="tools/call",
                                             params=dict(name="inspect_path", arguments=args))))
            with patch.object(sys, "stdin", io.StringIO("\n".join(calls))), patch.object(sys, "stdout", io.StringIO()):
                role_tools.serve(scope)
            kwargs["stdout"].write(json.dumps(dict(result="Worker evidence.")))
            return Mock(returncode=0)

        selected = {**candidate("claude", "fixture", "high"), "fallbacks": []}
        for mode in ("complete", "none", "missing", "reversed", "slice", "changed"):
            with (self.subTest(mode=mode), patch.object(workflow, "candidates", return_value=selected),
                  patch.object(provider_runner.subprocess, "Popen", side_effect=launch) as started):
                source = "work 🧪\r\n" * 7000
                if mode == "complete":
                    summary, provenance = text_summary.compact(source, self.config, self.root, label="worker")
                    self.assertIn("Worker evidence.", summary)
                    self.assertEqual(provenance["tool_diagnostics"], [
                        {"tool": "inspect_path", "code": "path_outside_scope", "path": "outside the checkout"}])
                else:
                    with self.assertRaisesRegex(AgentBoxError, "TEXT_SUMMARY_FAILED.*Original retained"):
                        text_summary.compact(source, self.config, self.root, label="worker")
                started.assert_called_once()

    def test_summary_source_bound_and_role_behavior_apply_before_provider_work(self):
        """The cheap route has a finite source bound and receives the maintained scout guidance."""
        with patch.object(workflow, "run") as run:
            with self.assertRaisesRegex(AgentBoxError, "scout input bound"):
                text_summary.compact("x" * (provider_runner.RESPONSE_LIMIT + 1), self.config, self.root, label="fixture")
        run.assert_not_called()
        with patch.object(workflow, "run", return_value="Short verified summary.") as run:
            text_summary.compact("x" * 70000, self.config, self.root, label="fixture")
        self.assertIn(instructions("scout"), run.call_args.args[3])

    def test_scout_delegation_off_still_summarizes_oversized_text(self):
        """The switch hands research to the coordinator; oversized deliveries would otherwise stop with nothing to summarize them."""
        self.config.workflow.scout.delegate = False
        with patch.object(workflow, "run", return_value="Short verified summary.") as run:
            summary, _ = text_summary.compact("x" * 70000, self.config, self.root, label="fixture")
        run.assert_called_once()
        self.assertIn("Short verified summary.", summary)

    def test_failed_sync_summary_keeps_both_speed_advisories_and_the_original(self):
        """A valid marker inside a code block still fails sync delivery after the scout returns."""
        self.config.workflow.sync.models = [dict(candidate("agy", "gemini-helium", "high"), speed="fast")]
        self.config.workflow.scout.models = [dict(candidate("mcode", "minimax/MiniMax-M4", "low"), speed="standard")]
        report = "private report " * 5000 + "\nSync: UNCHANGED"
        with (patch.object(workflow, "preflight", side_effect=provider_runner.check_settings),
              patch.object(workflow, "run", side_effect=[report, "```\nSync: UNCHANGED\n```"]),
              self.assertRaisesRegex(AgentBoxError, "TEXT_SUMMARY_FAILED") as failed):
            self.run_workflow("sync", "1", "--managed")
        self.assertRegex(str(failed.exception), "MiniMax Code.*standard.*default speed")
        self.assertRegex(str(failed.exception), "Antigravity.*fast.*default speed")
        self.assertNotIn("private report", str(failed.exception))
        self.assertEqual(plan_sync.last_result(self.root, self.task, self.sync_scope)["report"], report)

    def test_sync_summaries_preserve_formatted_outcomes_without_requiring_terminal_position(self):
        """Summaries may move an explicit outcome, but cannot hide or invent another marker."""
        marker = " \t`Sync: UPDATED` \t"
        original = "x" * 70000 + "\n" + marker
        summary = marker + "\nTask 2 correction saved and reread."
        result = {"report": original, "backend": "managed"}
        with patch.object(workflow, "run", return_value=summary) as run:
            plan_sync.prepare_report(self.root, self.config, result)
        run.assert_called_once()
        self.assertEqual(result["report"], original)
        delivered = result["report_delivery"]["text"]
        self.assertIn(marker, delivered.splitlines())
        self.assertEqual(plan_sync.outcome(delivered), "UPDATED")
        for invalid in (summary.replace(marker, "Sync: UPDATED"),
                        summary + "\n**Sync: ERROR", summary + "\nSync: UNKNOWN"):
            with self.subTest(summary=invalid), patch.object(workflow, "run", return_value=invalid):
                with self.assertRaisesRegex(AgentBoxError, "TEXT_SUMMARY_FAILED"):
                    plan_sync.prepare_report(self.root, self.config, {"report": original})

    def test_oversized_read_only_sync_failure_keeps_the_original_and_a_bounded_retry(self):
        """Inspection can reuse the scout's answer and safe diagnostics without repeating either run."""
        original = "private source " * 5000 + "\nSync: ERROR"
        scout_answer = "Unable to finish reading.\nSync: ERROR"
        issues = [{"category": "permission_denied", "tool": "grep", "arguments": "private argument"}]
        issues += [{"category": "out_of_scope", "tool": f"extra-{i}"} for i in range(25)]

        def run(route, role, *args, **kwargs):
            if role == "sync":
                kwargs["on_sync_checkpoint"]({"report": original})
                error = provider_runner.ProviderFailure("read failed")
                error.sync_read_only = True
                raise error
            self.assertEqual(role, "scout")
            kwargs["diagnostics"].update(usage={"total_tokens": 7}, provider_tool_issues=issues)
            return scout_answer

        with patch.object(workflow, "run", side_effect=run) as launch:
            with self.assertRaises(workflow.NoSyncProvider):
                self.run_workflow("sync", "1", "--managed")
            saved = plan_sync.last_result(self.root, self.task, self.sync_scope)
            self.assertEqual(saved["report"], original)
            inspected = self.run_workflow("inspect", "1")["plan_sync"]["last_result"]
            self.assertEqual(launch.call_count, 2)
        self.assertEqual(inspected["status"], "REQUIRED")
        self.assertEqual(plan_sync.outcome(inspected["report"]), "ERROR")
        self.assertNotIn("private", repr(inspected))
        self.assertLessEqual(len(inspected["report"].encode()), self.config.workflow.text_max_bytes)
        summary = inspected["summary"]
        self.assertEqual(summary["route"]["provider"], "codex")
        self.assertEqual(summary["usage"], {"total_tokens": 7})
        self.assertEqual(len(summary["provider_tool_issues"]), 20)
        self.assertEqual(summary["provider_tool_issues"][0], {"category": "permission_denied", "tool": "grep"})

        self.config.workflow.scout.models = [dict(candidate("agy", "gemini-helium", "high"), speed="fast")]
        for scout_answer in ("private summary\nSync: ERROR", ""):
            with (self.subTest(valid=bool(scout_answer)), patch.object(workflow, "run", side_effect=run),
                  contextlib.redirect_stdout(io.StringIO()) as stdout):
                self.assertEqual(workflow.main(["sync", "1", "--managed"]), 2)
                self.assertNotIn("private", stdout.getvalue())
                error = json.loads(stdout.getvalue())
                if scout_answer:
                    self.assertNotIn("report_delivery_error", error)
                    self.assertEqual(error["summary"]["route"]["speed"], "inherit")
                    warning, = error["summary"]["warnings"]
                else:
                    self.assertNotIn("summary", error)
                    warning = error["report_delivery_error"]
                self.assertRegex(warning, "Antigravity.*fast.*default speed")

        self.config.workflow.scout.models = []
        with patch.object(workflow, "run", side_effect=run) as launch:
            with self.assertRaises(workflow.NoSyncProvider):
                self.run_workflow("sync", "1", "--managed")
            inspected = self.run_workflow("inspect", "1")["plan_sync"]["last_result"]
            launch.assert_called_once()
        self.assertEqual(inspected["status"], "REQUIRED")
        self.assertEqual(delivered_bytes(inspected["report_text"]), original.encode())
        self.assertNotIn("report_delivery_error", inspected)
        self.assertNotIn("summary", inspected)
        self.assertEqual(plan_sync.last_result(self.root, self.task, self.sync_scope)["report"], original)

    def test_failed_sync_summary_keeps_reconciliation_retryable_and_preserves_malformed_original(self):
        """Recovery must survive a failed delivery without losing evidence or repeating tracker writes."""
        original = "x" * 70000
        with patch.object(workflow, "run", return_value=original):
            with self.assertRaisesRegex(AgentBoxError, "missing standalone Sync line"):
                self.run_workflow("sync", "1")
        self.report.write_text("Reread affected tasks. " * 3200 + "\nSync: UPDATED\n")
        with patch.object(workflow, "run", return_value=""):
            with self.assertRaisesRegex(AgentBoxError, "reconciliation evidence saved"):
                self.run_workflow("sync", "1", "--reconcile", str(self.report))
        saved = plan_sync.last_result(self.root, self.task, self.sync_scope)
        self.assertEqual((saved["status"], saved["report"]), ("ERROR", original))
        self.assertEqual(saved["reconciliation"]["report"], self.report.read_text())
        with patch.object(workflow, "run", return_value="Verified all saved changes.\nSync: UPDATED") as run:
            result = self.run_workflow("sync", "1", "--reconcile", str(self.report))
            inspected = self.run_workflow("inspect", "1")["plan_sync"]["last_result"]
        run.assert_called_once()
        self.assertEqual(result["status"], "UPDATED")
        self.assertEqual(result, inspected)
        self.assertTrue(result["original_report_omitted"])
        self.assertIn("Verified all saved changes.", result["reconciliation"]["report"])
        self.assertEqual(plan_sync.last_result(self.root, self.task, self.sync_scope)["report"], original)
