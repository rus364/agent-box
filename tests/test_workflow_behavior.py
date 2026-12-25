"""Role guidance follows each assignment and leaves saved settings alone."""
import json
import contextlib
import io
import os
import subprocess
import sys
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from agent_box import config, delegation, migrations, project_config, runtime, workflow
from agent_box import workflow_behavior as behavior
from agent_box.errors import AgentBoxError
from workflow_fixtures import WorkflowCase, answer, candidate, install_profiles
from test_text_delivery import delivered_bytes


class BehaviorConfigTests(unittest.TestCase):
    def test_first_page_failure_exposes_a_parseable_outcome_before_any_role_contract(self):
        """A native reviewer or sync agent must be able to report an unreadable assignment."""
        from agent_box import plan_sync, provider_runner
        artifact = {"id": "missing", "bytes": 10, "pages": 1, "path": "/missing/0001.txt"}
        for role, marker in (("reviewer", "Verdict: INCONCLUSIVE"), ("sync", "Sync: ERROR")):
            with self.subTest(role=role):
                message = delegation.bootstrap(role, artifact)
                self.assertIn(f"`{marker}` on its own line", message)
                report = f"Assignment page is unreadable.\n{marker}\n"
                if role == "reviewer":
                    self.assertEqual(provider_runner.review_report(report)["verdict"], "INCONCLUSIVE")
                else:
                    self.assertEqual(plan_sync.outcome(report), "ERROR")

    def test_obsolete_global_setting_does_not_rewrite_saved_or_rendered_settings(self):
        """A read or apply keeps saved settings intact; new snapshots omit the removed key."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            saved = root / "saved.json"
            saved.write_text(json.dumps({"version": migrations.GLOBAL_CONFIG.version, "workflow": {
                "enabled": True, "merge_mode": "local", "behavior_version": "v1",
            }}))
            original = saved.read_bytes()
            loaded = config.load_config(saved)
            self.assertFalse(config.migrate_config(saved))
            self.assertEqual(saved.read_bytes(), original)
            self.assertEqual(loaded.workflow.merge_mode, "local")
            self.assertNotIn("behavior_version", loaded.workflow.to_dict())
            runtime.sync_tracker_runtime(loaded, root / "session", container=False)
            snapshot = root / "session/config.json"
            rendered = json.loads(snapshot.read_text())
            self.assertEqual(rendered["workflow"]["merge_mode"], "local")
            self.assertNotIn("behavior_version", rendered["workflow"])

            rendered["workflow"]["behavior_version"] = "v4"
            rendered["workflow_guidance"] = {"status": "current"}
            snapshot.write_text(json.dumps(rendered))
            original_snapshot = snapshot.read_bytes()
            with patch.dict(os.environ, {"AGENT_BOX_RUNTIME_CONFIG": str(snapshot)}):
                result = workflow.dispatch(workflow.parser().parse_args(["behavior", "--role", "coordinator"]))
            self.assertEqual(result["startup_guidance"], {"status": "current"})
            self.assertEqual(result["instructions"], behavior.instructions("coordinator"))
            self.assertEqual(snapshot.read_bytes(), original_snapshot)
            config.save_config(loaded, saved)
            self.assertEqual(json.loads(saved.read_text()), {"version": migrations.GLOBAL_CONFIG.version,
                             "workflow": {"enabled": True, "merge_mode": "local"}})

    def test_removed_project_setting_uses_unknown_field_policy_without_blocking_guidance(self):
        """Project validation preserves the file, and guidance is available to diagnose it."""
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / ".agent-box.json"
            path.write_text(json.dumps({"version": migrations.PROJECT_CONFIG.version, "workflow": {
                "merge_mode": "local", "behavior_version": "v2",
            }}))
            original = path.read_bytes()
            with self.assertRaisesRegex(AgentBoxError, "workflow.behavior_version is not a project field"):
                project_config.load(path)
            process = subprocess.run([sys.executable, "-m", "agent_box", "workflow", "behavior", "--role", "coordinator"],
                                     cwd=path.parent, capture_output=True, text=True, timeout=15)
            self.assertEqual(process.returncode, 0, process.stderr)
            result = json.loads(process.stdout)
            self.assertEqual(result["role"], "coordinator")
            self.assertIn("tracker get REFERENCE --context", result["instructions"])
            self.assertEqual(path.read_bytes(), original)

    def test_cli_never_infers_a_role_and_lists_valid_roles_on_missing_or_invalid_input(self):
        """A generic repository instruction must not turn a delegate into a coordinator."""
        for argv in (["behavior"], ["behavior", "--role", "unknown"]):
            with contextlib.redirect_stderr(io.StringIO()) as stderr, \
                    patch.object(workflow, "effective_config") as load, self.assertRaises(SystemExit) as error:
                workflow.main(argv)
            self.assertEqual(error.exception.code, 2)
            for role in behavior.ROLES:
                self.assertIn(role, stderr.getvalue())
            load.assert_not_called()
        for role in behavior.ROLES:
            with patch.object(workflow, "effective_config", return_value=config.Config()), \
                    contextlib.redirect_stdout(io.StringIO()) as stdout:
                self.assertEqual(workflow.main(["behavior", "--role", role]), 0)
            result = json.loads(stdout.getvalue())
            self.assertEqual(result, {"role": role, "instructions": behavior.instructions(role)})
            if role == "coordinator":
                for subject in ("reviewer, worker, scout and sync roles", "scout summaries",
                                "session pins and fallbacks", "during recovery", "standing grants",
                                "GitHub and the pull request audience", "uncovered transfers", "host refusals",
                                "LOW notes on PASS", "unknown location", "one free format repair",
                                "sole pending native round", "Only invalid answers count",
                                "next configured reviewer immediately", "verdict budget exhaustion",
                                "report the switch and run local_command automatically within the approved scope"):
                    self.assertIn(subject, result["instructions"])
                for subject in ("Codex voice handoff", "send_message_to_user_async when available and allowed",
                                "Keep routine progress in commentary"):
                    self.assertIn(subject, result["instructions"])
            else:
                self.assertNotIn("send_message_to_user_async", result["instructions"])

    def test_public_entrypoint_refuses_a_missing_role_without_workflow_opt_in(self):
        """The top-level CLI must preserve the explicit-role error before tracker work."""
        with tempfile.TemporaryDirectory() as directory:
            for suffix in ([], ["--role", "unknown"]):
                result = subprocess.run([sys.executable, "-m", "agent_box", "workflow", "behavior", *suffix],
                                        cwd=directory, capture_output=True, text=True, timeout=15)
                self.assertEqual(result.returncode, 2)
                for role in behavior.ROLES:
                    self.assertIn(role, result.stderr)

    def test_workflow_help_discloses_additional_transfer_destinations(self):
        """Approval needs to account for automatic scouts and cloud PR readers."""
        cases = {
            "review-result": ("may use a scout", "summary is missing or too large"),
            "sync": ("may use a scout for an oversized report", "may use a scout only for an oversized FILE"),
            "review": ("post task descriptions, any brief and dismissal reasons", "GitHub PR"),
        }
        for command, details in cases.items():
            with contextlib.redirect_stdout(io.StringIO()) as stdout, \
                    self.assertRaises(SystemExit) as result:
                workflow.parser().parse_args([command, "--help"])
            self.assertEqual(result.exception.code, 0)
            help_text = " ".join(stdout.getvalue().split())
            for detail in details:
                self.assertIn(detail, help_text, command)

    def test_shared_native_profiles_leave_guidance_to_the_assignment(self):
        """Native and managed agents must receive the same instructions once."""
        artifact = {"id": "fixture", "bytes": 10, "pages": 1, "path": "/fixture/0001.txt"}
        for role in ("worker", "scout", "reviewer", "sync"):
            text = delegation.profile_instructions(role)
            self.assertNotIn(behavior.COMMON, text)
            self.assertNotIn(f"Workflow behavior ({role})", text)
            self.assertNotIn("behavior version", delegation.bootstrap(role, artifact))
        self.assertIn("workflow behavior --role worker", delegation.profile_instructions("worker"))


class BehaviorDeliveryTests(WorkflowCase):
    def command(self, *args):
        with contextlib.redirect_stdout(io.StringIO()) as stdout, contextlib.redirect_stderr(io.StringIO()):
            code = workflow.main(list(args))
        self.assertEqual(code, 0, stdout.getvalue())
        return stdout.getvalue()

    def test_native_and_managed_workers_and_scouts_get_identical_role_guidance(self):
        """The coordinator passes a locator; only managed workers receive the run time limit."""
        from agent_box import provider_runner
        for role in ("worker", "scout"):
            self.config.workflow.role(role).models = [candidate("codex", "model", "high")]
        install_profiles(self.config)
        self.run_as("codex")
        original = self.task.description = "Authoritative requirement: preserve 日本語 and the final line"
        self.review_brief.write_text("Only inspect the assigned path.")
        limit_line = provider_runner.worker_time_limit_note(self.config.workflow.timeout_seconds) + "\n"
        for role in ("worker", "scout"):
            with self.subTest(role=role):
                args = ("delegate", "1", "--role", role, "--brief", str(self.review_brief))
                native = json.loads(self.command(*args, "--native"))
                self.assertNotIn(original, native["message"])
                prepared = delivered_bytes(native["input"]).decode()
                self.assertIn(original, prepared)
                self.assertIn(behavior.instructions(role), prepared)
                self.assertNotIn("Workflow behavior (coordinator)", prepared)
                self.assertNotIn("Run time limit:", prepared)
                with patch.object(workflow, "execute", return_value={"report": "Done", "route": {},
                        "failures": [], "diagnostics": {"usage": None}}) as execute:
                    self.command(*args, "--managed")
                managed = execute.call_args.args[4]
                if role == "worker":
                    self.assertIn(limit_line, managed)
                    self.assertEqual(managed.replace(limit_line, "", 1), prepared)
                else:
                    self.assertNotIn("Run time limit:", managed)
                    self.assertEqual(managed, prepared)

    def test_native_and_managed_reviews_receive_current_reviewer_guidance(self):
        """Both routes must ask for supported findings and coverage before the coordinator accepts a verdict."""
        reviewer_guidance = behavior.instructions("reviewer")
        self.assertNotIn(behavior.CHOICES, reviewer_guidance)
        for role in ("coordinator", "worker", "scout", "sync"):
            self.assertIn(behavior.CHOICES, behavior.instructions(role), role)
        for guidance in ("Do not stop after finding a defect", "consolidating duplicate symptoms",
                         "reachable failure path"):
            self.assertIn(guidance, reviewer_guidance)

        self.config.workflow.review.policy = "always"
        self.config.workflow.review.incremental = "off"
        install_profiles(self.config)
        self.run_as("claude")
        native = json.loads(self.command("review", "1", "--native"))
        text = delivered_bytes(native["input"]).decode()
        self.assertEqual(text, self.delegation_input(native).read_text())
        reviewer = delegation.profile_instructions("reviewer") + native["message"] + text
        self.assertEqual(reviewer.count(delegation.REPORT_FORMAT), 1)
        self.assertIn("tracker comments or previous-agent history", text)
        self.assertIn('ask "then what?"', text)
        self.native_result()
        self.run_as(None)
        with patch.object(workflow, "run", return_value=answer()) as run:
            self.command("review", "1")
        for route, handoff in (("native", text), ("managed", run.call_args.args[3])):
            with self.subTest(route=route):
                self.assertIn(reviewer_guidance, handoff)
                self.assertNotIn("Workflow behavior (coordinator)", handoff)
                for guidance in (
                    "After the verdict line, add a concise Coverage: line naming inspected areas",
                    "CRITICAL — reachable user data loss in a supported workflow",
                    "MEDIUM — a reachable defect in a realistic edge or error path, or a test gap hiding one",
                ):
                    self.assertIn(guidance, handoff)

    def test_native_and_managed_sync_receive_identical_sync_guidance(self):
        """A fresh sync gets its write and recovery rules without coordinator instructions."""
        from agent_box.plan_sync import RULES
        self.config.workflow.sync.models = [candidate("codex", "sync", "high")]
        install_profiles(self.config)
        self.adapter.subtree.return_value = ["1"]
        self.run_as(None)
        opened = json.loads(self.command("sync", "1", "--native", "--provider", "codex"))
        prepared = delivered_bytes(opened["input"]).decode()
        sync = delegation.profile_instructions("sync") + opened["message"] + prepared
        self.assertEqual(sync.count(RULES), 1)
        self.assertNotIn("tracker comments", opened["message"])
        for detail in ("tracker get REF --comments with the verified task reference or URL",
                       "If a write may have landed, including after a confirmation read error",
                       "Before further writes, confirm what landed",
                       "report the unknown outcome with Sync: ERROR and stop",
                       "verify open status from tracker evidence beyond search membership"):
            self.assertIn(detail, prepared)
        self.assertIn(behavior.instructions("sync"), prepared)
        self.assertNotIn("Workflow behavior (coordinator)", prepared)
        report = self.root.parent / "sync-report.md"
        report.write_text("Sync: UNCHANGED\n")
        self.command("sync", "1", "--result", str(report))
        with patch.object(workflow, "execute", return_value={"report": "Sync: UNCHANGED\n", "route": {},
                "diagnostics": {"usage": None}}) as execute:
            self.command("sync", "1")
        self.assertEqual(execute.call_args.args[4], prepared)

    def test_inspect_reports_merge_settings_without_behavior_selection(self):
        """Inspection still describes the active workflow while guidance belongs to the role."""
        self.config.workflow.merge_mode = "local"
        settings = self.run_workflow("inspect", "1")["configuration"]
        self.assertNotIn("behavior_version", settings)
        self.assertEqual(settings["merge_mode"], "local")
