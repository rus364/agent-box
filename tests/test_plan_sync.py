"""Plan sync changes tracker text through a separate role without rewriting code."""
import contextlib
import hashlib
import io
import json
import os
import shlex
import signal
import subprocess
import sys
import tempfile
import time
import tomllib
from pathlib import Path
from unittest.mock import Mock, patch

from agent_box import agent_profiles, config_menu, plan_sync, provider_runner, workflow, workflow_state
from agent_box.config import BalanceConfig, Config
from agent_box.errors import AgentBoxError
from agent_box.provider_runner import ProviderFailure
from agent_box.project_config import PROJECT_FIELDS, apply
from agent_box.repo_binding import block_text
from agent_box.tracker.core import Task
from workflow_fixtures import BINDING, WorkflowCase, candidate, install_profiles, routing_session

# The fixture stubs branch resolution; integration targets need the real derivation.
REAL_RESOLVE = workflow.resolve


class PlanSyncTests(WorkflowCase):
    def setUp(self):
        super().setUp()
        # A killed launcher cannot run its temporary directory finalizers.
        self.enterContext(patch.object(provider_runner, "SESSION_TEMP_ROOT", Path(self.directory.name)))
        self.enterContext(patch.object(tempfile, "tempdir", self.directory.name))
        self.sync_scope = plan_sync.tracker_scope(self.root, BINDING, self.adapter)
        self.config.workflow.sync.models = [candidate("codex", "gpt-sync", "high")]
        install_profiles(self.config)
        self.adapter.subtree.return_value = ["1"]
        self.binding = BINDING
        self.run_as("codex")

    def test_unbound_sync_recovery_blocks_replay_without_claiming_the_current_tracker(self):
        """A task-only receipt can outlive a checkout rebind or a lost response from another runtime."""
        directory = workflow.WORKFLOW_STATE / "plan-sync" / workflow_state.repository_key(self.root)
        directory.mkdir(parents=True, exist_ok=True)
        path = directory / (hashlib.sha256(self.task.id.encode()).hexdigest()[:24] + ".json")
        bound = plan_sync.record_path(self.root, self.task, self.sync_scope)
        self.report.write_text("Checked the current tracker.\nSync: UPDATED\n")
        with patch.object(workflow, "execute") as execute, patch.object(workflow, "candidates") as select:
            for status in ("RUNNING", "NATIVE", "ERROR", "BLOCKED", None, [], "unexpected"):
                original = json.dumps({"status": status, "report": "private text"})
                path.write_text(original)
                for flags in (["--managed"], ["--native"], ["--result", str(self.report)],
                              ["--reconcile", str(self.report)]):
                    with self.subTest(status=status, flags=flags), self.assertRaises(AgentBoxError) as caught:
                        self.run_workflow("sync", "1", *flags)
                    self.assertIn(str(path), str(caught.exception))
                    self.assertNotIn("private text", str(caught.exception))
                self.assertEqual(path.read_text(), original)
                self.assertFalse(bound.exists())
            execute.assert_not_called()
            select.assert_not_called()
        for status in ("UPDATED", "UNCHANGED", "REQUIRED"):
            path.write_text(json.dumps({"status": status}))
            self.assertIsNone(plan_sync.last_result(self.root, self.task, self.sync_scope))
        plan_sync.save(self.root, self.task, self.sync_scope, {"status": "UNCHANGED"})
        saved = bound.read_bytes()
        for raw in ('{"status":"ERROR"}', '{"format_version":999,"status":"UPDATED"}', '{'):
            path.write_text(raw)
            with self.assertRaisesRegex(AgentBoxError, str(path)):
                plan_sync.schedule(self.root, self.binding, self.adapter, self.config, self.task, "manual")
            self.assertEqual(path.read_text(), raw)
            self.assertEqual(bound.read_bytes(), saved)

    def test_server_aliases_must_reconcile_the_same_interrupted_sync(self):
        """Spelling changes allowed by tracker selection cannot reset recovery or change the tool grant."""
        from dataclasses import replace
        prior = {"event": "manual", "status": "ERROR", "report": "Check the write"}
        plan_sync.save(self.root, self.task, self.sync_scope, prior)
        alias = replace(BINDING, server=BINDING.server.upper() + "//")
        self.assertEqual(plan_sync.describe(self.root, self.task, plan_sync.tracker_scope(self.root, alias, self.adapter),
                                            self.config)["last_result"]["status"], "ERROR")
        self.report.write_text("Checked the original tracker.\nSync: UPDATED\n")
        plan_sync.run(self.root, alias, self.adapter, self.config, self.task, reconcile_file=self.report)
        result = plan_sync.last_result(self.root, self.task, self.sync_scope)
        self.assertEqual((result["status"], result["report"]), ("UPDATED", prior["report"]))

    def test_another_tracker_binding_cannot_reconcile_or_reuse_a_sync_receipt(self):
        """A checkout and task number can remain the same after switching tracker projects or repositories."""
        from dataclasses import replace
        prior = {"event": "manual", "status": "ERROR", "report": "Check the first project"}
        plan_sync.save(self.root, self.task, self.sync_scope, prior)
        other = replace(BINDING, project="2")
        scope = plan_sync.tracker_scope(self.root, other, self.adapter)
        self.assertIsNone(plan_sync.describe(self.root, self.task, scope, self.config)["last_result"])
        self.adapter.subtree.return_value = ["1", "2"]
        with self.assertRaisesRegex(AgentBoxError, "No pending plan sync"):
            plan_sync.run(self.root, other, self.adapter, self.config, self.task, reconcile_file="unused")
        github = replace(BINDING, provider="github")
        for repository in ("owner/one", "owner/two"):
            self.adapter.repository.return_value = repository
            scope = plan_sync.tracker_scope(self.root, github, self.adapter)
            self.assertIsNone(plan_sync.last_result(self.root, self.task, scope))
            plan_sync.save(self.root, self.task, scope, {"status": "NATIVE"})
        self.assertEqual(plan_sync.last_result(self.root, self.task, self.sync_scope), prior)

    def test_nonregular_checkout_record_is_refused_without_waiting_for_a_writer(self):
        """A reused checkout may contain a pipe or link where inspect expects a plan sync record."""
        path = plan_sync.record_path(self.root, self.task, self.sync_scope)
        path.parent.mkdir(parents=True, exist_ok=True)
        os.mkfifo(path)
        probe = (
            "import sys; from pathlib import Path; from types import SimpleNamespace; "
            "from agent_box import workflow, plan_sync; workflow.WORKFLOW_STATE=Path(sys.argv[1]); "
            "plan_sync.last_result(Path(sys.argv[2]), SimpleNamespace(id=sys.argv[3]), sys.argv[4])"
        )
        env = {**os.environ, "PYTHONPATH": str(Path(workflow.__file__).resolve().parents[1])}
        result = subprocess.run([sys.executable, "-c", probe, str(workflow.WORKFLOW_STATE), str(self.root), self.task.id, self.sync_scope],
                                capture_output=True, text=True, timeout=5, env=env)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("Refusing nonregular migration target", result.stderr)
        path.unlink()
        original = path.with_name("original")
        original.write_text('{"status":"NATIVE"}')
        path.symlink_to(original)
        with self.assertRaisesRegex(AgentBoxError, "nonregular"):
            plan_sync.last_result(self.root, self.task, self.sync_scope)
        with self.assertRaisesRegex(AgentBoxError, "nonregular"):
            plan_sync.save(self.root, self.task, self.sync_scope, {"status": "NEW"})
        self.assertEqual(original.read_text(), '{"status":"NATIVE"}')

    def test_balanced_sync_native_result_and_managed_run_share_one_rotation(self):
        """Completing a native sync preserves its event and advances the next turn to the other CLI."""
        self.config.workflow.balance = BalanceConfig("weighted", {"codex": 1, "claude": 1})
        self.config.workflow.sync.models.append(candidate("claude", "other", "high"))
        self.config.workflow.sync.policy = "always"
        self.config.workflow.sync.events = ["plan"]
        install_profiles(self.config)
        with routing_session("codex"), \
                patch.object(workflow, "balance_vendor", wraps=workflow.balance_vendor) as turn, \
                patch.object(workflow, "run", return_value="Sync: UNCHANGED\n") as run:
            opened = self.run_workflow("sync", "1", "--event", "plan")
            run.assert_not_called()
            self.assertEqual((opened["status"], opened["backend"], opened["launch"]), ("NATIVE", "native", "native"))
            self.assertEqual(opened["profile"], "ab-sync")
            self.assertEqual(opened["route"]["model"], "gpt-sync")
            self.assertIn(opened["input"]["path"], opened["message"])
            self.assertEqual(opened["result_command"], "agent-box workflow sync 1 --result FILE")
            self.report.write_text("Sync: UNCHANGED\n")
            recorded = self.run_workflow("sync", "1", "--result", str(self.report))
            self.assertEqual((recorded["status"], recorded["event"], recorded["backend"]), ("UNCHANGED", "plan", "native"))
            second = self.run_workflow("sync", "1")
            self.assertEqual(second["route"]["provider"], "claude")
            third = self.run_workflow("sync", "1")
            self.assertEqual(third["launch"], "native")
            self.assertEqual(turn.call_count, 3)
            self.assertEqual(run.call_count, 1)
        self.adapter.set_state.assert_not_called()

    def test_unbalanced_reserve_fallback_of_the_session_cli_syncs_on_its_native_profile(self):
        """A reserve-skipped Claude opener must hand the Codex fallback to the profile that runs exactly that model."""
        self.config.workflow.sync.models = [candidate("claude", "opener", "high"), candidate("codex", "gpt-sync", "high"),
                                            candidate("codex", "later", "high")]
        usage = {"claude": {"windows": [{"remaining": 0, "reset_at": 4102444800}]}}
        install_profiles(self.config)
        with routing_session("codex"), \
                patch.object(workflow, "usage_snapshot", side_effect=lambda provider, **_: usage.get(provider, {})), \
                patch.object(workflow, "run", return_value="Sync: UNCHANGED\n") as run:
            self.assertEqual(workflow.execution(self.config, "sync", 1, "1")["for_this_session"], "managed")
            opened = self.run_workflow("sync", "1")
            self.report.write_text("Sync: UNCHANGED\n")
            recorded = self.run_workflow("sync", "1", "--result", str(self.report))
            run.assert_not_called()
            usage["codex"] = {"windows": [{"remaining": 0, "reset_at": 4102444800, "models": ["gpt-sync"]}]}
            fallback = self.run_workflow("sync", "1")
            self.assertEqual((fallback["backend"], fallback["route"]["model"]), ("managed", "later"))
            run.assert_called_once()
        self.assertEqual((opened["status"], opened["launch"], opened["profile"]), ("NATIVE", "native", "ab-sync"))
        self.assertEqual((opened["route"]["model"], opened["route"]["native"]), ("gpt-sync", {"codex": "ab-sync"}))
        self.assertEqual((recorded["status"], recorded["backend"]), ("UNCHANGED", "native"))

    def test_managed_retry_runs_a_sole_weighted_sync_after_a_failed_spawn(self):
        """The printed retry keeps the balanced pick and the original automatic event."""
        self.config.workflow.balance = BalanceConfig("weighted", {"codex": 1})
        self.config.workflow.sync.models = [candidate("claude", "opener", "high"), candidate("codex", "weighted", "high")]
        install_profiles(self.config)
        self.config.workflow.sync.policy = "always"
        self.config.workflow.sync.events = ["plan"]
        command = ("sync", "1", "--event", "plan")
        with routing_session("codex"), patch.object(workflow, "run", return_value="Sync: UNCHANGED\n") as run:
            opened = self.run_workflow(*command)
            self.assertEqual(opened["launch"], "native")
            self.assertIn("--event plan", opened["route"]["managed"])
            run.assert_not_called()
            result = self.run_workflow(*opened["managed_retry"].split()[2:])
        self.assertEqual(result["route"]["model"], "weighted")
        self.assertEqual((result["status"], result["event"], result["backend"]), ("UNCHANGED", "plan", "managed"))
        saved = plan_sync.last_result(self.root, self.task, self.sync_scope)
        self.assertEqual((saved["status"], saved["event"], saved["backend"]), ("UNCHANGED", "plan", "managed"))
        self.assertEqual(run.call_count, 1)
        self.adapter.set_state.assert_not_called()

    def test_managed_retry_keeps_the_balanced_sync_without_a_user_choice(self):
        """The handoff and recovery guidance keep the same configured speed, event and rotation."""
        self.config.workflow.balance = BalanceConfig("weighted", {"codex": 1, "claude": 1})
        self.config.workflow.sync.models = [dict(candidate("codex", "selected", "high"), speed="fast"),
                                            dict(candidate("claude", "backup", "high"), speed="standard")]
        self.config.workflow.sync.policy, self.config.workflow.sync.events = "always", ["plan"]
        install_profiles(self.config)
        with (routing_session("codex"), patch.object(workflow, "balance_vendor", wraps=workflow.balance_vendor) as turn,
              patch.object(workflow, "run", return_value="Sync: UNCHANGED\n")):
            opened = self.run_workflow("sync", "1", "--event", "plan")
            self.assertEqual(opened["spawn_options"], {"service_tier": "priority"})
            guidance = plan_sync.describe(self.root, self.task, self.sync_scope, self.config)["next_step"]
            result = self.run_workflow(*shlex.split(opened["managed_retry"])[2:])
            self.assertEqual((result["route"]["model"], result["route"]["speed"], result["event"]),
                             ("selected", "fast", "plan"))
            self.assertFalse(result.get("chosen_by_user"))
            self.assertNotIn("model_choice", result)
            self.assertEqual(turn.call_count, 1)
            self.assertIn(opened["managed_retry"], guidance)
            self.assertEqual(self.run_workflow("sync", "1")["route"]["model"], "backup")

    def test_named_model_sync_runs_only_that_model_and_saves_nothing(self):
        """--model runs one managed sync on exactly that model, past reserve, without changing configuration."""
        models = [candidate("codex", "gpt-sync", "high"), candidate("claude", "other", "high")]
        self.config.workflow.sync.models = models
        pins = dict(self.config.workflow.pins)
        exhausted = {"windows": [{"remaining": 0, "reset_at": 4102444800}]}
        with routing_session("codex"), patch.object(workflow, "usage_snapshot", return_value=exhausted), \
                patch.object(workflow, "run", return_value="Sync: UNCHANGED\n") as run:
            result = self.run_workflow("sync", "1", "--model", "claude:chosen:high")
        self.assertEqual(run.call_count, 1)
        self.assertEqual((result["route"]["model"], result["backend"], result["status"]),
                         ("chosen", "managed", "UNCHANGED"))
        self.assertTrue(result["chosen_by_user"])
        self.assertEqual(self.config.workflow.sync.models, models)
        self.assertEqual(self.config.workflow.pins, pins)

    def test_named_model_sync_failure_starts_no_other_model(self):
        """A named sync model that fails is never replaced by a configured one."""
        models = [candidate("codex", "gpt-sync", "high"), candidate("claude", "other", "high")]
        self.config.workflow.sync.models = models
        with routing_session("codex"), \
                patch.object(workflow, "run", side_effect=ProviderFailure("429 quota exceeded", "quota")) as run:
            with self.assertRaises(AgentBoxError):
                self.run_workflow("sync", "1", "--model", "claude:chosen:high")
        self.assertEqual(run.call_count, 1)
        self.assertEqual(run.call_args.args[0]["model"], "chosen")
        self.assertEqual(self.config.workflow.sync.models, models)

    def test_named_model_sync_that_cannot_run_starts_nothing(self):
        """An unusable named sync model reports the reason and the fix before any tracker access."""
        def which_for(name, path=None):
            return None if "claude" in name else name

        with routing_session("codex"), patch.object(workflow.shutil, "which", side_effect=which_for), \
                patch.object(workflow, "run") as run:
            with self.assertRaisesRegex(AgentBoxError, "cannot run.*Fix:"):
                self.run_workflow("sync", "1", "--model", "claude:chosen:high")
        run.assert_not_called()
        self.assertIsNone(plan_sync.last_result(self.root, self.task, self.sync_scope))
        # A CLI that is installed but signed out is no different: the last record stays as it was.
        with routing_session("codex"), patch.object(workflow, "run") as run, patch.object(
                workflow, "preflight", side_effect=ProviderFailure("Sign in again", "authentication", stage="preflight")):
            with self.assertRaisesRegex(AgentBoxError, "cannot run.*Sign in again.*Fix:"):
                self.run_workflow("sync", "1", "--model", "claude:chosen:high")
        run.assert_not_called()
        self.assertIsNone(plan_sync.last_result(self.root, self.task, self.sync_scope))

    def test_named_codex_fast_checks_selected_tiers_before_replacing_a_sync_receipt(self):
        """Malformed tier metadata must fail before recording a possible tracker writer."""
        from test_external_config import external_config

        self.config.agents.external_apis = external_config().agents.external_apis
        endpoint = self.config.agents.external_apis["deepseek"].codex
        metadata = endpoint.models["external-small"]["metadata"]
        metadata["service_tiers"] = ["priority"]
        self.config.workflow.sync.models = [dict(candidate("codex", "external-small", "high"),
                                                 api_provider="deepseek", speed="fast")]
        plan_sync.save(self.root, self.task, self.sync_scope, {"status": "UPDATED", "report": "Prior receipt"})
        path = plan_sync.record_path(self.root, self.task, self.sync_scope)
        prior = path.read_bytes()
        with (routing_session("codex"), patch("agent_box.config.effective_config", return_value=self.config),
              patch.object(workflow, "run", return_value="Sync: UNCHANGED") as run):
            for flags in ((), ("--managed",), ("--model", "codex@deepseek:external-small:high:fast")):
                with self.subTest(flags=flags), self.assertRaisesRegex(
                        AgentBoxError, "Codex service_tiers metadata must be a list of objects"):
                    self.run_workflow("sync", "1", *flags)
                self.assertEqual(path.read_bytes(), prior)
            with (patch.dict(self.config.workflow.pins, sync=self.config.workflow.sync.models),
                  self.assertRaisesRegex(workflow.NoSyncProvider, "Codex service_tiers")):
                self.run_workflow("sync", "1", "--managed")
            self.assertEqual(path.read_bytes(), prior)
            run.assert_not_called()
            metadata["service_tiers"] = [{"id": "priority", "name": "Custom Fast"}]
            self.assertEqual(self.run_workflow("sync", "1")["status"], "UNCHANGED")
            run.assert_called_once()

    def test_named_claude_fast_preflight_preserves_the_completed_sync_receipt(self):
        """A connection or model disabling Fast must reject the choice before opening a writer record."""
        from test_external_config import external_config

        self.config.agents.external_apis = external_config().agents.external_apis
        endpoint = self.config.agents.external_apis["deepseek"].claude
        flag = "CLAUDE_CODE_DISABLE_FAST_MODE"
        command = ("sync", "1", "--model", "claude@deepseek:external-small:high:fast")
        plan_sync.save(self.root, self.task, self.sync_scope, {"status": "UNCHANGED", "report": "Prior receipt"})
        path = plan_sync.record_path(self.root, self.task, self.sync_scope)
        saved = path.read_bytes()
        with (routing_session("codex"), patch("agent_box.config.effective_config", return_value=self.config),
              patch.dict(os.environ, {"CLAUDE_CODE_USE_BEDROCK": "1"}),
              patch.object(workflow, "run", return_value="Sync: UNCHANGED") as run):
            for ambient, connection, model in (("1", {}, {}), ("0", {flag: "1"}, {}), ("0", {flag: "0"}, {flag: "1"})):
                os.environ[flag] = ambient
                endpoint.env = connection
                endpoint.models["external-small"]["env"] = model
                with self.subTest(connection=connection, model=model):
                    with self.assertRaisesRegex(AgentBoxError, flag) as caught:
                        self.run_workflow(*command)
                    self.assertNotIn("BEDROCK", str(caught.exception))
                    self.assertEqual(path.read_bytes(), saved)
                    run.assert_not_called()
            endpoint.env = {flag: "1"}
            endpoint.models["external-small"]["env"] = {flag: "0"}
            self.assertEqual(self.run_workflow(*command)["status"], "UNCHANGED")
            run.assert_called_once()

    def test_named_claude_fast_in_the_sync_list_preserves_the_receipt_or_uses_a_backup(self):
        """A disabled Fast route cannot replace a completed receipt, but the next usable candidate can."""
        self.config.workflow.sync.models = [self.disabled_fast_sync()]
        prior = {"status": "UPDATED", "report": "Prior receipt"}
        plan_sync.save(self.root, self.task, self.sync_scope, prior)
        with routing_session("codex"), patch.object(workflow, "run", return_value="Sync: UNCHANGED") as run:
            for flags in ((), ("--managed",)):
                with self.subTest(flags=flags), self.assertRaisesRegex(AgentBoxError, "CLAUDE_CODE_DISABLE_FAST_MODE"):
                    self.run_workflow("sync", "1", *flags)
                self.assertEqual(plan_sync.last_result(self.root, self.task, self.sync_scope), prior)
            run.assert_not_called()
            self.config.workflow.sync.models.append(candidate("codex", "backup", "high"))
            result = self.run_workflow("sync", "1", "--managed")
            self.assertEqual((result["status"], result["route"]["model"]), ("UNCHANGED", "backup"))
            self.assertEqual(result["failures"][0]["category"], "unsupported")
            run.assert_called_once()

    def test_sync_speed_warning_keeps_the_chosen_writer_and_receipt(self):
        """A missing speed control must not shift tracker writes to a backup or replace a session choice."""
        from test_external_config import external_config

        self.config.agents.external_apis = external_config().agents.external_apis
        self.config.workflow.sync.models.insert(0, dict(candidate("agy", "gemini-helium", "high"), speed="fast"))
        pin = dict(candidate("freehand", "external-small", "high"), api_provider="deepseek", speed="standard")
        override = "mcode:minimax/MiniMax-M4:low:fast"
        for flags, pins, chosen, cli in (
            ((), {}, "agy:gemini-helium:high:fast", "Antigravity"),
            (("--managed",), {"sync": [pin]}, "freehand@deepseek:external-small:high:standard", "Freehand Anthropic"),
            (("--model", override), {"sync": [pin]}, override, "MiniMax Code"),
        ):
            with (self.subTest(flags=flags), patch.dict(self.config.workflow.pins, pins),
                  patch.object(workflow, "preflight", side_effect=provider_runner.check_settings),
                  patch.object(workflow, "run", return_value="Sync: UNCHANGED") as run):
                result = self.run_workflow("sync", "1", *flags)
                run.assert_called_once()
                self.assertEqual(workflow.model_spec(result["route"]), chosen)
                self.assertEqual(result["route"]["speed"], "inherit")
                self.assertRegex(result["warnings"][0], f"{cli}.*{chosen.split(':')[-1]}.*default speed")
                self.assertEqual(plan_sync.last_result(self.root, self.task, self.sync_scope), result)
        self.assertEqual(pin["speed"], "standard")
        self.assertEqual(self.config.workflow.sync.models[0]["speed"], "fast")

    def disabled_fast_sync(self):
        from test_external_config import external_config

        self.config.agents.external_apis = external_config().agents.external_apis
        self.config.agents.external_apis["deepseek"].claude.env["CLAUDE_CODE_DISABLE_FAST_MODE"] = "1"
        self.enterContext(patch("agent_box.config.effective_config", return_value=self.config))
        return dict(candidate("claude", "external-small", "high"), api_provider="deepseek", speed="fast")

    def test_sync_speed_on_a_fallback_requires_a_startable_candidate_before_dispatch(self):
        """An unavailable opener can leave only a disabled Fast route or a later usable backup."""
        def check(route):
            if route["model"] == "unavailable":
                raise ProviderFailure("Signed out", "authentication", stage="preflight")
            provider_runner.preflight(route)

        prior = {"status": "UNCHANGED", "report": "Prior receipt"}
        plan_sync.save(self.root, self.task, self.sync_scope, prior)
        self.config.workflow.sync.models = [candidate("claude", "unavailable", "high"), self.disabled_fast_sync()]
        with (patch.object(workflow, "preflight", side_effect=check),
              patch.object(workflow, "run", return_value="Sync: UNCHANGED") as run):
            with self.assertRaisesRegex(workflow.NoSyncProvider, "CLAUDE_CODE_DISABLE_FAST_MODE") as failed:
                self.run_workflow("sync", "1", "--managed")
            self.assertEqual(plan_sync.last_result(self.root, self.task, self.sync_scope), prior)
            run.assert_not_called()
            self.config.workflow.sync.models.append(candidate("codex", "backup", "high"))
            result = self.run_workflow("sync", "1", "--managed")
            self.assertEqual(result["route"]["model"], "backup")
            self.assertEqual(result["failures"], failed.exception.failures)
            self.assertEqual([item["category"] for item in result["failures"]], ["authentication", "unsupported"])
            run.assert_called_once()

    def test_sync_speed_failures_reach_cli_and_receipt_when_the_backup_fails(self):
        """A quota rejection permits retry, but an unconfirmed write still requires recovery guidance."""
        self.config.workflow.sync.models = [self.disabled_fast_sync(), candidate("codex", "backup", "high")]
        for stage, status in (("initial-rejection", "REQUIRED"), ("execution", "ERROR")):
            failure = ProviderFailure("private provider text", "quota", stage=stage)
            failure.diagnostic = {"stage": stage, "reason": "quota"}
            if stage == "execution":
                failure.diagnostic["unconfirmed_write"] = {"task": "2", "action": "update"}
            stdout = io.StringIO()
            with (self.subTest(stage=stage), contextlib.redirect_stdout(stdout),
                  patch.object(workflow, "run", side_effect=failure) as run):
                self.assertEqual(workflow.main(["sync", "1", "--managed"]), 2)
                run.assert_called_once()
                payload = json.loads(stdout.getvalue())
                saved = plan_sync.last_result(self.root, self.task, self.sync_scope)
                self.assertEqual(saved["status"], status)
                self.assertEqual(payload["failures"], saved["failures"])
                self.assertEqual([item["category"] for item in payload["failures"]], ["unsupported", "quota"])
                self.assertIn("CLAUDE_CODE_DISABLE_FAST_MODE", payload["failures"][0]["reason"])
                self.assertNotIn("CLAUDE_CODE_DISABLE_FAST_MODE", payload["error"])
                self.assertNotIn("private provider text", stdout.getvalue() + repr(saved))
                if stage == "execution":
                    self.assertIn("--reconcile FILE", payload["error"])
                    self.assertEqual(saved["unconfirmed_write"], failure.diagnostic["unconfirmed_write"])

    def test_native_sync_keeps_speed_for_configured_and_named_runs(self):
        """A native sync may need a different service tier from its coordinator."""
        self.config.workflow.sync.models = [dict(candidate("codex", "gpt-sync", "high"), speed="standard")]
        install_profiles(self.config)
        with routing_session("codex"), patch.object(workflow, "run") as run:
            for flags, tier in ((("--native",), "default"), ((), "default"),
                                (("--model", "codex:gpt-sync:high:fast"), "priority")):
                opened = self.run_workflow("sync", "1", *flags)
                self.assertEqual(opened["spawn_options"], {"service_tier": tier})
                if tier == "priority":
                    self.assertIn("codex:gpt-sync:high:fast", opened["managed_retry"])
                self.report.write_text("Sync: UNCHANGED\n")
                self.run_workflow("sync", "1", "--result", str(self.report))
            run.assert_not_called()

    def test_named_model_sync_uses_the_session_profile_that_runs_it(self):
        """The named model is the choice; the session's own subagent runs it when its profile is exactly that model."""
        self.config.workflow.sync.models = [candidate("agy", "gemini-helium", "high"), candidate("codex", "gpt-sync", "high")]
        install_profiles(self.config)
        launch = ("sync", "1", "--model", "codex:gpt-sync:high")
        with routing_session("codex"), patch.object(workflow, "run", return_value="Sync: UNCHANGED\n") as run:
            for flags in ((), ("--native",)):
                with self.subTest(flags=flags):
                    opened = self.run_workflow(*launch, *flags)
                    self.assertEqual((opened["launch"], opened["profile"], opened["route"]["model"]),
                                     ("native", "ab-sync", "gpt-sync"))
                    self.report.write_text("Sync: UNCHANGED\n")
                    recorded = self.run_workflow("sync", "1", "--result", str(self.report))
                    self.assertEqual((recorded["status"], recorded["backend"], recorded["chosen_by_user"]),
                                     ("UNCHANGED", "native", True))
            run.assert_not_called()
            self.assertEqual(self.run_workflow(*launch, "--managed")["backend"], "managed")
            run.assert_called_once()

    def test_a_pinned_sync_model_opens_natively_past_the_reserve(self):
        """A pin already bypasses the reserve in the plain command; --native names the same model."""
        self.config.workflow.sync.models = [candidate("codex", "gpt-sync", "high")]
        install_profiles(self.config)
        self.config.workflow.pins["sync"] = [candidate("codex", "gpt-sync", "high")]
        exhausted = {"windows": [{"remaining": 0, "reset_at": 4102444800}]}
        with routing_session("codex"), patch.object(workflow, "usage_snapshot", return_value=exhausted):
            for flags in ((), ("--native",)):
                with self.subTest(flags=flags):
                    self.assertEqual(self.run_workflow("sync", "1", *flags)["launch"], "native")
                    self.report.write_text("Sync: UNCHANGED\n")
                    self.run_workflow("sync", "1", "--result", str(self.report))

    def test_named_model_sync_refuses_native_without_a_matching_profile(self):
        """The refusal keeps the user's model and event in the command to run, and leaves no pending record."""
        with self.assertRaisesRegex(AgentBoxError, "--provider claude.*codex") as mismatch:
            self.run_workflow("sync", "1", "--native", "--provider", "claude", "--model", "codex:gpt-sync:high")
        self.assertNotIn("API key", str(mismatch.exception))
        for session, spec, reason in (("codex", "codex:other:high", "matches no installed native profile"),
                                      ("claude", "claude:chosen:high", "Claude Plan sync requires managed execution")):
            with self.subTest(spec=spec), routing_session(session), patch.object(workflow, "run") as run:
                with self.assertRaisesRegex(AgentBoxError, f"{reason}.*run agent-box workflow sync 1 --model {spec} "
                                                           "--managed --output reference$"):
                    self.run_workflow("sync", "1", "--native", "--model", spec)
                run.assert_not_called()
        self.assertIsNone(plan_sync.last_result(self.root, self.task, self.sync_scope))

    def test_named_model_sync_refuses_result_and_reconcile(self):
        """A named model starts a sync; result and reconcile describe one that already ran."""
        for flags in (["--result", str(self.report)], ["--reconcile", str(self.report)]):
            with self.subTest(flags=flags), self.assertRaisesRegex(AgentBoxError, "cannot be combined"):
                self.run_workflow("sync", "1", "--model", "claude:chosen:high", *flags)
        self.assertIsNone(plan_sync.last_result(self.root, self.task, self.sync_scope))

    def test_balanced_sync_refuses_explicit_native_without_a_pending_record_or_turn(self):
        """Explicit native must name the selecting command before it can reserve a sync run."""
        self.config.workflow.balance = BalanceConfig("weighted", {"codex": 1, "claude": 1})
        self.config.workflow.sync.models.append(candidate("claude", "other", "high"))
        with routing_session(None), patch.object(workflow, "candidates", side_effect=AssertionError("selection consumed")):
            with self.assertRaisesRegex(AgentBoxError, "run agent-box workflow sync 1 --output reference$"):
                self.run_workflow("sync", "1", "--native")
            self.config.workflow.sync.policy = "always"
            self.config.workflow.sync.events = ["plan"]
            with self.assertRaisesRegex(AgentBoxError, "run agent-box workflow sync 1 .*--event plan"):
                self.run_workflow("sync", "1", "--native", "--event", "plan")
        self.assertIsNone(plan_sync.last_result(self.root, self.task, self.sync_scope))

    def test_explicit_native_sync_checks_the_reserve_before_creating_a_record(self):
        """A reserve refusal must leave sync retryable without a pending run or reconciliation requirement."""
        self.config.workflow.sync.models.append(candidate("claude", "fallback", "high"))
        install_profiles(self.config)
        exhausted = {"windows": [{"remaining": 4, "reset_at": 4102444800}]}
        for mode in ("off", "weighted"):
            self.config.workflow.balance = BalanceConfig(mode, {"codex": 1})
            with self.subTest(mode=mode), routing_session("codex"), \
                    patch.object(workflow, "usage_snapshot", return_value=exhausted) as usage, \
                    patch.object(workflow, "balance_vendor", side_effect=AssertionError("turn consumed")), \
                    patch.object(plan_sync, "save") as save:
                with self.assertRaisesRegex(AgentBoxError, "5% usage reserve; run agent-box workflow sync 1 --output reference$"):
                    self.run_workflow("sync", "1", "--native")
                usage.assert_called_once_with("codex", no_cache=True)
                save.assert_not_called()
            self.assertIsNone(plan_sync.last_result(self.root, self.task, self.sync_scope))
        with routing_session("codex"), patch.object(workflow, "usage_snapshot", return_value={
                "windows": [{"remaining": 6, "reset_at": 4102444800}]}) as usage:
            opened = self.run_workflow("sync", "1", "--native")
        self.assertEqual((opened["status"], opened["profile"]), ("NATIVE", "ab-sync"))
        usage.assert_called_once_with("codex", no_cache=True)

    def test_executor_marker_does_not_block_direct_tracker_edits(self):
        """The recursion diagnostic must leave the sync agent's actual description/comment work usable."""
        from agent_box.tracker import cli
        self.task.revision = '"current"'
        self.report.write_text("Verified description")
        with patch.dict(os.environ, {"AGENT_BOX_SYNC_EXECUTOR": "1"}), \
                patch.object(cli, "context", return_value=(self.adapter, self.binding, self.root)):
            cli.dispatch(cli.parser().parse_args(["update", "1", "--revision", self.task.revision,
                                                 "--description-file", str(self.report)]))
            cli.dispatch(cli.parser().parse_args(["comment", "1", "--file", str(self.report)]))
        self.adapter.update.assert_called_once_with(self.task, {"description": "Verified description"})
        self.adapter.comment.assert_called_once_with("1", "Verified description")

    def test_cli_rejects_nested_sync_even_with_broken_project_configuration(self):
        """The public entry point must diagnose the wrong role before reading a broken binding."""
        from agent_box import cli, project_config
        binding = self.root / ".agent-box.json"
        binding.write_text("{")
        with patch.dict(os.environ, {"AGENT_BOX_SYNC_EXECUTOR": "1"}), \
                patch.object(workflow, "effective_config") as config, self.assertRaisesRegex(AgentBoxError, "sync agent"):
            self.run_workflow("sync", "1")
        config.assert_not_called()
        for prefix in ([], ["--"]):
            for flags in ([], ["--native"], ["--result", "missing"], ["--reconcile", "missing"]):
                stderr = io.StringIO()
                with self.subTest(prefix=prefix, flags=flags), \
                        patch.dict(os.environ, {"AGENT_BOX_SYNC_EXECUTOR": "1"}), \
                        patch("sys.argv", ["agent-box", *prefix, "workflow", "sync", "1", *flags]), \
                        patch.object(project_config, "project_path", return_value=binding), \
                        patch.object(project_config, "load", wraps=project_config.load) as load, \
                        contextlib.redirect_stderr(stderr):
                    with self.assertRaises(SystemExit):
                        cli.main()
                    self.assertRegex(stderr.getvalue(), "sync agent.*tracker")
                    load.assert_not_called()
        self.adapter.get.assert_not_called()

    def test_native_and_managed_technical_reports_preserve_partial_writes_for_recovery(self):
        """A sync agent can report a failed readback without disguising it as a decision conflict or retrying."""
        report = "Task 2 saved; task 3 write outcome unknown after timeout.\nSync: ERROR\n"
        for native in (True, False):
            with self.subTest(native=native), patch.object(workflow, "candidates", return_value={"provider": "codex", "fallbacks": []}), \
                    patch.object(workflow, "execute", return_value={"report": report, "route": {"model": "sync"},
                                                                   "diagnostics": {"usage": None}}) as execute:
                if native:
                    self.run_workflow("sync", "1", "--native")
                    self.report.write_text(report)
                    result = self.run_workflow("sync", "1", "--result", str(self.report))
                else:
                    result = self.run_workflow("sync", "1", "--managed")
                self.assertEqual(execute.call_count, 0 if native else 1)
                self.assertEqual(result["status"], "ERROR")
                self.assertEqual(result["report"], report)
                self.assertEqual(plan_sync.last_result(self.root, self.task, self.sync_scope), result)
                self.assertIn("--reconcile FILE", self.run_workflow("inspect", "1")["next_step"])
                self.report.write_text("Readback still unavailable; do not repeat writes.\nSync: ERROR\n")
                unresolved = self.run_workflow("sync", "1", "--reconcile", str(self.report))
                self.assertEqual(unresolved["status"], "ERROR")
                self.assertEqual(unresolved["report"], report)
                self.report.write_text("Both tasks reread; writes confirmed, scope complete.\nSync: UPDATED\n")
                self.assertEqual(self.run_workflow("sync", "1", "--reconcile", str(self.report))["status"], "UPDATED")

    def test_disabled_auto_event_never_launches_but_manual_uses_independent_models(self):
        """Turning review off must not disable an explicitly requested tracker sync."""
        self.config.workflow.review.policy = "off"
        with patch.object(workflow, "execute") as execute:
            self.assertEqual(self.run_workflow("sync", "1", "--event", "after")["status"], "SKIPPED")
            execute.assert_not_called()
        with patch.object(workflow, "candidates", return_value={"provider": "codex", "fallbacks": []}) as choose, \
                patch.object(workflow, "execute", return_value={
                    "report": "No drift.\nSync: UNCHANGED\n", "route": {"model": "gpt-sync"},
                    "diagnostics": {"usage": None}}) as execute:
            result = self.run_workflow("sync", "1", "--managed")
        self.assertEqual(result["status"], "UNCHANGED")
        self.assertEqual(choose.call_args.args[1], "sync")
        self.assertNotIn(self.task.description, execute.call_args.args[4])
        self.assertIn("Source: 1", execute.call_args.args[4])
        self.assertEqual(execute.call_args.kwargs["assignment"]["scope"],
                         plan_sync.tracker_scope(self.root, self.binding, self.adapter))

    def test_sync_alias_reports_the_id_that_owns_the_request(self):
        """An alias must not create a second Plan sync history for the same task."""
        with patch.object(workflow, "run", return_value="Sync: UNCHANGED") as run:
            result = self.run_workflow("sync", "01", "--managed")
        run.assert_called_once()
        self.assertEqual((result["resolved_from"], result["canonical_id"]), ("01", "1"))
        saved = plan_sync.last_result(self.root, self.task, self.sync_scope)
        self.assertEqual((saved["task"], saved["status"]), ("1", "UNCHANGED"))
        self.assertNotIn("resolved_from", saved)

    def test_recorded_before_request_obeys_current_automatic_policy(self):
        """Disabling an automatic event takes effect even when it has a saved request."""
        settings = self.config.workflow.sync
        settings.policy, settings.events = "auto", ["before"]
        request = plan_sync.schedule(self.root, self.binding, self.adapter, self.config, self.task, "before")
        self.assertEqual(request["status"], "REQUIRED")

        for policy, events in (("off", ["before"]), ("auto", ["after"])):
            with self.subTest(policy=policy, events=events), patch.object(workflow, "candidates") as select:
                settings.policy, settings.events = policy, events
                result = self.run_workflow("sync", "1", "--event", "before", "--managed")
                self.assertEqual(result, {"task": "1", "event": "before", "status": "SKIPPED",
                                          "reason": "automatic event disabled"})
                select.assert_not_called()
                self.assertEqual(plan_sync.last_result(self.root, self.task, self.sync_scope), request)
                inspected = self.run_workflow("inspect", "1")
                self.assertNotIn("next_step", inspected["plan_sync"])
                self.assertNotIn("workflow sync 1", inspected["next_step"])

    def test_sync_refuses_another_checkout_board_or_github_repository_before_reading(self):
        """Two repositories on the same board can both have an issue numbered 1."""
        from dataclasses import replace
        from agent_box.tracker import cli
        binding = replace(BINDING, provider="github", project="owner/2")
        self.adapter.repository.return_value = "owner/first"
        scope = plan_sync.tracker_scope(self.root, binding, self.adapter)
        for root, board, repo in ((self.root.parent, binding, "owner/first"),
                                  (self.root, replace(binding, recursive=True), "owner/first"),
                                  (self.root, binding, "owner/second")):
            self.adapter.repository.return_value = repo
            with self.subTest(root=root, board=board, repo=repo), \
                    patch.dict(os.environ, AGENT_BOX_SYNC_PARENT="", AGENT_BOX_SYNC_SCOPE=scope), \
                    patch.object(cli, "context", return_value=(self.adapter, board, root)), \
                    self.assertRaisesRegex(cli.TrackerError, "assigned repository"):
                cli.dispatch(cli.parser().parse_args(["get", "1", "--canonical-id"]))
        self.adapter.get.assert_not_called()

    def sync_assignment(self, task_id):
        with patch.object(workflow, "resolve", REAL_RESOLVE), patch.object(workflow, "candidates", return_value={"provider": "codex", "fallbacks": []}), \
                patch.object(workflow, "execute", return_value={
                    "report": "Sync: UNCHANGED\n", "route": {}, "diagnostics": {"usage": None}}) as execute:
            self.run_workflow("sync", task_id, "--managed")
        return execute.call_args.args[4]

    def test_subtask_assignment_names_its_parent_branch_instead_of_the_default_branch(self):
        """A finished subtask's commits live in the parent branch until the parent lands.

        A sync agent left to verify integration itself searched the default branch,
        found nothing and reported a false outcome the coordinator had to reconcile.
        """
        child = Task("2", "1", "Child", state="Done", parent="1")
        self.adapter.get.side_effect = {"1": self.task, "2": child}.__getitem__
        prompt = self.sync_assignment("2")
        self.assertIn("Integration: verified by workflow into ab/1-task;", prompt)
        self.assertNotIn("verify integration", prompt)
        child.state = "In progress"
        self.assertIn("Integration: not yet in ab/1-task;", self.sync_assignment("2"))
        # After the parent lands its branch may be released; the work is in the base.
        self.task.state, child.state = "Done", "Done"
        workflow.gw.git(self.root, "switch", "main")
        workflow.gw.git(self.root, "branch", "-D", "ab/1-task")
        self.assertIn("Integration: verified by workflow into main;", self.sync_assignment("2"))

    def test_parent_assignment_names_the_base_and_a_missing_branch_is_never_guessed(self):
        """A parent integrates into origin's default branch; with no parent branch there is no target to name."""
        self.assertIn("Integration: not yet in main;", self.sync_assignment("1"))
        child = Task("2", "1", "Child", state="In progress", parent="1")
        self.adapter.get.side_effect = {"1": self.task, "2": child}.__getitem__
        workflow.gw.git(self.root, "switch", "main")
        workflow.gw.git(self.root, "branch", "-D", "ab/1-task")
        self.assertIn("Integration target unknown: parent 1 has no branch", self.sync_assignment("2"))

    def test_local_sync_assignment_uses_the_recorded_base_after_origin_drift(self):
        """Plan sync names the local integration target even if origin now defaults elsewhere."""
        origin = Path(self.directory.name) / "origin.git"
        workflow.gw.git(origin, "branch", "trunk", "main")
        workflow.gw.git(origin, "symbolic-ref", "HEAD", "refs/heads/trunk")
        self.assertEqual(workflow.gw.default_base(self.root), "trunk")
        self.config.workflow.merge_mode = "local"
        self.assertIn("Integration: not yet in main;", self.sync_assignment("1"))

    def test_native_sync_prepares_description_lock_for_its_source_task(self):
        """A native reader can lock the source task without write access to the workflow store."""
        name = hashlib.sha256(self.task.id.encode()).hexdigest()[:24]
        path = workflow.WORKFLOW_STATE / workflow_state.family_directory(self.root) / f"description-{name}.lock"
        self.assertFalse(path.exists())
        self.assertEqual(self.run_workflow("sync", self.task.id, "--native")["status"], "NATIVE")
        self.assertEqual(path.read_bytes(), b"")

    def test_native_result_records_partial_writes_as_blocked_without_touching_lifecycle(self):
        """A native report is an outcome, never code acceptance or task completion."""
        opened = self.run_workflow("sync", "1", "--native")
        self.assertEqual(opened["route"]["native"], {"codex": "ab-sync"})
        self.assertLess(len(opened["message"].split()), 320)
        self.assertNotIn(self.task.description, opened["message"])
        self.report.write_text("Updated task 2; decision needed for 3.\nSync: BLOCKED\n")
        result = self.run_workflow("sync", "1", "--result", str(self.report))
        self.assertEqual(result["status"], "BLOCKED")
        self.adapter.set_state.assert_not_called()
        self.adapter.update.assert_not_called()
        self.assertNotIn("review", workflow.read_evidence(self.root, self.task))

    def test_no_model_never_turns_sync_into_coordinator_work(self):
        self.config.workflow.sync.models = []
        with self.assertRaisesRegex(AgentBoxError, "separate agent"):
            self.run_workflow("sync", "1")
        self.assertEqual(workflow.execution(self.config, "sync", None, "1")["mode"], "unconfigured")

    def test_false_blocker_reconciliation_preserves_writes_and_original_evidence(self):
        """Historical Done text must not force another paid run after verified corrections."""
        self.config.workflow.sync.policy = "always"
        self.config.workflow.sync.events = ["after"]
        opened = self.run_workflow("sync", "1", "--native", "--event", "after")
        original = "Updated task 2; historical Done task 3 differs.\nSync: BLOCKED\n"
        self.report.write_text(original)
        blocked = self.run_workflow("sync", "1", "--result", str(self.report))
        self.assertIn("--reconcile FILE", self.run_workflow("inspect", "1")["next_step"])
        report = "Reread task 2: corrections saved; task 3 is superseded history.\nSync: UPDATED\n"
        self.report.write_text(report)
        self.config.workflow.sync.models = []
        with patch.object(workflow, "execute") as execute:
            result = self.run_workflow("sync", "1", "--reconcile", str(self.report))
            execute.assert_not_called()
        self.assertEqual(result["status"], "UPDATED")
        self.assertEqual(result["report"], original)
        self.assertEqual(result["reconciliation"], {"previous_status": "BLOCKED", "report": report})
        self.assertEqual(result["head"], opened["head"])
        self.assertEqual(result["route"], blocked["route"])
        self.assertEqual(plan_sync.schedule(self.root, self.binding, self.adapter, self.config,
                                            self.task, "after", head=opened["head"]), result)
        self.assertNotIn("next_step", plan_sync.describe(self.root, self.task, self.sync_scope, self.config))
        self.adapter.update.assert_not_called()
        self.adapter.set_state.assert_not_called()

    def test_invalid_saved_status_requires_reconciliation_before_another_executor(self):
        """Missing status cannot erase a pending run that may already have written tracker tasks."""
        path = plan_sync.record_path(self.root, self.task, self.sync_scope)
        path.parent.mkdir(parents=True, exist_ok=True)
        for fields in ({}, {"status": "interrupted"}, {"status": []}):
            with self.subTest(fields=fields), patch.object(workflow, "execute") as execute:
                original = json.dumps({"event": "manual", "head": workflow.gw.head_sha(self.root), **fields})
                path.write_text(original)
                with self.assertRaisesRegex(AgentBoxError, "--reconcile"):
                    self.run_workflow("sync", "1", "--managed")
                self.assertEqual(plan_sync.schedule(self.root, self.binding, self.adapter, self.config,
                                                   self.task, "manual")["status"], "ERROR")
                self.assertEqual(path.read_text(), original)
                self.report.write_text("Stopped the previous sync agent and checked affected tasks.\nSync: REQUIRED\n")
                recovered = self.run_workflow("sync", "1", "--reconcile", str(self.report))
                self.assertEqual(recovered["status"], "REQUIRED")
                self.assertIn("record_error", recovered["reconciliation"])
                self.assertNotIn("record_error", recovered)
                execute.assert_not_called()

    def test_a_native_sync_that_may_still_write_blocks_another_run(self):
        """No lock shows whether a session subagent is still running, so a second writer has to wait for its answer."""
        prior = {"status": "NATIVE", "head": workflow.gw.head_sha(self.root), "event": "plan"}
        plan_sync.save(self.root, self.task, self.sync_scope, prior)
        for flags in ([], ["--native"]):
            with self.subTest(flags=flags), patch.object(workflow, "execute") as execute:
                with self.assertRaisesRegex(AgentBoxError, "--result FILE.*run agent-box workflow sync 1 --event plan --managed"):
                    self.run_workflow("sync", "1", *flags)
                self.assertEqual(plan_sync.last_result(self.root, self.task, self.sync_scope), prior)
                execute.assert_not_called()
        self.assertIn("--managed", self.run_workflow("inspect", "1")["next_step"])
        with patch.object(workflow, "run", return_value="Sync: UPDATED") as run:
            self.assertEqual(self.run_workflow("sync", "1", "--managed")["status"], "UPDATED")
        self.assertIn('"stopped": "NATIVE"', run.call_args.args[3])

    def test_a_rerun_that_cannot_start_keeps_the_stopped_run(self):
        """An outage between two runs must not turn recorded writes into an ordinary request that anything may replace."""
        self.config.workflow.sync.policy, self.config.workflow.sync.events = "always", ["plan", "after"]
        head = workflow.gw.head_sha(self.root)
        request = {"status": "REQUIRED", "task": "1", "event": "after", "head": head}
        saved = {"confirmed_updates": [{"task": "2", "comment": "71"}]}
        for event, displaced in (("plan", {}), ("manual", {"displaced": {"prior": request}})):
            prior = {"status": "ERROR", "backend": "managed", "task": "1", "event": event, "head": head,
                     "reason": "lost", **saved, **displaced}
            for failure in (ProviderFailure("Limit", "quota", stage="preflight"), KeyboardInterrupt()):
                with self.subTest(event=event, failure=type(failure).__name__):
                    plan_sync.clear_queued(self.root, self.task, self.sync_scope)
                    plan_sync.save(self.root, self.task, self.sync_scope, prior)
                    with patch.object(workflow, "run", side_effect=failure), \
                            self.assertRaises((workflow.NoSyncProvider, KeyboardInterrupt)):
                        self.run_workflow("sync", "1", "--managed", "--event", "after")
                    record = plan_sync.last_result(self.root, self.task, self.sync_scope)
                    self.assertTrue(record.pop("last_attempt")["reason"])
                    self.assertEqual(record, prior)
                    self.assertIsNone(plan_sync.queued_request(self.root, self.task, self.sync_scope))
                    plan_sync.schedule(self.root, self.binding, self.adapter, self.config, self.task, "after", head=head)
                    with patch.object(workflow, "run", return_value="Sync: UPDATED") as run:
                        self.run_workflow("sync", "1", "--managed")
                    self.assertIn('"comment": "71"', run.call_args.args[3])

    def test_a_rerun_reads_the_commit_of_the_request_the_stopped_run_served(self):
        """After a squash merge the source is outside the base history; reading HEAD would leave the request open."""
        self.config.workflow.sync.policy, self.config.workflow.sync.events = "auto", ["after"]
        self.config.workflow.sync.paths = ["never/*"]
        gw = workflow.gw
        base = gw.current_branch(self.root)
        gw.git(self.root, "switch", "-c", "source")
        gw.git(self.root, "commit", "--allow-empty", "-m", "Source")
        source = gw.head_sha(self.root)
        gw.git(self.root, "switch", base)
        plan_sync.save(self.root, self.task, self.sync_scope,
                       {"status": "ERROR", "backend": "managed", "task": "1", "event": "after", "head": source})
        with patch.object(workflow, "run", return_value="Sync: UPDATED") as run:
            result = self.run_workflow("sync", "1", "--managed", "--event", "after")
        self.assertEqual((result["status"], result["head"]), ("UPDATED", source))
        self.assertIn(f"Recorded commit: {source}", run.call_args.args[3])
        self.assertIsNone(plan_sync.queued_request(self.root, self.task, self.sync_scope))

    def test_a_native_handoff_names_a_retry_that_keeps_the_event_and_model(self):
        """A subagent that does not start must not cost a written recovery report or change the user's model."""
        self.config.workflow.sync.models = [candidate("codex", "gpt-sync", "high")]
        install_profiles(self.config)
        self.run_as("codex")
        for flags in ([], ["--model", "codex:gpt-sync:high"], ["--event", "plan"]):
            with self.subTest(flags=flags):
                self.config.workflow.sync.policy, self.config.workflow.sync.events = "always", ["plan"]
                handoff = self.run_workflow("sync", "1", "--native", *flags)
                self.assertEqual(handoff["launch"], "native")
                retry = handoff["managed_retry"].split()
                selector = [] if "--model" in flags else ["--retry-model", "codex:gpt-sync:high"]
                self.assertEqual(retry, ["agent-box", "workflow", "sync", "1", *flags, "--managed", "--output", "reference",
                                         *selector])
                with patch.object(workflow, "run", return_value="Sync: UNCHANGED"):
                    self.assertEqual(self.run_workflow(*retry[2:])["status"], "UNCHANGED")

    def test_a_rerun_continues_from_the_writes_of_every_stopped_run(self):
        """The next agent must know what is saved, once, however many runs stopped before it."""
        saved = {"confirmed_updates": [{"task": "2", "comment": "71"}],
                 "outstanding_updates": [{"task": "3", "stage": "updated"}]}
        for status in ("RUNNING", "ERROR", "BLOCKED"):
            with self.subTest(status=status):
                prior = {"status": status, "backend": "managed", "event": "plan", "report": "Partial answer",
                         "head": workflow.gw.head_sha(self.root), **saved}
                plan_sync.save(self.root, self.task, self.sync_scope, prior)
                self.assertIn("agent-box workflow sync 1 --event plan", self.run_workflow("inspect", "1")["next_step"])
                late = ProviderFailure("cut off", "quota")
                late.diagnostic = {"unconfirmed_write": {"task": "4", "action": "update"}}
                with patch.object(workflow, "run", side_effect=late) as run, self.assertRaises(AgentBoxError):
                    self.run_workflow("sync", "1", "--managed")
                sent = run.call_args.args[3].split("Recorded writes: ", 1)[1].splitlines()[0]
                self.assertEqual(json.loads(sent), [{"stopped": status, **saved}])
                record = plan_sync.last_result(self.root, self.task, self.sync_scope)
                self.assertEqual(record["previous_run"]["report"], "Partial answer")
                with patch.object(workflow, "run", return_value="Sync: UPDATED") as run:
                    result = self.run_workflow("sync", "1", "--managed")
                prompt = run.call_args.args[3]
                for text in ('"comment": "71"', '"stage": "updated"', '"action": "update"'):
                    self.assertEqual(prompt.count(text), 1, text)
                self.assertEqual(result["status"], "UPDATED")
                self.assertNotIn("previous_run", result)
                with patch.object(workflow, "run", return_value="Sync: UNCHANGED") as run:
                    self.run_workflow("sync", "1", "--managed")
                self.assertNotIn("Recorded writes", run.call_args.args[3])

    def test_reconciliation_can_require_a_fresh_run_after_interrupted_executor_stops(self):
        """Recovery may verify partial writes without claiming synchronization is complete."""
        self.config.workflow.sync.policy, self.config.workflow.sync.events = "auto", ["plan"]
        prior = {"status": "ERROR", "head": workflow.gw.head_sha(self.root), "event": "plan",
                 "reason": "response lost"}
        plan_sync.save(self.root, self.task, self.sync_scope, prior)
        self.report.write_text("Sync agent stopped; reread saved edits, remaining tasks need plan sync.\nSync: REQUIRED\n")
        result = self.run_workflow("sync", "1", "--reconcile", str(self.report))
        self.assertEqual(result["status"], "REQUIRED")
        self.assertEqual(result["reason"], prior["reason"])
        self.assertIn("--event plan", self.run_workflow("inspect", "1")["next_step"])
        self.assertEqual(self.run_workflow("sync", "1", "--native")["status"], "NATIVE")

    def test_claude_session_sync_uses_managed_execution(self):
        """The Claude opener exposes the managed limitation and never returns a native handoff."""
        self.config.workflow.sync.models = [candidate("claude", "haiku", "high")]
        install_profiles(self.config)
        self.run_as("claude")
        route = workflow.execution(self.config, "sync", 1, "1")
        self.assertEqual(route["for_this_session"], "managed")
        self.assertEqual(route["native"], {})
        self.assertIn("scoped tracker writes without Bash length limits", route["native_limitation"])
        with self.assertRaisesRegex(AgentBoxError, r"managed for this claude session.*"
                                                   r"run agent-box workflow sync 1 --output reference"):
            self.run_workflow("sync", "1", "--native")
        self.assertIsNone(plan_sync.last_result(self.root, self.task, self.sync_scope))
        with patch.object(workflow, "run", return_value="Sync: UNCHANGED") as run:
            result = self.run_workflow("sync", "1", "--provider", "codex")
        self.assertIn("Ignoring --provider", result["warnings"][0])
        self.assertEqual((result["status"], result["backend"]), ("UNCHANGED", "managed"))
        prompt = run.call_args.args[3]
        self.assertIn(plan_sync.TOOL_DELIVERY, prompt)
        self.assertIn("tracker get with task=ID and canonical_id=true", prompt)
        self.assertIn("tracker get with task=REF and comments=true", prompt)
        self.assertIn("Use HEAD for the recorded commit", prompt)
        self.assertIn("unique prefix", prompt)
        for flag in ("--canonical-id", "--no-comments", "--description-file"):
            self.assertNotIn(flag, prompt)

    def test_successful_reconciliation_clears_only_covered_queued_requests(self):
        """Reconciliation accounts for the recorded commit, including when the checkout has moved."""
        self.config.workflow.sync.policy = "always"
        self.config.workflow.sync.events = ["after"]
        gw = workflow.gw
        earlier = gw.head_sha(self.root)
        gw.git(self.root, "commit", "--allow-empty", "-m", "new source")
        later = gw.head_sha(self.root)

        for queued_head, reconciled_head in ((earlier, later), (later, earlier)):
            for status in ("UPDATED", "UNCHANGED"):
                with self.subTest(queued_head=queued_head, reconciled_head=reconciled_head, status=status):
                    prior = {"status": "BLOCKED", "head": reconciled_head, "event": "after",
                             "report": "Blocker reported after a tracker edit.\nSync: BLOCKED\n"}
                    plan_sync.save(self.root, self.task, self.sync_scope, prior)
                    scheduled = plan_sync.schedule(self.root, self.binding, self.adapter, self.config,
                                                   self.task, "after", head=queued_head)
                    queued = scheduled["queued"]
                    self.assertEqual(queued["head"], queued_head)
                    gw.git(self.root, "switch", "--detach", later)
                    self.report.write_text(f"Reread the affected tasks and verified the scope.\nSync: {status}\n")
                    result = self.run_workflow("sync", "1", "--reconcile", str(self.report))
                    self.assertEqual((result["status"], result["head"], result["report"]),
                                     (status, reconciled_head, prior["report"]))
                    covered = queued_head == earlier
                    self.assertEqual(plan_sync.queued_request(self.root, self.task, self.sync_scope),
                                     None if covered else queued)
                    self.assertEqual(plan_sync.last_result(self.root, self.task, self.sync_scope),
                                     result if covered else queued)

    def test_reconciling_before_preserves_a_queued_after_at_the_same_head(self):
        """A verified before run cannot satisfy an after request for the same commit."""
        self.config.workflow.sync.policy = "always"
        self.config.workflow.sync.events = ["before", "after"]
        head = workflow.gw.head_sha(self.root)
        plan_sync.save(self.root, self.task, self.sync_scope, {"status": "ERROR", "event": "before", "head": head})
        scheduled = plan_sync.schedule(self.root, self.binding, self.adapter, self.config,
                                       self.task, "after", head=head)
        self.report.write_text("Verified the before run's tracker writes.\nSync: UPDATED\n")
        reconciled = self.run_workflow("sync", "1", "--reconcile", str(self.report))
        self.assertEqual((reconciled["status"], reconciled["event"], reconciled["head"]), ("UPDATED", "before", head))
        self.assertEqual(plan_sync.queued_request(self.root, self.task, self.sync_scope), scheduled["queued"])
        self.assertEqual(plan_sync.last_result(self.root, self.task, self.sync_scope), scheduled["queued"])

    def test_reconciling_before_preserves_a_later_before_request_at_the_same_head(self):
        """A before request follows task text, which the reconciled run never read."""
        self.config.workflow.sync.policy = "always"
        self.config.workflow.sync.events = ["before"]
        head = workflow.gw.head_sha(self.root)
        plan_sync.save(self.root, self.task, self.sync_scope, {"status": "BLOCKED", "event": "before", "head": head})
        scheduled = plan_sync.schedule(self.root, self.binding, self.adapter, self.config, self.task, "before")
        self.assertEqual(scheduled["queued"]["head"], head)
        self.report.write_text("Verified the original before run's tracker writes.\nSync: UPDATED\n")
        reconciled = self.run_workflow("sync", "1", "--reconcile", str(self.report))
        self.assertEqual((reconciled["status"], reconciled["event"]), ("UPDATED", "before"))
        self.assertEqual(plan_sync.queued_request(self.root, self.task, self.sync_scope), scheduled["queued"])
        self.assertEqual(plan_sync.last_result(self.root, self.task, self.sync_scope), scheduled["queued"])

    def test_invalid_or_unnecessary_reconciliation_preserves_saved_result(self):
        """A bare outcome is not evidence, and successful results need no administrative override."""
        prior = {"status": "BLOCKED", "head": workflow.gw.head_sha(self.root), "event": "after"}
        for report in ("", "Sync: UPDATED\n", "\n **Sync: UNCHANGED**\n \t", "why\nSync: UPDATED\nSync: REQUIRED"):
            plan_sync.save(self.root, self.task, self.sync_scope, prior)
            self.report.write_text(report)
            with self.subTest(report=report), self.assertRaises(AgentBoxError):
                self.run_workflow("sync", "1", "--reconcile", str(self.report))
            self.assertEqual(plan_sync.last_result(self.root, self.task, self.sync_scope), prior)
        self.report.write_text("Verified all tasks.\nSync: UNCHANGED\n")
        for status in ("UPDATED", "UNCHANGED", "REQUIRED"):
            plan_sync.save(self.root, self.task, self.sync_scope, {**prior, "status": status})
            with self.subTest(status=status), self.assertRaisesRegex(AgentBoxError, "No pending"):
                self.run_workflow("sync", "1", "--reconcile", str(self.report))

    def test_events_and_paths_decide_frequency_independently_of_review(self):
        settings = self.config.workflow.sync
        settings.policy, settings.events = "always", ["before", "after"]
        self.assertTrue(plan_sync.decision(self.root, self.task, settings, "before")[0])
        self.assertFalse(plan_sync.decision(self.root, self.task, settings, "plan")[0])
        base = workflow.gw.head_sha(self.root)
        (self.root / "logic.py").write_text("pass\n")
        workflow.gw.git(self.root, "add", "logic.py")
        workflow.gw.git(self.root, "commit", "-m", "code")
        workflow.save_evidence(self.root, self.task, {"base_head": base, "head": workflow.gw.head_sha(self.root)})
        self.assertTrue(plan_sync.decision(self.root, self.task, settings, "after")[0])
        settings.policy = "auto"
        self.assertFalse(plan_sync.decision(self.root, self.task, settings, "after")[0])
        settings.paths = ["*.py"]
        self.assertTrue(plan_sync.decision(self.root, self.task, settings, "after")[0])

    def test_enabling_default_sync_includes_accepted_decisions_without_a_run_at_every_begin(self):
        """Interview decisions can stale sibling tasks before any documentation commit is merged."""
        settings = Config().workflow.sync
        self.assertFalse(plan_sync.decision(self.root, self.task, settings, "plan")[0])
        settings.policy = "auto"
        self.assertTrue(plan_sync.decision(self.root, self.task, settings, "plan")[0])
        self.assertTrue(plan_sync.decision(self.root, self.task, settings, "after")[0])
        self.assertFalse(plan_sync.decision(self.root, self.task, settings, "before")[0])

    def test_root_document_changes_trigger_auto_sync(self):
        """Root decisions such as STRATEGY.md must not fall through a subdirectory glob."""
        settings = self.config.workflow.sync
        settings.policy = "auto"
        base = workflow.gw.head_sha(self.root)
        (self.root / "STRATEGY.md").write_text("Accepted decision\n")
        workflow.gw.git(self.root, "add", "STRATEGY.md")
        workflow.gw.git(self.root, "commit", "-m", "decision")
        workflow.save_evidence(self.root, self.task, {"base_head": base, "head": workflow.gw.head_sha(self.root)})
        self.assertTrue(plan_sync.decision(self.root, self.task, settings, "after")[0])

    def test_a_rename_out_of_a_matched_sync_path_keeps_the_original_name(self):
        """Git's quoted destination alone loses both a removed decision and its original spelling."""
        name = "Décisions\n2026.md"
        (self.root / name).write_text("Decision\n")
        git = workflow.gw.git
        git(self.root, "add", name)
        git(self.root, "commit", "-m", "Decision")
        base = workflow.gw.head_sha(self.root)
        git(self.root, "mv", name, "archive")
        git(self.root, "commit", "-m", "Move")
        workflow.save_evidence(self.root, self.task, {"base_head": base, "head": workflow.gw.head_sha(self.root)})
        settings = self.config.workflow.sync
        settings.policy, settings.paths = "auto", [name]
        self.assertTrue(plan_sync.decision(self.root, self.task, settings, "after")[0])

    def source_instructions(self, before, after, extra=None):
        path = self.root / "AGENTS.md"
        for title, content in (("source base", before), ("source update", after)):
            if content is None:
                path.unlink(missing_ok=True)
            else:
                path.write_bytes(content)
            if title == "source update" and extra:
                for name, body in extra.items():
                    target = self.root / name
                    target.parent.mkdir(parents=True, exist_ok=True)
                    target.write_text(body)
            workflow.gw.git(self.root, "add", "-A")
            workflow.gw.git(self.root, "commit", "--allow-empty", "-m", title)
            if title == "source base":
                base = workflow.gw.head_sha(self.root)
        workflow.save_evidence(self.root, self.task, {"base_head": base, "head": workflow.gw.head_sha(self.root)})
        self.config.workflow.sync.policy = "auto"

    def test_replaced_instructions_cannot_hide_a_committed_project_decision(self):
        """A local blob replacement must not disguise project edits as a managed block refresh."""
        old = block_text("Old workflow\n", "workflow").encode()
        new = block_text("New workflow\n", "workflow").encode()
        self.source_instructions(old, new + b"\nA project decision.\n")
        git = workflow.gw.git
        git(self.root, "replace", "HEAD:AGENTS.md", "HEAD^:AGENTS.md")
        self.assertEqual(subprocess.check_output(["git", "show", "HEAD:AGENTS.md"], cwd=self.root), old)
        self.assertTrue(plan_sync.decision(self.root, self.task, self.config.workflow.sync, "after")[0])

    def test_managed_workflow_refresh_never_launches_auto_after_sync(self):
        """Refreshing shipped instructions has no project decision to propagate or model work to pay for."""
        outside = "\n# Entscheidungen\r\nUse project authority.\r\n".encode()
        self.source_instructions(block_text("Old workflow\n", "workflow").encode() + outside,
                                 block_text("New workflow\n", "workflow").encode() + outside)
        with patch.object(workflow, "execute", return_value={"report": "Sync: UNCHANGED\n",
                                                           "route": {}, "diagnostics": {"usage": None}}) as execute:
            for flags in ((), ("--native",)):
                result = self.run_workflow("sync", "1", "--event", "after", *flags)
                self.assertEqual(result["status"], "SKIPPED")
            execute.assert_not_called()
        self.assertEqual(plan_sync.schedule(self.root, self.binding, self.adapter, self.config,
                                            self.task, "after", head=workflow.gw.head_sha(self.root))["status"], "SKIPPED")
        settings = self.config.workflow.sync
        self.assertTrue(plan_sync.decision(self.root, self.task, settings, "manual")[0])
        settings.events = ["before", "plan", "after"]
        for event in ("before", "plan"):
            self.assertTrue(plan_sync.decision(self.root, self.task, settings, event)[0])
        settings.policy = "always"
        self.assertTrue(plan_sync.decision(self.root, self.task, settings, "after")[0])

    def test_project_text_around_managed_block_still_triggers_sync(self):
        """The exception must not hide project decisions or whitespace outside the owned block."""
        old = block_text("Old workflow\n", "workflow").encode()
        new = block_text("New workflow\n", "workflow").encode()
        for before, after in ((old + b"Decision A\n", new + b"Decision B\n"),
                              (b"\n" + old + b"Decision\n", new + b"Decision\n"),
                              (old + b"Decision\n", new + b"Decision\n\n"),
                              (old + b"Decision\r\n", new + b"Decision\n")):
            with self.subTest(before=before, after=after):
                self.source_instructions(before, after)
                self.assertTrue(plan_sync.decision(self.root, self.task, self.config.workflow.sync, "after")[0])

    def test_managed_refresh_does_not_hide_another_matching_document(self):
        """A mixed commit still propagates actual documentation decisions."""
        self.source_instructions(block_text("Old\n", "workflow").encode(),
                                 block_text("New\n", "workflow").encode(),
                                 {"docs/decision.md": "Accepted decision\n"})
        self.assertTrue(plan_sync.decision(self.root, self.task, self.config.workflow.sync, "after")[0])

    def test_unverified_instruction_changes_keep_sync_required(self):
        """Missing or damaged ownership evidence cannot justify silently ignoring a changed file."""
        old = block_text("Old\n", "workflow").encode()
        new = block_text("New\n", "workflow").encode()
        for before, after in ((None, new), (old, None),
                              (b"Project decision A\n", b"Project decision B\n"),
                              (old.replace(b"Old", b"Edited"), new),
                              (old, new.replace(b"New", b"Edited")),
                              (old + old, new), (old, new + new),
                              (old, new.replace(b"<!-- END AGENT-BOX workflow -->", b"")),
                              (old + b"\xff", new + b"\xff")):
            with self.subTest(before=before, after=after):
                self.source_instructions(before, after)
                self.assertTrue(plan_sync.decision(self.root, self.task, self.config.workflow.sync, "after")[0])

    def test_unreadable_committed_instructions_do_not_silently_skip_sync(self):
        """A failed blob read leaves the matched path eligible; absence of proof is not no drift."""
        self.source_instructions(block_text("Old\n", "workflow").encode(),
                                 block_text("New\n", "workflow").encode())
        run = subprocess.run

        def unreadable(args, **kwargs):
            if args[:3] == ["git", "cat-file", "blob"]:
                raise OSError("blob read unavailable")
            return run(args, **kwargs)

        with patch.object(subprocess, "run", side_effect=unreadable):
            self.assertTrue(plan_sync.decision(self.root, self.task, self.config.workflow.sync, "after")[0])

    def test_only_completed_after_event_is_reused_at_the_same_head(self):
        """Planning may change task text without a commit; interrupted writes need reconciliation."""
        self.config.workflow.sync.policy = "always"
        self.config.workflow.sync.events = ["before", "after", "plan"]
        head = workflow.gw.head_sha(self.root)
        for event in ("before", "after", "plan"):
            plan_sync.save(self.root, self.task, self.sync_scope, {"event": event, "head": head, "status": "UNCHANGED"})
            scheduled = plan_sync.schedule(self.root, self.binding, self.adapter, self.config,
                                           self.task, event, head=head if event == "after" else None)
            self.assertEqual(scheduled["status"], "UNCHANGED" if event == "after" else "REQUIRED")
        plan_sync.save(self.root, self.task, self.sync_scope, {"event": "plan", "status": "ERROR", "reason": "response lost"})
        scheduled = plan_sync.schedule(self.root, self.binding, self.adapter, self.config,
                                       self.task, "after", head=head)
        self.assertEqual(scheduled["status"], "ERROR")
        queued = scheduled.pop("queued")
        self.assertEqual(plan_sync.describe(self.root, self.task, self.sync_scope, self.config)["last_result"], scheduled)
        self.assertIn("--reconcile FILE", self.run_workflow("inspect", "1")["next_step"])
        # The request survives the pending run and appears once that run is resolved.
        plan_sync.save(self.root, self.task, self.sync_scope, {"event": "plan", "status": "UPDATED"})
        self.assertEqual(plan_sync.last_result(self.root, self.task, self.sync_scope), queued)
        self.assertIn("workflow sync 1 --event after", self.run_workflow("inspect", "1")["next_step"])
        with patch.object(workflow, "execute", return_value={"report": "Sync: UNCHANGED\n", "route": {},
                                                           "diagnostics": {"usage": None}}):
            self.run_workflow("sync", "1", "--event", "after", "--managed")
        self.assertEqual(plan_sync.last_result(self.root, self.task, self.sync_scope)["status"], "UNCHANGED")

    def test_scheduling_from_an_older_commit_preserves_newer_requests(self):
        """A stale checkout cannot hide a newer request during or after an ordinary run."""
        self.config.workflow.sync.policy = "always"
        self.config.workflow.sync.events = ["plan"]
        gw = workflow.gw
        earlier = gw.head_sha(self.root)
        linked = Path(self.directory.name) / "earlier"
        gw.git(self.root, "worktree", "add", "--detach", str(linked), earlier)

        def schedule(root):
            return plan_sync.schedule(root, self.binding, self.adapter, self.config, self.task, "plan")

        plan_sync.save(self.root, self.task, self.sync_scope, {"status": "ERROR"})
        self.assertEqual(schedule(linked)["queued"]["head"], earlier)
        gw.git(self.root, "commit", "--allow-empty", "-m", "Later source")
        later = gw.head_sha(self.root)
        queued = schedule(self.root)["queued"]
        self.assertEqual(queued["head"], later)
        self.assertEqual(schedule(linked)["queued"], queued)
        self.assertEqual(plan_sync.queued_request(self.root, self.task, self.sync_scope), queued)

        plan_sync.save(self.root, self.task, self.sync_scope, {"status": "UPDATED"})
        self.assertEqual(schedule(linked), queued)
        self.assertEqual(plan_sync.queued_request(self.root, self.task, self.sync_scope), queued)

        required = schedule(self.root)
        self.assertEqual(required["status"], "REQUIRED")
        self.assertEqual(required["head"], later)
        self.assertIsNone(plan_sync.queued_request(self.root, self.task, self.sync_scope))
        self.assertEqual(schedule(linked), required)
        self.assertEqual(plan_sync.last_result(self.root, self.task, self.sync_scope), required)

    def test_scheduling_at_a_rebased_head_replaces_requests_for_the_old_history(self):
        """A retained pre-rebase commit cannot keep its queued or main request active."""
        self.config.workflow.sync.policy = "always"
        self.config.workflow.sync.events = ["plan"]
        gw = workflow.gw
        fork = gw.head_sha(self.root)
        (self.root / "source.txt").write_text("Plan source\n")
        gw.git(self.root, "add", "source.txt")
        gw.git(self.root, "commit", "-m", "Source decision")
        original = gw.head_sha(self.root)
        old = Path(self.directory.name) / "pre-rebase"
        gw.git(self.root, "worktree", "add", "--detach", str(old), original)
        gw.git(self.root, "switch", "-c", "new-base", fork)
        gw.git(self.root, "commit", "--allow-empty", "-m", "New base")
        gw.git(self.root, "switch", "ab/1-task")
        gw.git(self.root, "rebase", "new-base")
        rebased = gw.head_sha(self.root)
        self.assertFalse(gw._is_ancestor(self.root, original, rebased))
        self.assertFalse(gw._is_ancestor(self.root, rebased, original))

        def schedule(root):
            return plan_sync.schedule(root, self.binding, self.adapter, self.config, self.task, "plan")

        for pending in (False, True):
            with self.subTest(pending=pending):
                plan_sync.save(self.root, self.task, self.sync_scope, {"status": "ERROR" if pending else "UPDATED"})
                first, replacement = schedule(old), schedule(self.root)
                if pending:
                    first, replacement = first["queued"], replacement["queued"]
                    self.assertEqual(plan_sync.queued_request(self.root, self.task, self.sync_scope), replacement)
                else:
                    self.assertEqual(plan_sync.last_result(self.root, self.task, self.sync_scope), replacement)
                self.assertEqual((first["head"], replacement["head"]), (original, rebased))

    def test_sync_from_an_older_worktree_preserves_a_newer_required_receipt(self):
        """Inspect keeps the later Plan sync instruction visible after a stale run succeeds."""
        self.config.workflow.sync.policy = "always"
        self.config.workflow.sync.events = ["plan"]
        gw = workflow.gw
        earlier = gw.head_sha(self.root)
        linked = Path(self.directory.name) / "earlier"
        gw.git(self.root, "worktree", "add", "--detach", str(linked), earlier)
        gw.git(self.root, "commit", "--allow-empty", "-m", "Later source")
        required = plan_sync.schedule(self.root, self.binding, self.adapter, self.config, self.task, "plan")
        self.assertEqual((required["status"], required["head"]), ("REQUIRED", gw.head_sha(self.root)))
        self.assertIsNone(plan_sync.queued_request(self.root, self.task, self.sync_scope))

        with patch.object(workflow, "repository_root", return_value=linked), \
             patch.object(workflow, "execute", return_value={"report": "Sync: UNCHANGED", "route": {},
                                                            "diagnostics": {"usage": None}}):
            result = self.run_workflow("sync", "1", "--managed")
        self.assertEqual((result["status"], result["head"]), ("UNCHANGED", earlier))
        self.assertEqual(plan_sync.queued_request(self.root, self.task, self.sync_scope), required)
        inspected = self.run_workflow("inspect", "1")["plan_sync"]
        self.assertEqual(inspected["last_result"], required)
        self.assertIn("workflow sync 1 --event plan", inspected["next_step"])

    def test_automatic_sync_pins_a_newer_request_from_an_older_linked_worktree(self):
        """A scheduled event uses its recorded source from either receipt even from an older checkout."""
        self.config.workflow.sync.policy = "always"
        self.config.workflow.sync.events = ["plan"]
        gw = workflow.gw
        linked = Path(self.directory.name) / "earlier"
        gw.git(self.root, "worktree", "add", "--detach", str(linked), gw.head_sha(self.root))
        gw.git(self.root, "commit", "--allow-empty", "-m", "Later source")
        (linked / "CLAUDE.md").write_text("Unrelated checkout edits.\n")
        required_head = gw.head_sha(self.root)
        original_head = gw.head_sha(linked)
        for queued in (False, True):
            with self.subTest(queued=queued):
                if queued:
                    plan_sync.save(self.root, self.task, self.sync_scope, {"status": "ERROR"})
                plan_sync.schedule(self.root, self.binding, self.adapter, self.config, self.task, "plan")
                if queued:
                    plan_sync.save(self.root, self.task, self.sync_scope, {"status": "UNCHANGED"})

                with patch.object(workflow, "repository_root", return_value=linked), \
                     patch.object(workflow, "execute", return_value={"report": "Sync: UNCHANGED", "route": {},
                                                                    "diagnostics": {"usage": None}}) as execute:
                    result = self.run_workflow("sync", "1", "--event", "plan", "--managed")
                self.assertEqual((result["status"], result["head"]), ("UNCHANGED", required_head))
                self.assertEqual(execute.call_args.kwargs["assignment"]["pinned_head"], required_head)
                self.assertNotIn("Unrelated checkout edits.", execute.call_args.args[4])
                self.assertEqual(gw.head_sha(linked), original_head)
                self.assertIsNone(plan_sync.queued_request(linked, self.task, self.sync_scope))

    def test_after_sync_preserves_a_required_request_when_its_commit_is_unavailable(self):
        """Sync cannot replace an inaccessible source with unrelated checkout contents."""
        self.config.workflow.sync.policy = "always"
        self.config.workflow.sync.events = ["after"]
        missing = "f" * len(workflow.gw.head_sha(self.root))
        request = plan_sync.schedule(self.root, self.binding, self.adapter, self.config,
                                     self.task, "after", head=missing)

        with patch.object(workflow, "execute") as execute:
            with self.assertRaisesRegex(AgentBoxError, rf"requires commit {missing}"):
                self.run_workflow("sync", "1", "--event", "after", "--managed")
        execute.assert_not_called()
        self.assertEqual(plan_sync.last_result(self.root, self.task, self.sync_scope), request)

    def test_recorded_after_request_survives_linked_worktree_evidence(self):
        """New shared evidence cannot skip a pending request for an already integrated commit."""
        settings = self.config.workflow.sync
        settings.policy, settings.events, settings.paths = "auto", ["after"], ["*.md"]
        gw = workflow.gw
        base = gw.head_sha(self.root)
        (self.root / "plan.md").write_text("Accepted change\n")
        gw.git(self.root, "add", "plan.md")
        gw.git(self.root, "commit", "-m", "Change the plan")
        plan_head = gw.head_sha(self.root)
        (self.root / "logic.py").write_text("pass\n")
        gw.git(self.root, "add", "logic.py")
        gw.git(self.root, "commit", "-m", "Change the code")
        head = gw.head_sha(self.root)
        linked = Path(self.directory.name) / "linked"
        gw.git(self.root, "worktree", "add", "--detach", str(linked), head)
        for queued in (False, True):
            with self.subTest(queued=queued):
                workflow.save_evidence(self.root, self.task, {"base_head": base, "head": head})
                if queued:
                    plan_sync.save(self.root, self.task, self.sync_scope, {"status": "ERROR", "event": "before"})
                request = plan_sync.schedule(self.root, self.binding, self.adapter, self.config,
                                             self.task, "after", head=head)
                if queued:
                    request = request["queued"]
                    plan_sync.save(self.root, self.task, self.sync_scope, {"status": "UNCHANGED", "event": "before"})
                self.assertEqual((request["status"], request["head"]), ("REQUIRED", head))
                evidence = {"base_head": plan_head, "head": head}
                workflow.save_evidence(linked, self.task, evidence)
                self.assertEqual(workflow.read_evidence(self.root, self.task), evidence)
                self.assertEqual(plan_sync.decision(linked, self.task, settings, "after"),
                                 (False, "no changed path matched"))
                with patch.object(workflow, "repository_root", return_value=linked), \
                     patch.object(workflow, "execute", return_value={"report": "Sync: UNCHANGED", "route": {},
                                                                    "diagnostics": {"usage": None}}):
                    result = self.run_workflow("sync", "1", "--event", "after", "--managed")
                self.assertEqual((result["status"], result["event"], result["head"]), ("UNCHANGED", "after", head))
                self.assertIsNone(plan_sync.queued_request(linked, self.task, self.sync_scope))

    def test_after_sync_accepts_a_base_containing_the_integrated_head(self):
        """An after request names the accepted commit even when scheduled from a later base tip."""
        self.config.workflow.sync.policy = "always"
        gw = workflow.gw
        gw.git(self.root, "switch", "main")
        self.task.state = "Done"
        linked = Path(self.directory.name) / "unrelated"
        gw.git(self.root, "worktree", "add", "--detach", str(linked), gw.head_sha(self.root))
        gw.git(linked, "commit", "--allow-empty", "-m", "unrelated work")
        gw.git(self.root, "commit", "--allow-empty", "-m", "integrated task")
        integrated = gw.head_sha(self.root)
        gw.git(self.root, "commit", "--allow-empty", "-m", "later base work")
        plan_sync.schedule(self.root, self.binding, self.adapter, self.config, self.task, "after", head=integrated)
        self.assertIn("workflow sync 1 --event after", self.run_workflow("inspect", "1")["next_step"])

        result = self.run_workflow("sync", "1", "--event", "after", "--native")
        self.assertEqual(result["head"], gw.head_sha(self.root))

    def test_automatic_sync_rechecks_the_request_after_provider_selection(self):
        """Scheduling during provider selection can supersede the request before any sync starts."""
        self.config.workflow.sync.policy = "always"
        self.config.workflow.sync.events = ["plan"]
        gw = workflow.gw
        older = Path(self.directory.name) / "earlier"
        gw.git(self.root, "worktree", "add", "--detach", str(older), gw.head_sha(self.root))
        plan_sync.schedule(older, self.binding, self.adapter, self.config, self.task, "plan")
        gw.git(self.root, "commit", "--allow-empty", "-m", "Later source")
        head = gw.head_sha(self.root)
        select = workflow.candidates

        def schedule_and_select(*args, **kwargs):
            plan_sync.schedule(self.root, self.binding, self.adapter, self.config, self.task, "plan")
            return select(*args, **kwargs)

        with patch.object(workflow, "repository_root", return_value=older), \
             patch.object(workflow, "candidates", side_effect=schedule_and_select), \
             patch.object(workflow, "execute") as execute:
            with self.assertRaisesRegex(AgentBoxError, rf"requires commit {head}"):
                self.run_workflow("sync", "1", "--event", "plan", "--managed")
        execute.assert_not_called()
        result = plan_sync.last_result(self.root, self.task, self.sync_scope)
        self.assertEqual((result["status"], result["head"]), ("REQUIRED", head))

    def test_sync_consumes_only_queued_requests_covered_by_its_commit(self):
        """A queued after descendant stays visible after a run at an older commit completes."""
        settings = self.config.workflow.sync
        settings.policy = "always"
        settings.events = ["after"]
        gw = workflow.gw
        earlier = gw.head_sha(self.root)
        gw.git(self.root, "commit", "--allow-empty", "-m", "Later source")
        later = gw.head_sha(self.root)

        for queued_head, running_head, covered in ((later, later, True), (earlier, later, True), (later, earlier, False)):
            with self.subTest(queued_head=queued_head, running_head=running_head):
                gw.git(self.root, "switch", "--detach", queued_head)
                plan_sync.save(self.root, self.task, self.sync_scope, {"status": "ERROR"})
                queued = plan_sync.schedule(self.root, self.binding, self.adapter, self.config, self.task, "after",
                                            head=queued_head)["queued"]
                plan_sync.save(self.root, self.task, self.sync_scope, {"status": "UPDATED"})
                gw.git(self.root, "switch", "--detach", running_head)
                with patch.object(workflow, "execute", return_value={"report": "Sync: UNCHANGED", "route": {},
                                                                   "diagnostics": {"usage": None}}):
                    result = self.run_workflow("sync", "1", "--managed")
                self.assertEqual(result["head"], running_head)
                self.assertEqual(result["status"], "UNCHANGED")
                self.assertEqual(plan_sync.queued_request(self.root, self.task, self.sync_scope), None if covered else queued)
                self.assertEqual(plan_sync.last_result(self.root, self.task, self.sync_scope), result if covered else queued)

    def test_sync_started_after_a_queued_before_request_fulfills_it(self):
        """A run that starts after the request reads current task text, so inspect must not ask for it again."""
        settings = self.config.workflow.sync
        settings.policy = "always"
        settings.events = ["before"]
        plan_sync.save(self.root, self.task, self.sync_scope, {"status": "ERROR"})
        queued = plan_sync.schedule(self.root, self.binding, self.adapter, self.config, self.task, "before")["queued"]
        plan_sync.save(self.root, self.task, self.sync_scope, {"status": "UPDATED"})
        with patch.object(workflow, "execute", return_value={"report": "Sync: UNCHANGED", "route": {},
                                                           "diagnostics": {"usage": None}}):
            result = self.run_workflow("sync", "1", "--event", "before", "--managed")
        self.assertEqual((result["status"], result["event"], result["head"]), ("UNCHANGED", "before", queued["head"]))
        self.assertIsNone(plan_sync.queued_request(self.root, self.task, self.sync_scope))
        self.assertEqual(plan_sync.last_result(self.root, self.task, self.sync_scope), result)

    def test_failed_manual_sync_keeps_the_scheduled_after_request(self):
        """A provider rejection before work leaves the after event and commit visible in inspect."""
        self.config.workflow.sync.policy = "always"
        head = workflow.gw.head_sha(self.root)
        failure = workflow.NoSyncProvider("No available plan sync provider", [])
        for queued in (False, True):
            with self.subTest(queued=queued):
                if queued:
                    plan_sync.save(self.root, self.task, self.sync_scope, {"status": "ERROR"})
                request = plan_sync.schedule(self.root, self.binding, self.adapter, self.config,
                                             self.task, "after", head=head)
                if queued:
                    request = request["queued"]
                    plan_sync.save(self.root, self.task, self.sync_scope, {"status": "UNCHANGED"})
                self.assertEqual((request["status"], request["event"], request["head"]), ("REQUIRED", "after", head))

                with patch.object(workflow, "execute", side_effect=failure), self.assertRaises(workflow.NoSyncProvider):
                    self.run_workflow("sync", "1", "--managed")
                inspected = self.run_workflow("inspect", "1")["plan_sync"]
                self.assertEqual(inspected["last_result"], request)

    def test_required_sync_preserves_the_scheduled_commit_and_only_the_latest_failure(self):
        """Manual retries may read a newer checkout, but must leave the original event actionable."""
        self.config.workflow.sync.policy = "always"
        request = plan_sync.schedule(self.root, self.binding, self.adapter, self.config, self.task, "after",
                                     head=workflow.gw.head_sha(self.root))
        self.assertEqual(request["status"], "REQUIRED")
        workflow.gw.git(self.root, "commit", "--allow-empty", "-m", "Newer checkout")
        for index, tool in enumerate(("history", "inspect_path", None)):
            with self.subTest(tool=tool):
                report = f"Read attempt {index} failed.\nSync: ERROR" if tool else ""
                fields = {"permission_denials": [{"tool_name": f"mcp__scope__{tool}"}]} if tool else {}
                base = Path(self.directory.name) / f"required-retry-{index}"
                with self.claude_sync_fixture(base, [("tracker", dict(action="get", task="1"))],
                                              report, result_fields=fields, exit_code=int(not tool)):
                    with self.assertRaises(workflow.NoSyncProvider):
                        self.run_workflow("sync", "1", "--managed")
                    saved = self.run_workflow("inspect", "1")["plan_sync"]["last_result"]
                for field in ("event", "head", "command", "status"):
                    self.assertEqual(saved[field], request[field])
                self.assertEqual(saved["failures"][-1]["stage"], "execution")
                if tool:
                    self.assertEqual(saved["report"], report)
                    self.assertEqual(saved["provider_tool_issues"], [{"category": "permission_denied", "tool": tool}])
                else:
                    self.assertNotIn("report", saved)
                    self.assertNotIn("provider_tool_issues", saved)

    def test_required_reconciliation_restores_a_cleared_queue_unless_superseded(self):
        """A blocked run leaves its original queued request recoverable alongside later scheduling."""
        settings = self.config.workflow.sync
        settings.policy, settings.events = "always", ["after", "plan"]
        gw = workflow.gw
        earlier = gw.head_sha(self.root)
        gw.git(self.root, "commit", "--allow-empty", "-m", "Integrated work")
        integrated = gw.head_sha(self.root)

        for event, head in (("after", earlier), ("plan", integrated)):
            with self.subTest(event=event, head=head):
                plan_sync.clear_queued(self.root, self.task, self.sync_scope)
                plan_sync.save(self.root, self.task, self.sync_scope, {"status": "ERROR"})
                displaced = plan_sync.schedule(self.root, self.binding, self.adapter, self.config,
                                               self.task, "after", head=integrated)["queued"]
                plan_sync.save(self.root, self.task, self.sync_scope, {"status": "UNCHANGED"})
                self.run_workflow("sync", "1", "--native")
                self.assertIsNone(plan_sync.queued_request(self.root, self.task, self.sync_scope))

                self.report.write_text("A decision is still needed.\nSync: BLOCKED\n")
                blocked = self.run_workflow("sync", "1", "--result", str(self.report))
                self.assertEqual(blocked["status"], "BLOCKED")
                self.assertNotIn("displaced", blocked)
                replacement = plan_sync.schedule(self.root, self.binding, self.adapter, self.config,
                                                 self.task, event, head=head)["queued"]
                self.report.write_text("Verified that the pending work still requires sync.\nSync: REQUIRED\n")
                self.run_workflow("sync", "1", "--reconcile", str(self.report))
                self.assertEqual(plan_sync.queued_request(self.root, self.task, self.sync_scope),
                                 displaced if head == earlier else replacement)

    def test_initial_quota_rejections_reach_the_first_working_sync_without_reconciliation(self):
        """An exhausted API opens the next configured route, even when two models share its quota."""
        first = candidate("claude", "one", "high")
        second = candidate("claude", "two", "high")
        last = candidate("codex", "three", "high")
        envelope = (Path(__file__).parent / "fixtures/claude-initial-quota.json").read_text()
        def command(route, role, root, result, read_paths, *, environment=None):
            if route["provider"] == "claude":
                return [sys.executable, "-c", "import sys; print(sys.argv[1]); sys.exit(1)", envelope,
                        "--mcp-config", "{}"]
            return [sys.executable, "-c", "from pathlib import Path; import sys; "
                    "Path('..', 'tracker-read').touch(); Path(sys.argv[1]).write_text('Sync: UNCHANGED')",
                    str(result), "-C", str(root), "-"]

        self.config.workflow.sync.models = [first, second]
        with patch.object(provider_runner, "build_command", side_effect=command):
            with self.assertRaisesRegex(workflow.NoSyncProvider, "No available plan sync provider"):
                self.run_workflow("sync", "1", "--managed")
            self.assertEqual(plan_sync.last_result(self.root, self.task, self.sync_scope)["status"], "REQUIRED")
            self.config.workflow.sync.models.append(last)
            result = self.run_workflow("sync", "1", "--managed")
        self.assertEqual((result["status"], result["route"]["model"]), ("UNCHANGED", "three"))
        self.assertEqual([(f["model"], f["stage"]) for f in result["failures"]],
                         [("one", "initial-rejection"), ("two", "initial-rejection")])

    def test_unwritable_role_setup_leaves_sync_required_without_dispatch(self):
        """Only a launched provider can leave uncertain writes requiring reconciliation."""
        from agent_box import role_tools
        self.config.workflow.sync.models = [candidate("claude", "one", "high")]
        with patch.object(role_tools, "server", side_effect=OSError(28, "private-path")) as server, \
                self.assertRaises(workflow.NoSyncProvider) as failed:
            self.run_workflow("sync", "1", "--managed")
        server.assert_called_once()
        self.assertNotIn("private-path", str(failed.exception))
        self.assertEqual(failed.exception.failures[0]["stage"], "preflight")
        self.assertEqual(plan_sync.last_result(self.root, self.task, self.sync_scope)["status"], "REQUIRED")

    def test_missing_proxy_handoff_is_retryable_before_any_provider_launch(self):
        """A shared setup failure stops every candidate before launch and cannot leave tracker writes."""
        from agent_box import config, external_launch
        self.config.workflow.sync.models.append(candidate("claude", "fallback", "high"))
        selected = workflow.candidates(self.config, "sync", None)
        missing = str(self.root / "private-filename")
        for variable in (config.AGENT_PROXY_FILE, external_launch.BASELINE_ENV):
            with (self.subTest(variable=variable), patch.dict(os.environ, {variable: missing}),
                  patch.object(workflow, "candidates", return_value=selected),
                  patch.object(config, "effective_config", return_value=self.config),
                  patch.object(provider_runner, "subprocess", wraps=subprocess) as runner,
                  self.assertRaises(workflow.NoSyncProvider) as caught):
                os.environ.pop(config.AGENT_PROXY_ACTIVE, None)
                self.run_workflow("sync", "1", "--managed")
            runner.Popen.assert_not_called()
            self.assertEqual([(failure["category"], failure["stage"]) for failure in caught.exception.failures],
                             [("configuration", "preflight")] * 2)
            saved = plan_sync.last_result(self.root, self.task, self.sync_scope)
            self.assertEqual(saved["status"], "REQUIRED")
            self.assertNotIn(missing, str(saved))
        with patch.object(workflow, "run", return_value="Sync: UNCHANGED"):
            self.assertEqual(self.run_workflow("sync", "1", "--managed")["status"], "UNCHANGED")

    def test_invalid_child_environment_leaves_sync_required_without_dispatch(self):
        """A process creation error precedes tracker writes and needs no reconciliation."""
        with patch.object(provider_runner, "managed_environment", return_value={"KEY": "synthetic\0value"}), \
                patch.object(provider_runner, "build_command", return_value=["/bin/true", "-C", ".", "-"]), \
                self.assertRaises(workflow.NoSyncProvider) as caught:
            self.run_workflow("sync", "1", "--managed")
        self.assertEqual(caught.exception.failures[0]["stage"], "launch")
        saved = plan_sync.last_result(self.root, self.task, self.sync_scope)
        self.assertEqual(saved["status"], "REQUIRED")
        self.assertNotIn("synthetic", json.dumps(saved))
        with patch.object(workflow, "run", return_value="Sync: UNCHANGED"):
            self.assertEqual(self.run_workflow("sync", "1", "--managed")["status"], "UNCHANGED")

    def test_provider_failure_after_dispatch_tells_the_next_model_what_was_written(self):
        """Another model finishes the sync; only a tracker write that may still be running stops the list."""
        selected = {**candidate("codex", "one", "high"), "fallbacks": [candidate("claude", "two", "high")]}
        late = ProviderFailure("quota after edit", "quota")
        late.diagnostic = {"confirmed_updates": [{"task": "2", "comment": "71"}]}
        checkpoint = Mock()
        with patch.object(workflow, "run", side_effect=[late, "Sync: UPDATED"]) as run:
            result = workflow.execute(self.config.workflow, selected, "sync", self.root, "brief",
                                      on_sync_checkpoint=checkpoint)
        self.assertEqual(result["route"]["model"], "two")
        self.assertNotIn("Recorded writes", run.call_args_list[0].args[3])
        self.assertIn('"comment": "71"', run.call_args_list[1].args[3])
        checkpoint.assert_called_once_with({"previous_writes": [
            {"stopped": "quota", "confirmed_updates": [{"task": "2", "comment": "71"}]}]})
        late.diagnostic = {"unconfirmed_write": {"task": "2", "action": "update"}}
        with patch.object(workflow, "run", side_effect=late) as run:
            with self.assertRaisesRegex(AgentBoxError, "may have written.*may still be running"):
                workflow.execute(self.config.workflow, selected, "sync", self.root, "brief")
        self.assertEqual(run.call_count, 1)
        with patch.object(workflow, "run", side_effect=[ProviderFailure("missing CLI", "unavailable", stage="launch"),
                                                       "Sync: UNCHANGED"]) as run:
            result = workflow.execute(self.config.workflow, selected, "sync", self.root, "brief")
        self.assertEqual(run.call_count, 2)
        self.assertEqual(result["route"]["model"], "two")

    def test_the_next_agent_may_journal_updates_that_earlier_agents_left(self):
        """Only tasks whose comment is still missing are granted, across launches and within one."""
        writes = [{"stopped": "ERROR", "outstanding_updates": [{"task": "2"}, {"task": "3"}]},
                  {"stopped": "quota", "confirmed_updates": [{"task": "2", "comment": "71"}]}]
        self.assertEqual(workflow.unjournaled_updates(writes), ["3"])
        self.assertEqual(workflow.unjournaled_updates([{
            "confirmed_updates": [{"task": "2", "comment": "71"}], "outstanding_updates": [{"task": "2"}]}]), ["2"])
        # A lost reply hides whether the update landed; a comment without one still has its own obligation.
        for action, expected in (("update", ["5"]), ("comment", [])):
            self.assertEqual(workflow.unjournaled_updates([{"unconfirmed_write": {"action": action, "task": "5"}}]), expected)
        plan_sync.save(self.root, self.task, self.sync_scope, {
            "status": "ERROR", "backend": "managed", "event": "plan", "head": workflow.gw.head_sha(self.root),
            "outstanding_updates": writes[0]["outstanding_updates"]})
        self.config.workflow.sync.models.append(candidate("codex", "second", "high"))
        late = ProviderFailure("cut off", "quota")
        late.diagnostic = {"confirmed_updates": [{"task": "2", "comment": "71"}],
                           "outstanding_updates": [{"task": "4", "stage": "updated"}]}
        with patch.object(workflow, "run", side_effect=[late, "Sync: UPDATED"]) as run:
            self.run_workflow("sync", "1", "--managed")
        self.assertEqual([call.args[0]["assignment"]["unjournaled"] for call in run.call_args_list],
                         [["2", "3"], ["3", "4"]])

    def test_inspect_repeats_the_model_the_user_named(self):
        """A named model has no substitute, so the suggested command may not switch to the configured list."""
        named = "codex:sync:high"
        with patch.object(workflow, "run", side_effect=ProviderFailure("cut off", "quota")), \
                patch.object(workflow, "preflight"), self.assertRaises(AgentBoxError):
            self.run_workflow("sync", "1", "--managed", "--model", named)
        self.assertIn(f"workflow sync 1 --event manual --model {named}", self.run_workflow("inspect", "1")["next_step"])

    def test_launched_minimax_configuration_error_leaves_sync_required(self):
        """A CLI settings error before any events wrote nothing, so correcting the settings is enough."""
        from agent_box import config, mcode_launch

        selected = dict(candidate("mcode", "minimax/MiniMax-M3", "default"), fallbacks=[])

        def managed(route, role, api_config, private, env, *args, **kwargs):
            return ["mcode"], env, private, {}, set(), private / "tool-failed"

        with (patch.object(config, "effective_config", return_value=self.config),
              patch.object(workflow, "candidates", return_value=selected),
              patch.object(mcode_launch, "managed", side_effect=managed),
              patch.object(provider_runner, "subprocess", wraps=subprocess) as runner):
            for code, category in ((3, "configuration"), (2, "unsupported")):
                with self.subTest(code=code):
                    runner.Popen.reset_mock()
                    runner.Popen.return_value = Mock(returncode=code)
                    with self.assertRaisesRegex(workflow.NoSyncProvider, "No available plan sync provider") as caught:
                        self.run_workflow("sync", "1", "--managed")
                    runner.Popen.assert_called_once()
                    failure, = caught.exception.failures
                    self.assertEqual((failure["category"], failure["stage"]), (category, "execution"))
                    self.assertEqual(plan_sync.last_result(self.root, self.task, self.sync_scope)["status"], "REQUIRED")

    def test_rejected_opener_then_invalid_backup_can_retry_after_configuration_repair(self):
        """An unusable backup does not end the list, and no launch means no tracker writes to continue from."""
        self.config.workflow.sync.models += [candidate("claude", "two", "high"), candidate("codex", "three", "high")]
        failures = [ProviderFailure("Initial quota rejection", "quota", stage="initial-rejection"),
                    ProviderFailure("Unsupported setting", "unsupported", stage="preflight"),
                    ProviderFailure("Missing CLI", "unavailable", stage="preflight")]
        with patch.object(workflow, "run", side_effect=failures) as run:
            with self.assertRaisesRegex(AgentBoxError, "No available plan sync provider"):
                self.run_workflow("sync", "1", "--managed")
        self.assertEqual(run.call_count, 3)
        self.assertEqual(plan_sync.last_result(self.root, self.task, self.sync_scope)["status"], "REQUIRED")
        with patch.object(workflow, "run", return_value="Sync: UNCHANGED"):
            self.assertEqual(self.run_workflow("sync", "1", "--managed")["status"], "UNCHANGED")

    def test_project_scope_and_launch_pin_reach_the_live_role_without_a_native_substitute(self):
        self.config = apply(self.config, {"workflow": {"sync": {"scope": "parent", "references": False}}})
        # dispatch's config mock holds the original object, so exercise the shared helper directly.
        opened = plan_sync.run(self.root, self.binding, self.adapter, self.config, self.task, native=True)
        from test_text_delivery import delivered_bytes
        prepared = delivered_bytes(opened["input"]).decode()
        self.assertIn("Assigned role: sync", prepared.splitlines())
        self.assertIn("Scope: parent tree 1", prepared)
        self.assertIn("References: false", prepared)
        self.config.workflow.pins["sync"] = [candidate("claude", "pinned", "high")]
        route = workflow.execution(self.config, "sync", None, "1")
        self.assertEqual(route["models"], "--sync")
        self.assertEqual(route["native"], {})

    def test_outcome_position_and_presentation_do_not_repeat_completed_tracker_writes(self):
        """A heading-style summary and a trailing outcome convey the same explicit result."""
        for marker in ("Sync: UPDATED", "**Sync: UPDATED**", "`Sync: UPDATED`", " \tSync:\tUPDATED \t"):
            for parts in ((marker, "Task 5 reread; correction saved."),
                          ("Task 5 reread.", marker, "Correction saved."),
                          ("Task 5 reread; correction saved.", marker)):
                report = "\r\n".join(parts) + "\r\n\r\n"
                with self.subTest(parts=parts):
                    result = plan_sync.complete(self.root, self.task, self.sync_scope, self.config, {}, report)
                    self.assertEqual(result["status"], "UPDATED")
                    self.assertEqual(result["report"], report)
                    self.assertEqual(plan_sync.outcome(report, reconciliation=True), "UPDATED")

    def test_sync_example_leaves_possible_tracker_writes_pending_reconciliation(self):
        """A quoted outcome cannot settle uncertain writes or allow an automatic retry."""
        for example in ("~~~\nSync: UNCHANGED\n~~~", "```text\n**Sync: UPDATED**\n```",
                        "<!--\nSync: UPDATED\n-->", "> Example\nSync: UPDATED", "    Sync: UPDATED",
                        "\n\tExample\n\tSync: UPDATED", "\n    Example\n\n \t**Sync: UPDATED**",
                        "\n\tSync: UPDATED\n\tExample", "\n\t`Sync: UPDATED`\n\n    Example"):
            report = "Could not verify the write.\n" + example
            result = {}
            with self.subTest(example=example), self.assertRaisesRegex(AgentBoxError, "--reconcile"):
                plan_sync.complete(self.root, self.task, self.sync_scope, self.config, result, report)
            self.assertEqual((result["status"], result["report"]), ("ERROR", report))
            with self.assertRaises(AgentBoxError):
                plan_sync.outcome(report, reconciliation=True)

    def test_missing_unknown_or_repeated_outcomes_are_never_guessed(self):
        """One valid marker must not conceal a second malformed or contradictory status."""
        cases = (("No drift found.", "missing standalone"),
                 ("No changes. Sync: UNCHANGED", "missing standalone"),
                 ("Sync: COMPLETE", "malformed or unknown"),
                 ("**Sync: UNCHANGED", "malformed or unknown"),
                 ("Sync: REQUIRED", "malformed or unknown"),
                 ("Sync: UNCHANGED\nSync: UNCHANGED", "multiple Sync"),
                 ("Sync: UNCHANGED\n**Sync: ERROR**", "multiple Sync"),
                 ("Sync: UNCHANGED\n`Sync: UNKNOWN`", "multiple Sync"),
                 ("Sync: UNCHANGED\n__Sync: ERROR__", "multiple Sync"),
                 ("Sync: UNCHANGED\n**Sync: ERROR", "multiple Sync"))
        for report, reason in cases:
            with self.subTest(report=report), self.assertRaisesRegex(AgentBoxError, reason):
                plan_sync.outcome(report)

    def test_malformed_native_and_managed_reports_survive_until_verified_reconciliation(self):
        """A rejected final answer must remain inspectable without replaying possible tracker writes."""
        report = "Task 2 correction saved; the report omitted its outcome.\n"
        recovery = "**Sync: UPDATED**\nTask 2 reread: correction saved, scope complete.\n"
        for native in (True, False):
            with self.subTest(native=native), patch.object(workflow, "candidates", return_value={"provider": "codex", "fallbacks": []}), \
                    patch.object(workflow, "execute", return_value={"report": report, "route": {},
                                                                   "diagnostics": {"usage": None}}) as execute:
                if native:
                    self.run_workflow("sync", "1", "--native")
                    self.report.write_text(report)
                with self.assertRaisesRegex(AgentBoxError, "Invalid plan sync report.*original report retained"):
                    self.run_workflow("sync", "1", *(["--result", str(self.report)] if native else ["--managed"]))
                saved = plan_sync.last_result(self.root, self.task, self.sync_scope)
                self.assertEqual((saved["status"], saved["report"]), ("ERROR", report))
                self.assertIn("missing standalone Sync line", saved["reason"])
                inspected = self.run_workflow("inspect", "1")
                self.assertEqual(inspected["plan_sync"]["last_result"]["report"], report)
                self.assertIn("--reconcile FILE", inspected["next_step"])
                self.report.write_text(recovery)
                result = self.run_workflow("sync", "1", "--reconcile", str(self.report))
                self.assertEqual(result["status"], "UPDATED")
                self.assertEqual(result["report"], report)
                self.assertEqual(result["reconciliation"]["report"], recovery)
                self.assertEqual(execute.call_count, 0 if native else 1)

    def test_external_source_is_refused_before_dispatch(self):
        self.task.project = "other"
        with patch.object(workflow, "execute") as execute:
            with self.assertRaisesRegex(AgentBoxError, "outside"):
                self.run_workflow("sync", "1", "--native")
            execute.assert_not_called()

    def test_sync_failure_names_the_private_diagnostic_from_any_checkout(self):
        """A relative artifact reference is unusable from the coordinator's working directory."""
        failure = ProviderFailure("rejected", "quota", stage="initial-rejection")
        failure.diagnostic = {"artifact": "provider-failures/fixture.json", "role": "sync"}
        with patch.object(workflow, "run", side_effect=failure), self.assertRaises(workflow.NoSyncProvider) as caught:
            self.run_workflow("sync", "1", "--managed")
        expected = str(provider_runner.WORKFLOW_STATE / failure.diagnostic["artifact"])
        self.assertEqual(caught.exception.failures[0]["diagnostic"], expected)
        self.assertIn(expected, str(caught.exception))
        saved = self.run_workflow("inspect", "1")["plan_sync"]["last_result"]
        self.assertEqual(saved["failures"][0]["diagnostic"], expected)

    def test_failed_run_is_visible_and_never_reinterpreted_as_no_drift(self):
        with patch.object(workflow, "candidates", return_value={"provider": "codex", "fallbacks": []}), \
                patch.object(workflow, "execute", side_effect=AgentBoxError("lost response")):
            with self.assertRaisesRegex(AgentBoxError, "writes may have completed"):
                self.run_workflow("sync", "1", "--managed")
        self.assertEqual(plan_sync.last_result(self.root, self.task, self.sync_scope)["status"], "ERROR")

    def test_stale_native_result_cannot_close_a_changed_source(self):
        """After a commit, direct the coordinator to verify the original work instead of rerunning it."""
        opened = self.run_workflow("sync", "1", "--native")
        workflow.gw.git(self.root, "commit", "--allow-empty", "-m", "new source")
        self.report.write_text("Sync: UNCHANGED\n")
        with self.assertRaisesRegex(AgentBoxError, "head changed") as refused:
            self.run_workflow("sync", "1", "--result", str(self.report))
        self.assertIn(opened["head"], str(refused.exception))
        self.assertIn("workflow sync 1 --reconcile FILE", str(refused.exception))

    def test_before_request_keeps_the_task_head_after_a_checkout_switch(self):
        """Another task can switch branches during the tracker reread after begin."""
        self.config.workflow.sync.policy = "auto"
        self.config.workflow.sync.events = ["before"]
        gw = workflow.gw
        gw.git(self.root, "commit", "--allow-empty", "-m", "task 1 work")
        task_head = gw.head_sha(self.root)
        gw.git(self.root, "switch", "-c", "ab/2-other", "main")

        def get_task(_task_id):
            if gw.current_branch(self.root) == "ab/1-task":
                with workflow.lock(self.root, "review-budget", task="2"), workflow.lock(self.root, "work"):
                    gw.git(self.root, "switch", "ab/2-other")
            return self.task

        self.adapter.get.side_effect = get_task
        begun = self.run_workflow("begin", "1", "--resume")

        self.assertEqual(gw.current_branch(self.root), "ab/2-other")
        request = begun["plan_sync"]
        self.assertEqual(request["head"], task_head)
        self.assertEqual(plan_sync.last_result(self.root, self.task, self.sync_scope), request)

    def test_finishing_a_parent_for_review_does_not_request_after_sync(self):
        """The transition to In review leaves after sync for landing."""
        self.config.workflow.sync.policy = "always"
        with patch.object(workflow, "_finish", return_value={"task": "1", "state": "In review"}):
            self.assertNotIn("plan_sync", self.run_workflow("finish", "1"))

    def test_sync_stdio_delivers_long_text_once_after_source_read(self):
        """No shell or command-size filter may reinterpret an assigned Unicode description."""
        from agent_box import role_tools, runtime
        with tempfile.TemporaryDirectory() as tmp:
            private = Path(tmp)
            stub = private / "tracker.py"
            stub.write_text(
                "import json, os, sys\nfrom pathlib import Path\n"
                f"assert os.environ['AGENT_BOX_RUNTIME_CONFIG'] == {str(Path.cwd() / 'fixture')!r}\n"
                "assert os.environ['AGENT_BOX_SYNC_SCOPE'] == 'same-assignment'\n"
                "assert 'ANTHROPIC_API_KEY' not in os.environ\n"
                "assert os.environ['https_proxy'] == 'http://coordinator'\n"
                "assert os.environ['NO_PROXY'] == 'tracker.test'\n"
                "assert 'Http_Proxy' not in os.environ and 'SSL_CERT_FILE' not in os.environ\n"
                "out=Path(__file__).with_suffix('.out')\n"
                "if sys.argv[2] == 'comment': assert sys.stdin.read() == 'verified'\n"
                "if sys.argv[2] == 'update':\n"
                "    assert sys.argv[1:] == ['tracker','update','1','--revision=rev','--description-file','-']\n"
                "    assert os.environ['AGENT_BOX_SYNC_PARENT'] == '42'\n"
                "    with out.open('xb') as f: f.write(sys.stdin.read().encode())\n"
                "print(json.dumps({'id':'1','description':out.read_bytes().decode() if out.exists() else ''}))\n")
            baseline = private / "baseline"
            baseline.write_text(json.dumps({"https_proxy": "http://coordinator", "Http_Proxy": None}))
            with patch.object(runtime, "helper", return_value=[sys.executable, "-I", "-S", str(stub)]), \
                    patch.dict(os.environ, clear=True, AGENT_BOX_RUNTIME_CONFIG="fixture", NO_PROXY="tracker.test",
                               https_proxy="http://outer", Http_Proxy="http://outer", AGENT_BOX_API_BASELINE=str(baseline)):
                server, failed = role_tools.server({"assignment": {"parent": "42", "source": "1", "scope": "same-assignment"}},
                                                   "sync", private, self.root, [])
            body = "## Пример 🦊\r\n\r\n$(exit 1)\nEOF\r" + "ü" * 12000 + "\r\n"
            operations = [dict(action="get", task="https://tracker/1"),
                          dict(action="update", task="1", revision="rev", text=body),
                          dict(action="get", task="1"), dict(action="comment", task="1", text="verified")]
            request = "".join(json.dumps(dict(id=i, method="tools/call", params=dict(name="tracker", arguments=op)))
                              + "\n" for i, op in enumerate(operations))
            replies = subprocess.check_output([server["command"], *server["args"]], input=request, text=True,
                                              env=dict(AGENT_BOX_RUNTIME_CONFIG="wrong",
                                                       ANTHROPIC_API_KEY="synthetic", Http_Proxy="http://model",
                                                       https_proxy="http://model", NO_PROXY="", SSL_CERT_FILE="model"), timeout=10)
            self.assertEqual(len(replies.splitlines()), 4)
            self.assertFalse(list(private.glob("journal-*")))
            self.assertNotIn("isError", replies)
            self.assertFalse(failed.exists())
            self.assertEqual(stub.with_suffix(".out").read_bytes(), body.encode())

    @contextlib.contextmanager
    def claude_sync_fixture(self, base, calls, report, *, denied=(), pause=False, result_fields=None, exit_code=0):
        """Run the real managed launcher and scope server against disposable stdio peers."""
        from agent_box import config, runtime

        base.mkdir()
        tracker = base / "tracker.py"
        tracker.write_text("""
import json, os, sys
from pathlib import Path

assert os.environ["AGENT_BOX_SYNC_EXECUTOR"] == "1"
assert os.environ["AGENT_BOX_SYNC_SCOPE"]
base = Path(__file__).parent
action = sys.argv[2]
description = base / "description"
revision = "r2" if description.exists() else "r1"
with (base / "operations").open("a") as operations:
    operations.write(action + "\\n")
if action in ("get", "comments") and sys.argv[-1] == "unrelated":
    print(json.dumps({"category": "conflict", "outside_sync_scope": True}), file=sys.stderr)
    sys.exit(2)
if action == "update":
    assert sys.argv[1:] == ["tracker", "update", "1", "--revision=" + revision, "--description-file", "-"]
    with description.open("xb") as target:
        target.write(sys.stdin.buffer.read())
elif action == "comment":
    assert sys.argv[1:] == ["tracker", "comment", "1", "--file", "-"]
    with (base / "journal").open("xb") as target:
        target.write(sys.stdin.buffer.read())
    print(json.dumps({"id": "73"}))
    sys.exit(0)
else:
    assert action == "get"
if action == "get" and description.exists() and (base / "concurrent-edit").exists():
    (base / "concurrent-edit").replace(description)
text = description.read_bytes().decode("utf-8") if description.exists() else ""
print(json.dumps({"id": "1", "description": text, "revision": revision}))
""")
        (base / "calls.json").write_text(json.dumps(dict(calls=calls, result={"result": report, **(result_fields or {})},
                                                        denied=list(denied), pause=pause, exit_code=exit_code)))
        claude = """
import json, subprocess, sys, time
from pathlib import Path

base = Path(sys.argv[1])
server = json.loads(sys.argv[2])["mcpServers"]["scope"]
fixture = json.loads((base / "calls.json").read_text())
assert "using the tracker tool" in sys.stdin.read()

def wait_for(name):
    deadline = time.monotonic() + 10
    while not (base / name).exists():
        assert time.monotonic() < deadline, name
        time.sleep(.01)

with subprocess.Popen([server["command"], *server["args"]], stdin=subprocess.PIPE,
                      stdout=subprocess.PIPE, encoding="utf-8") as child:
    for index, (name, fields) in enumerate(fixture["calls"]):
        request = dict(id=index, method="tools/call", params=dict(name=name, arguments=fields))
        child.stdin.write(json.dumps(request) + "\\n")
        child.stdin.flush()
        reply = json.loads(child.stdout.readline())["result"]
        assert bool(reply.get("isError")) == (index in fixture["denied"]), reply
        if fixture["pause"] and index == 1:
            (base / "active").touch()
            wait_for("resume")
    child.stdin.close()
    assert child.wait(timeout=5) == 0
print(json.dumps(fixture["result"]), flush=True)
if fixture["pause"]:
    (base / "answered").touch()
    wait_for("release")
sys.exit(fixture["exit_code"])
"""

        real_popen = subprocess.Popen
        launches = []

        def launch(argv, **kwargs):
            if Path(argv[0]).name != "claude":
                return real_popen(argv, **kwargs)
            launches.append(argv)
            self.assertEqual(Path(argv[0]).name, "claude")
            self.assertEqual(argv[argv.index("--permission-mode") + 1], "dontAsk")
            self.assertEqual(argv[argv.index("--tools") + 1], "")
            allowed = argv[argv.index("--allowedTools") + 1]
            self.assertEqual(set(allowed.split(",")), {"mcp__scope__inspect_path", "mcp__scope__tracker", "mcp__scope__history"})
            self.assertNotIn("Bash", " ".join(argv))
            self.assertNotIn("--add-dir", argv)
            self.assertFalse(Path(kwargs["cwd"]).is_relative_to(self.root))
            return real_popen(
                [sys.executable, "-c", claude, str(base), argv[argv.index("--mcp-config") + 1]], **kwargs)

        self.config.workflow.sync.models = [candidate("claude", "haiku", "high")]
        self.run_as("claude")
        with patch.dict(os.environ, clear=True), \
                patch.object(runtime, "helper", return_value=[sys.executable, str(tracker)]), \
                patch.object(config, "effective_config", return_value=self.config), \
                patch.object(provider_runner, "SESSION_TEMP_ROOT", base), \
                patch.object(provider_runner.subprocess, "Popen", side_effect=launch):
            yield launches

    def test_claude_transport_without_fast_keeps_the_sync_writer_and_receipt(self):
        """The requested speed stays on the candidate while the receipt records the managed default."""
        base = Path(self.directory.name) / "sync"
        with (self.claude_sync_fixture(base, [("tracker", dict(action="get", task="1"))], "Sync: UNCHANGED") as launches,
              patch.dict(os.environ, {"CLAUDE_CODE_USE_BEDROCK": "1"})):
            writer = self.config.workflow.sync.models[0]
            writer["speed"] = "fast"
            result = self.run_workflow("sync", "1")
        command, = launches
        self.assertNotIn("--settings", command)
        self.assertEqual(writer["speed"], "fast")
        self.assertEqual((result["route"]["speed"], result["route"]["requested_speed"]), ("inherit", "fast"))
        self.assertRegex(result["warnings"][0], "Bedrock.*fast.*default speed")
        self.assertEqual(plan_sync.last_result(self.root, self.task, self.sync_scope), result)

    def test_sync_report_error_keeps_the_writers_speed_warning_after_confirmed_writes(self):
        """The recovery response must describe the actual writer even if an earlier candidate failed."""
        calls = [("tracker", dict(action="get", task="1")),
                 ("tracker", dict(action="update", task="1", text="Changed", revision="r1")),
                 ("tracker", dict(action="get", task="1", canonical_id=True)),
                 ("tracker", dict(action="comment", task="1", text="Verified"))]

        def check(route):
            if route["model"] == "unavailable":
                raise ProviderFailure("Signed out", "authentication", stage="preflight")
            provider_runner.check_settings(route)

        for skipped in (False, True):
            base = Path(self.directory.name) / f"sync-{skipped}"
            stdout = io.StringIO()
            with (self.subTest(skipped=skipped), self.claude_sync_fixture(base, calls, "Missing outcome") as launches,
                  patch.dict(os.environ, {"CLAUDE_CODE_USE_BEDROCK": "1"}),
                  patch.object(workflow, "preflight", side_effect=check), contextlib.redirect_stdout(stdout)):
                models = self.config.workflow.sync.models
                models[0]["speed"] = "fast"
                if skipped:
                    models.insert(0, candidate("claude", "unavailable", "high"))
                self.assertEqual(workflow.main(["sync", "1", "--managed"]), 2)
                saved = plan_sync.last_result(self.root, self.task, self.sync_scope)
                self.assertEqual(saved["confirmed_updates"], [{"task": "1", "comment": "73"}])
                self.assertEqual(len(launches), 1)
                payload = json.loads(stdout.getvalue())
                self.assertIn("--reconcile FILE", payload["error"])
                self.assertEqual(payload["warnings"], saved["warnings"])
                self.assertRegex(payload["warnings"][0], "Bedrock.*fast.*default speed")
                self.assertEqual(len(payload["failures"]), int(skipped))

    def test_managed_claude_fixture_delivers_long_text_on_stdin(self):
        """Managed sync preserves a long description and journal entry byte for byte."""
        header = "# Example\r\n\r\n> $(exit 1) \x60date\x60 EOF & < > ' \"\r\n"
        body = header + "Проверка 東京 🦊\r\n" + "ü" * 12000
        journal = "Verified 🦊\n" + "é" * 11000
        base = Path(self.directory.name) / "sync"
        calls = [("tracker", dict(action="get", task="1")),
                 ("tracker", dict(action="update", task="1", text=body, revision="r1")),
                 ("tracker", dict(action="get", task="1", canonical_id=True)),
                 ("tracker", dict(action="comment", task="1", text=journal))]
        with self.claude_sync_fixture(base, calls, "Sync: UPDATED") as runner:
            result = self.run_workflow("sync", "1")
        self.assertEqual(len(runner), 1)
        self.assertEqual((result["backend"], result["status"]), ("managed", "UPDATED"))
        self.assertEqual(result["confirmed_updates"], [{"task": "1", "comment": "73"}])
        self.assertNotIn("recovery", result)
        self.assertEqual((base / "operations").read_text().splitlines(), ["get", "update", "get", "comment"])
        self.assertEqual((base / "description").read_bytes(), body.encode())
        self.assertEqual((base / "journal").read_bytes(), journal.encode())

    def test_concurrent_edit_before_the_first_reread_still_finishes_managed_sync(self):
        """An update confirmed by its reply can be edited before the agent gets to reread it."""
        base = Path(self.directory.name) / "concurrent-edit"
        calls = [("tracker", dict(action="get", task="1")),
                 ("tracker", dict(action="update", task="1", text="Correction\n- [ ] item", revision="r1")),
                 ("tracker", dict(action="get", task="1", canonical_id=True)),
                 ("tracker", dict(action="comment", task="1", text="Corrected the requirement"))]
        edited = "Correction\n- [x] item"
        with self.claude_sync_fixture(base, calls, "Sync: UPDATED") as runner:
            (base / "concurrent-edit").write_text(edited)
            result = self.run_workflow("sync", "1")
        self.assertEqual(len(runner), 1)
        self.assertEqual(result["status"], "UPDATED")
        self.assertEqual(result["confirmed_updates"], [{"task": "1", "comment": "73"}])
        self.assertNotIn("outstanding_updates", result)
        self.assertNotIn("tool_diagnostics", result)
        self.assertEqual((base / "description").read_text(), edited)
        self.assertEqual((base / "journal").read_text(), "Corrected the requirement")

    def test_codex_events_distinguish_unassigned_failed_and_unfinished_operations(self):
        """A scope server name alone does not grant Codex access to a tool."""
        from agent_box.role_tools import names

        tracker = {"type": "mcp_tool_call", "server": "scope", "tool": "tracker", "id": "first",
                   "arguments": {"task": "private-test-id"}}
        history = dict(tracker, tool="history", id="second")
        save_file = dict(tracker, tool="save_file", id="third")
        foreign = dict(tracker, server="other", tool="ungranted.tool", id="fourth")
        rows = [{"type": "item.started", "item": tracker},
                {"type": "item.completed", "item": foreign},
                {"type": "item.started", "item": history},
                {"type": "item.started", "item": save_file},
                {"type": "item.completed", "item": dict(save_file, status="failed")},
                {"type": "item.completed", "item": dict(tracker, status="failed")},
                {"type": "item.completed", "item": {"type": "agent_message", "text": "Sync: UPDATED"}}]
        stream = io.BytesIO("".join(json.dumps(row) + "\n" for row in rows).encode())
        diagnostic = provider_runner.codex_usage(stream, scope_tools=names("sync"))
        self.assertTrue(diagnostic["scope_failed"])
        self.assertEqual(diagnostic["provider_tool_issues"], [
            {"category": "out_of_scope", "tool": "ungranted.tool"},
            {"category": "out_of_scope", "tool": "save_file"},
            {"category": "operation_failed", "tool": "tracker"},
            {"category": "operation_incomplete", "tool": "history"},
        ])
        self.assertNotIn("private-test-id", repr(diagnostic))

    def test_refused_tracker_write_is_compared_with_the_dispatched_action_and_task(self):
        """A failed update on another task must not invalidate a verified edit and journal."""
        from agent_box import config, role_tools
        from workflow_fixtures import codex_reply

        spec = dict(candidate("codex", "fixture", "high"), assignment={"parent": "", "source": "1"})
        get = dict(action="get", task="1", canonical_id=True)
        update = dict(action="update", task="1", revision="r", text="saved")
        comment = dict(action="comment", task="1", text="verified")
        other = dict(update, task="2")

        def launch(argv, **kwargs):
            scope = json.loads((Path(kwargs["cwd"]).parent / "scope.json").read_text())
            output = kwargs["stdout"]
            item = dict(type="mcp_tool_call", id="failed", server="scope", tool="tracker",
                        status="failed", arguments=refused)
            output.write(json.dumps(dict(type="item.completed", item=item)) + "\n")
            calls = [get, update, get]
            replies = [dict(id="1"), dict(id="1"), dict(id="1", description="saved")]
            if journal:
                calls.append(comment)
                replies.append(dict(id="73"))
            with patch.object(role_tools.subprocess, "run",
                              side_effect=[Mock(returncode=0, stdout=json.dumps(row)) for row in replies]):
                for args in calls:
                    role_tools.tracker(self.root, scope, args)
            if receipts == "damaged":
                Path(scope["failed"]).with_name("tracker-attempted").write_bytes(b"partial")
            if "-o" in argv:
                Path(argv[argv.index("-o") + 1]).write_text(report)
            codex_reply(output, report)
            return Mock(returncode=0)

        with (patch.object(config, "effective_config", return_value=self.config),
              patch.object(provider_runner, "subprocess", wraps=subprocess) as runner):
            runner.Popen.side_effect = launch
            for refused, receipts, denied in (
                    (other, "journaled", False), (update, "journaled", True), (comment, "journaled", True),
                    (comment, "verified", False), ({"action": "update"}, "journaled", True),
                    ({"task": "2"}, "journaled", True), (other, "damaged", True)):
                with self.subTest(refused=refused, receipts=receipts):
                    journal = receipts != "verified"
                    report = "Sync: UPDATED" if journal else "Sync: ERROR"
                    if denied:
                        with self.assertRaises(ProviderFailure) as caught:
                            provider_runner.run(spec, "sync", self.root, "brief")
                        self.assertEqual(caught.exception.category, "denied")
                        self.assertFalse(caught.exception.sync_read_only)
                    else:
                        diagnostics = {}
                        result = provider_runner.run(spec, "sync", self.root, "brief", diagnostics=diagnostics)
                        self.assertEqual(result, report)
                        self.assertEqual(diagnostics["provider_tool_issues"],
                                         [{"category": "operation_failed", "tool": "tracker"}])
                        if journal:
                            self.assertEqual(diagnostics["confirmed_updates"], [{"task": "1", "comment": "73"}])

    def test_unfinished_scoped_reads_reject_the_response_but_allow_sync_fallback(self):
        """An unfinished read cannot attest to success, while an unfinished update also blocks replay."""
        from agent_box import agy_launch, config, mcode_launch, role_tools
        from test_agy_workflow import ROUTE, USAGE, events as agy_events
        from test_mcode_workflow import events, stream

        model = {"modelId": "fixture"}
        report = "Sync: UNCHANGED"

        def managed(route, role, api_config, private, env, *args, **kwargs):
            if provider == "mcode":
                return [provider], env, private, model, role_tools.names(role), private / "tool-failed"
            return [provider], env, Path("/private/work"), ROUTE["model"], {"tracker", "history"}, private / "tool-failed"

        def launch(command, **kwargs):
            output = kwargs["stdout"]
            if provider == "codex":
                item = dict(type="mcp_tool_call", server="scope", tool=tool, id="pending", arguments=arguments)
                output.write(json.dumps(dict(type="item.started", item=item)) + "\n")
                return Mock(returncode=1)
            if provider == "mcode":
                rows = events(model, report)
                call = dict(id="pending", type="tool_call", toolCall=dict(
                    name=f"mcp__scope__{tool}", status=1, arguments=arguments))
                rows.insert(3, dict(rows[3], item=call))
                if truncated_tail is not None:
                    output.buffer.write(stream(rows[:4]) + truncated_tail)
                    return Mock(returncode=1)
                output.buffer.write(stream([dict(row, sequence=i) for i, row in enumerate(rows, 1)]))
            else:
                params = dict(ServerName="scope", ToolName=tool, Arguments=arguments)
                call = dict(step_type="tool", step_index=1, state="ACTIVE", tool_name="call_mcp_tool",
                            tool_info=dict(name="call_mcp_tool", parameters=params))
                answer = dict(step_type="agent_response", step_index=2, state="DONE")
                result = dict(status="SUCCESS", response=report, num_turns=1, usage=USAGE)
                output.buffer.write(agy_events(steps=[call, answer], result=result).read())
            return Mock(returncode=0)

        def run(route, *args, **kwargs):
            if route["model"] == "backup":
                return report
            return provider_runner.run(route, *args, **kwargs)

        with (patch.object(config, "effective_config", return_value=self.config),
              patch.object(agy_launch, "managed", side_effect=managed),
              patch.object(mcode_launch, "managed", side_effect=managed),
              patch.object(provider_runner, "subprocess", wraps=subprocess) as runner,
              patch.object(workflow, "run", side_effect=run) as dispatch):
            runner.Popen.side_effect = launch
            for provider, name, truncated_tail in (
                    ("codex", "fixture", None), ("agy", ROUTE["model"], None),
                    ("mcode", "minimax/MiniMax-M3", None), ("mcode", "minimax/MiniMax-M3", b""),
                    ("mcode", "minimax/MiniMax-M3", b'{"type":')):
                selected = dict(candidate(provider, name, "default"), fallbacks=[candidate("codex", "backup", "high")])
                for tool, arguments in (("history", {}), ("tracker", {"action": "get"}), ("tracker", {"action": "update"})):
                    with self.subTest(provider=provider, tool=tool, arguments=arguments, tail=truncated_tail):
                        dispatch.reset_mock()
                        result = workflow.execute(self.config.workflow, selected, "sync", self.root, "brief")
                        self.assertEqual(result["route"]["model"], "backup")
                        failure, = result["failures"]
                        self.assertEqual(failure["provider_tool_issues"],
                                         [{"category": "operation_incomplete", "tool": tool}])
                        self.assertEqual(failure["category"] == "denied", arguments.get("action") == "update")

    def test_finished_sync_keeps_an_outside_read_diagnostic_without_reconciliation(self):
        """Refused file and tracker probes cannot invalidate a completed audit with no writes."""
        base = Path(self.directory.name) / "outside-read"
        calls = [("tracker", dict(action="get", task="1")),
                 ("inspect_path", {"entry": str(base / "private-location")}),
                 ("inspect_path", {"entry": ".git/private-location"}),
                 ("tracker", dict(action="get", task="unrelated")),
                 ("tracker", dict(action="comments", task="unrelated"))]
        report = "Checked the current task.\nSync: UNCHANGED"
        with self.claude_sync_fixture(base, calls, report) as launches:
            result = self.run_workflow("sync", "1", "--managed")
        self.assertEqual(len(launches), 1)
        self.assertEqual((base / "operations").read_text().splitlines(), ["get", "get", "comments"])
        self.assertEqual((result["status"], result["report"]), ("UNCHANGED", report))
        self.assertEqual(result["tool_diagnostics"], [
            {"tool": "inspect_path", "code": "path_outside_scope", "path": "outside the checkout",
             "message": "File operation is outside the assigned scope"},
            {"tool": "inspect_path", "code": "path_outside_scope", "path": "protected path",
             "message": "File operation is outside the assigned scope"},
            {"tool": "tracker", "action": "get", "code": "tracker_read_outside_scope",
             "message": "Tracker read is outside the assigned scope"},
            {"tool": "tracker", "action": "comments", "code": "tracker_read_outside_scope",
             "message": "Tracker read is outside the assigned scope"}])
        self.assertNotIn("recovery", result)
        self.assertEqual(plan_sync.last_result(self.root, self.task, self.sync_scope), result)

    def test_inspect_names_sync_refusals_without_saving_provider_streams(self):
        """Unauthorized tools still deny sync after a harmless read refusal."""
        base = Path(self.directory.name) / "scope-refusal"
        protected = str(self.root / ".git/private-location")
        calls = [("inspect_path", {"entry": protected}), ("save_file", {"entry": "private-location"})]
        denials = [
            {"tool_name": "unknown.tool", "tool_input": {"text": "private tracker contents"}},
            {"tool_name": "secret\nargument"},
        ]
        with self.claude_sync_fixture(base, calls, "Sync: UNCHANGED", denied=(1,),
                                      result_fields={"permission_denials": denials}):
            with self.assertRaises(AgentBoxError) as caught:
                self.run_workflow("sync", "1", "--managed")
            inspected = self.run_workflow("inspect", "1")["plan_sync"]["last_result"]
        self.assertEqual(inspected["status"], "ERROR")
        paths = [{"tool": "inspect_path", "code": "path_outside_scope",
                  "message": "File operation is outside the assigned scope", "path": "protected path"},
                 {"tool": "save_file", "code": "tool_outside_scope", "message": "Operation is outside the role"}]
        issues = [{"category": "out_of_scope", "tool": "unknown.tool"}, {"category": "out_of_scope"}]
        self.assertEqual(inspected["tool_diagnostics"], paths)
        self.assertEqual(inspected["provider_tool_issues"], issues)
        message = str(caught.exception)
        self.assertIn('"path": "protected path"', message)
        self.assertIn('"tool": "unknown.tool"', message)
        artifact, = (provider_runner.WORKFLOW_STATE / "provider-failures").glob("*.json")
        archive = json.loads(artifact.read_text())
        self.assertEqual(archive["streams"], {})
        self.assertEqual(archive["metadata"]["tool_diagnostics"], paths)
        self.assertEqual(archive["metadata"]["provider_tool_issues"], issues)
        for hidden in (protected, "private-location", "private tracker contents", "secret"):
            self.assertNotIn(hidden, message)
            self.assertNotIn(hidden, json.dumps(inspected))
            self.assertNotIn(hidden, json.dumps(archive))

    def test_success_report_after_confirmed_write_and_denial_requires_reconciliation(self):
        """An exit-zero report after a denied call retains exactly one confirmed journal."""
        base = Path(self.directory.name) / "partial-confirmation"
        body, journal = "Changed requirement", "Verified change"
        calls = [("tracker", dict(action="get", task="1")),
                 ("tracker", dict(action="update", task="1", text=body, revision="r1")),
                 ("tracker", dict(action="get", task="1", canonical_id=True)),
                 ("tracker", dict(action="comment", task="1", text=journal)),
                 ("save_file", dict(entry="private-arguments", text="private content"))]
        denials = [{"tool_name": "mcp__scope__save_file", "tool_input": {"entry": "private-arguments"}},
                   {"tool_name": "mcp__scope__tracker", "tool_input": {"action": "private-action"}},
                   {"tool_name": "unexpected-tool"}]
        with self.claude_sync_fixture(base, calls, "Sync: UPDATED", denied=(4,),
                                      result_fields={"permission_denials": denials}) as launches:
            with self.assertRaisesRegex(AgentBoxError, "tool_outside_scope"):
                self.run_workflow("sync", "1")
            saved = plan_sync.last_result(self.root, self.task, self.sync_scope)
            self.assertEqual(saved["status"], "ERROR")
            self.assertEqual(saved["confirmed_updates"], [{"task": "1", "comment": "73"}])
            self.assertEqual(saved["tool_diagnostics"][0]["code"], "tool_outside_scope")
            self.assertEqual(saved["provider_tool_issues"], [
                {"category": "out_of_scope", "tool": "save_file"},
                {"category": "permission_denied", "tool": "tracker"},
                {"category": "out_of_scope", "tool": "unexpected-tool"},
            ])
            for private in ("mcp__scope__", "private-arguments", "private-action"):
                self.assertNotIn(private, repr(saved))
            self.assertEqual((base / "description").read_text(), body)
            self.assertEqual((base / "journal").read_text(), journal)
            self.report.write_text("Confirmed description and journal after rereading.\nSync: UPDATED\n")
            result = self.run_workflow("sync", "1", "--reconcile", str(self.report))
            self.assertEqual(result["status"], "UPDATED")
            self.assertEqual(len(launches), 1)
        self.assertEqual((base / "operations").read_text().splitlines(), ["get", "update", "get", "comment"])

    def test_failed_claude_envelopes_keep_safe_denials_after_confirmed_sync_writes(self):
        """A nonzero exit or error envelope preserves denial evidence without authorizing replay."""
        body, journal = "Changed requirement", "Verified change"
        calls = [("tracker", dict(action="get", task="1")),
                 ("tracker", dict(action="update", task="1", text=body, revision="r1")),
                 ("tracker", dict(action="get", task="1", canonical_id=True)),
                 ("tracker", dict(action="comment", task="1", text=journal))]
        denials = [{"tool_name": "secret-tool-name\n", "tool_input": {"token": "secret-tool-argument"}},
                   {"tool_name": "mcp__scope__tracker", "tool_input": {"action": "secret-action"}}]
        for name, exit_code, fields, category in (
            ("exit", 1, {}, "quota"),
            ("envelope", 0, {"is_error": True, "subtype": "error_during_execution"}, "quota"),
            ("scope-and-exit", 1, {}, "denied"),
        ):
            base = Path(self.directory.name) / name
            scoped_failure = name == "scope-and-exit"
            # A file write stays outside the sync role.
            operations = [*calls, ("save_file", dict(path="notes.txt", text="x"))] if scoped_failure else calls
            envelope = dict(fields, api_error_status=429, permission_denials=denials)
            with (self.subTest(case=name),
                  self.claude_sync_fixture(base, operations, "Sync: UPDATED", result_fields=envelope,
                                           exit_code=exit_code, denied=(4,) if scoped_failure else ()) as launches):
                with self.assertRaisesRegex(AgentBoxError, "writes may have completed") as caught:
                    self.run_workflow("sync", "1", "--managed")
                saved = plan_sync.last_result(self.root, self.task, self.sync_scope)
                self.assertEqual(saved["status"], "ERROR")
                self.assertIn(f'"category": "{category}"', str(caught.exception))
                self.assertEqual(saved["confirmed_updates"], [{"task": "1", "comment": "73"}])
                self.assertEqual(saved["provider_tool_issues"], [
                    {"category": "out_of_scope"}, {"category": "permission_denied", "tool": "tracker"},
                ])
                for hidden in ("secret-tool-name", "secret-tool-argument", "secret-action", body, journal):
                    self.assertNotIn(hidden, str(caught.exception))
                    self.assertNotIn(hidden, repr(saved))
                self.assertEqual((base / "description").read_text(), body)
                self.assertEqual((base / "journal").read_text(), journal)
                self.report.write_text("Confirmed description and journal after rereading.\nSync: UPDATED\n")
                result = self.run_workflow("sync", "1", "--reconcile", str(self.report))
                self.assertEqual(result["status"], "UPDATED")
                self.assertEqual(result["provider_tool_issues"], saved["provider_tool_issues"])
                self.assertEqual(result["confirmed_updates"], saved["confirmed_updates"])
                self.assertEqual(len(launches), 1)
                self.assertEqual((base / "operations").read_text().splitlines(), ["get", "update", "get", "comment"])

    def test_inspection_shows_tool_issues_before_reconciliation_of_surviving_captures(self):
        """After launcher loss, inspect exposes safe evidence while reconciliation owns the outcome."""
        confirmed = [{"task": "1", "comment": "73"}]
        captured_report = "Capture-only report\nSync: UPDATED"
        for provider, tracker_category in (("claude", "permission_denied"), ("codex", "operation_failed")):
            with self.subTest(provider=provider):
                capture = Path(self.directory.name) / f"agent-box-run-{provider}"
                capture.mkdir(mode=0o700)
                stdout = capture / "stdout"
                if provider == "claude":
                    report_path = stdout
                    report_path.write_text(json.dumps({"result": captured_report, "permission_denials": [
                        {"tool_name": "mcp__scope__" + tool, "tool_input": {"entry": "private-argument"}}
                        for tool in ("save_file", "tracker")
                    ]}))
                else:
                    report_path = capture / "result.json"
                    report_path.write_text(captured_report)
                    stdout.write_text("".join(json.dumps({
                        "type": "item.completed", "item": {
                            "type": "mcp_tool_call", "server": "scope", "tool": tool, "status": "failed",
                            "arguments": {"task": "private-argument"},
                        },
                    }) + "\n" for tool in ("save_file", "tracker")))
                checkpoint = "Earlier checkpoint\nSync: UPDATED" if provider == "codex" else None
                plan_sync.save(self.root, self.task, self.sync_scope, {
                    "status": "RUNNING", "confirmed_updates": confirmed,
                    "recovery": {"provider": provider, "report_path": str(report_path)},
                    **({"report": checkpoint} if checkpoint else {}),
                })
                record = plan_sync.record_path(self.root, self.task, self.sync_scope)
                original = record.read_bytes()
                self.report.write_text("Reread and verified the existing journal.\nSync: UPDATED\n")
                with patch.object(workflow, "execute") as launch:
                    sync = self.run_workflow("inspect", "1")["plan_sync"]
                    prior = sync["last_result"]
                    self.assertIn("--reconcile FILE", sync["next_step"])
                    self.assertEqual(prior["status"], "RUNNING")
                    self.assertEqual(prior["confirmed_updates"], confirmed)
                    self.assertEqual(prior["provider_tool_issues"], [
                        {"category": "out_of_scope", "tool": "save_file"},
                        {"category": tracker_category, "tool": "tracker"},
                    ])
                    self.assertEqual(prior.get("report"), checkpoint)
                    self.assertNotIn("private-argument", repr(prior))
                    self.assertEqual(record.read_bytes(), original)

                    result = self.run_workflow("sync", "1", "--reconcile", str(self.report))
                launch.assert_not_called()
                self.assertEqual(result["reconciliation"]["previous_status"], "RUNNING")
                self.assertEqual(result["report"], checkpoint or captured_report)
                self.assertEqual(result["confirmed_updates"], confirmed)
                self.assertEqual(result["provider_tool_issues"], prior["provider_tool_issues"])
                self.assertNotIn("private-argument", repr(result))

    def test_saved_diagnostics_exclude_tracker_arguments_but_preserve_write_evidence(self):
        """Inspecting a saved failure keeps actionable codes and independent write receipts."""
        diagnostic = {"tool": "tracker", "code": "tracker_read_failed", "action": "get",
                      "message": "Tracker read failed. Retry the same read before proceeding."}
        refused = {"tool": "inspect_path", "code": "path_outside_scope",
                   "message": "File operation is outside the assigned scope"}
        unsafe_paths = ["/private/file", "../private", "docs/.Git/config", "line\nbreak", "x" * 161, ["invalid"]]
        confirmed = [{"task": "1", "comment": "73"}]
        plan_sync.save(self.root, self.task, self.sync_scope, {
            "status": "ERROR", "confirmed_updates": confirmed,
            "tool_diagnostics": [
                {**diagnostic, "task": "APP-91", "text": "private content", "path": "docs/other.md"},
                {**refused, "path": "docs/other.md"},
                *({**refused, "path": path} for path in unsafe_paths),
            ],
            "provider_tool_issues": [
                {"category": "out_of_scope", "tool": "unknown.tool", "arguments": "private content"},
                {"category": "out_of_scope", "tool": "line\nbreak"},
                {"category": "out_of_scope", "tool": "x" * 65},
                {"category": "invalid", "tool": "unknown.tool"},
            ],
        })
        saved = plan_sync.last_result(self.root, self.task, self.sync_scope)
        self.assertEqual(saved["tool_diagnostics"],
                         [diagnostic, {**refused, "path": "docs/other.md"}, *([refused] * len(unsafe_paths))])
        self.assertEqual(saved["provider_tool_issues"],
                         [{"category": "out_of_scope", "tool": "unknown.tool"}, {"category": "out_of_scope"}])
        self.assertEqual(saved["confirmed_updates"], confirmed)

    def test_minimax_refused_grep_keeps_the_completed_sync_and_safe_issue(self):
        """A built-in refusal must not turn a verified read-only result into a replay guard."""
        from agent_box import config, mcode_launch, role_tools
        from test_mcode_workflow import events, stream

        model = {"modelId": "fixture"}
        selected = dict(candidate("mcode", "minimax/MiniMax-M3", "default"), fallbacks=[])

        def managed(route, role, api_config, private, env, root, read_paths, **kwargs):
            server, failed = role_tools.server(route, role, private, root, read_paths, config=api_config)
            scope = json.loads(Path(server["args"][-1]).read_text())
            with patch.object(role_tools.subprocess, "run", return_value=Mock(returncode=0, stdout='{"id":"1"}')):
                role_tools.tracker(root, scope, dict(action="get", task="1"))
            return ["mcode"], env, private, model, role_tools.names(role), failed

        def launch(argv, **kwargs):
            rows = events(model, "Sync: UNCHANGED")
            rows[3:3] = [dict(row, item=dict(id="search", type="tool_call", toolCall=dict(
                name="grep", status=status, arguments="private query"))) for row, status in zip(rows[3:5], (1, 3))]
            kwargs["stdout"].buffer.write(stream([dict(row, sequence=i) for i, row in enumerate(rows, 1)]))
            return Mock(returncode=0)

        with (patch.object(config, "effective_config", return_value=self.config),
              patch.object(workflow, "candidates", return_value=selected),
              patch.object(mcode_launch, "managed", side_effect=managed),
              patch.object(provider_runner, "subprocess", wraps=subprocess) as runner):
            runner.Popen.side_effect = launch
            result = self.run_workflow("sync", "1", "--managed")
        self.assertEqual(result["status"], "UNCHANGED")
        self.assertEqual(result["provider_tool_issues"], [{"category": "permission_denied", "tool": "grep"}])
        self.assertNotIn("private query", repr(result))
        self.assertNotIn("recovery", result)
        self.assertEqual(plan_sync.last_result(self.root, self.task, self.sync_scope), result)

    def test_managed_sync_recovers_from_a_mistyped_commit_and_premature_update(self):
        """The recorded 42-digit mistake must not poison verification or journaling."""
        base = Path(self.directory.name) / "corrected"
        update = dict(action="update", task="1", text="corrected", revision="r1")
        calls = [("history", dict(commit="a" * 42)), ("tracker", update),
                 ("tracker", dict(action="get", task="1")), ("tracker", update),
                 ("tracker", dict(action="get", task="1", canonical_id=True)),
                 ("tracker", dict(action="comment", task="1", text="verified"))]
        with self.claude_sync_fixture(base, calls, "Sync: UPDATED") as launches:
            result = self.run_workflow("sync", "1", "--managed")
        self.assertEqual(len(launches), 1)
        self.assertEqual(result["status"], "UPDATED")
        self.assertEqual(result["confirmed_updates"], [{"task": "1", "comment": "73"}])
        self.assertNotIn("tool_diagnostics", result)
        self.assertNotIn("provider_tool_issues", result)
        self.assertEqual((base / "operations").read_text().splitlines(), ["get", "update", "get", "comment"])

    def test_read_only_sync_failure_leaves_required_and_allows_another_provider(self):
        """A real source read proves work began but cannot create an uncertain tracker write."""
        calls = [("tracker", dict(action="get", task="1"))]
        for index, (report, code) in enumerate((("Sync: ERROR", 0), ("", 1))):
            base = Path(self.directory.name) / f"read-only-{index}"
            with self.claude_sync_fixture(base, calls, report, exit_code=code):
                with self.assertRaises(workflow.NoSyncProvider):
                    self.run_workflow("sync", "1", "--managed")
                saved = plan_sync.last_result(self.root, self.task, self.sync_scope)
                self.assertEqual(saved["status"], "REQUIRED")
                if report:
                    self.assertEqual(saved["report"], report)
                self.assertNotIn("recovery", saved)
            self.assertEqual((base / "operations").read_text().splitlines(), ["get"])

        base = Path(self.directory.name) / "read-only-fallback"
        with self.claude_sync_fixture(base, calls, "Sync: ERROR") as launches:
            self.config.workflow.sync.models.append(candidate("claude", "backup", "high"))
            original = workflow.run

            def dispatch(route, *args, **kwargs):
                if route["model"] == "backup":
                    fixture = base / "calls.json"
                    options = json.loads(fixture.read_text())
                    options["result"] = {"result": "Sync: UNCHANGED"}
                    fixture.write_text(json.dumps(options))
                return original(route, *args, **kwargs)

            with patch.object(workflow, "run", side_effect=dispatch):
                result = self.run_workflow("sync", "1", "--managed")
        self.assertEqual(len(launches), 2)
        self.assertEqual([item["stage"] for item in result["failures"]], ["execution"])
        self.assertEqual((result["status"], result["report"]), ("UNCHANGED", "Sync: UNCHANGED"))
        self.assertEqual((base / "operations").read_text().splitlines(), ["get", "get"])

    def _interrupt_claude_sync(self, report, **environment):
        from agent_box import config

        captures = []
        real_popen = subprocess.Popen

        def launch(argv, *, stdout=None, **kwargs):
            if Path(argv[0]).name != "claude":
                return real_popen(argv, stdout=stdout, **kwargs)
            captures.append(stdout.name)

            def communicate(*args, **kwargs):
                stdout.write(json.dumps({"type": "result", "subtype": "success", "result": report}))
                signal.raise_signal(signal.SIGTERM)

            return Mock(pid=None, returncode=None, communicate=communicate)

        self.config.workflow.sync.models = [candidate("claude", "haiku", "default")]
        with (patch.dict(os.environ, environment, clear=True),
              patch.object(config, "effective_config", return_value=self.config),
              patch.object(provider_runner.subprocess, "Popen", side_effect=launch)):
            with self.assertRaisesRegex(AgentBoxError, "interrupted by a signal"):
                self.run_workflow("sync", "1", "--managed")

        capture, = captures
        return capture

    def test_handled_signal_keeps_final_report_after_capture_cleanup(self):
        """A report written before SIGTERM must survive the managed capture's removal."""
        report = "Task 1 requires no edits. Verified 東京 🦊.\nSync: UNCHANGED\n"
        capture = Path(self._interrupt_claude_sync(report))
        self.assertFalse(capture.parent.exists())
        saved = plan_sync.last_result(self.root, self.task, self.sync_scope)
        self.assertEqual((saved["status"], saved["report"]), ("REQUIRED", report))
        self.assertNotIn("recovery", saved)

    def test_termination_before_the_agent_starts_needs_no_reconciliation(self):
        """Nothing was written yet, unlike after a start, when only a reread can tell."""
        for started in (False, True):
            def setup(*args, on_sync_checkpoint, **kwargs):
                if started:
                    on_sync_checkpoint({"recovery": {"provider": "codex"}})
                signal.raise_signal(signal.SIGTERM)

            with self.subTest(started=started), patch.object(workflow, "run", side_effect=setup), \
                    self.assertRaises(KeyboardInterrupt):
                self.run_workflow("sync", "1", "--managed")
            saved = plan_sync.last_result(self.root, self.task, self.sync_scope)
            self.assertEqual(saved["status"], "RUNNING" if started else "REQUIRED")

    def test_inspect_offers_the_managed_command_of_the_recorded_event(self):
        """Without its event the command audits the caller's commit and leaves the request queued."""
        self.config.workflow.sync.policy = "always"
        plan_sync.schedule(self.root, self.binding, self.adapter, self.config, self.task, "after",
                           head=workflow.gw.head_sha(self.root))
        described = plan_sync.describe(self.root, self.task, self.sync_scope, self.config)
        self.assertIn("--event after", described["execution"]["managed"])

    def test_interrupted_sync_never_launches_a_summary_scout(self):
        """A captured report can outlive cancellation without starting a new paid command."""
        self.config.workflow.scout.models = [candidate("claude", "scout", "high")]
        self.config.workflow.text_max_bytes = 65536
        report = "x" * 70000 + "\nSync: UNCHANGED\n"
        with patch("agent_box.text_summary.compact", side_effect=AssertionError("paid summary after stop")):
            self._interrupt_claude_sync(report)
        saved = plan_sync.last_result(self.root, self.task, self.sync_scope)
        self.assertEqual((saved["status"], saved["report"]), ("REQUIRED", report))

    def test_handled_signal_keeps_redacted_report_from_anonymous_capture(self):
        """A credential-bearing Claude route must keep safe recovery evidence after SIGTERM."""
        secret = "synthetic-sigterm-secret"
        report = f"Task 1 requires no edits. Verified 東京 🦊 with {secret}.\nSync: UNCHANGED\n"
        capture = self._interrupt_claude_sync(report, ANTHROPIC_API_KEY=secret)
        self.assertIsInstance(capture, int)
        saved = plan_sync.last_result(self.root, self.task, self.sync_scope)
        self.assertEqual(saved["status"], "REQUIRED")
        self.assertEqual(saved["report"], report.replace(secret, "<redacted credential>"))
        self.assertNotIn(secret, json.dumps(saved))
        self.assertNotIn("recovery", saved)

    def test_running_sync_allows_an_unrelated_task_to_begin_work_finish_and_sync(self):
        """A pinned sync for task 1 cannot reserve task 2 or the checkout's work lock."""
        from agent_box import workflow_state

        other = Task("2", "1", "Other", state="Ready", assignees=["1"])
        self.adapter.get.side_effect = {"1": self.task, "2": other}.__getitem__
        self.adapter.update.side_effect = lambda task, fields: task

        def set_state(task, state):
            task.state = state
            return task

        self.adapter.set_state.side_effect = set_state
        self.config.workflow.worker.models = [candidate("claude", "worker-model", "high")]
        self.config.workflow.review.policy = "off"
        self.config.workflow.merge_mode = "local"
        self.config.workflow.sync.policy = "always"
        self.config.workflow.sync.events = ["before"]
        install_profiles(self.config)
        gw = workflow.gw
        gw.git(self.root, "commit", "--allow-empty", "-m", "task 1 source")
        self.report.write_text("Verified task descriptions.\nSync: UNCHANGED\n")

        def provider(route, role, root, prompt, **options):
            if role == "worker":
                self.assertTrue(options.get("work_fds"))
                return "## Done\nWorked on task 2.\n\n## Evidence\n- read back\n\n## Limitations\nNone."
            if route["assignment"]["source"] == other.id:
                return "Sync: UNCHANGED"
            saved = plan_sync.last_result(self.root, self.task, self.sync_scope)
            self.assertEqual(saved["status"], "RUNNING")
            self.assertEqual(route["assignment"]["pinned_head"], saved["head"])
            self.assertIn(f"Recorded commit: {saved['head']}", prompt)
            begun = self.run_workflow("begin", "2")
            self.assertEqual(begun["plan_sync"]["event"], "before")
            self.assertEqual(begun["plan_sync"]["status"], "REQUIRED")
            with patch.object(workflow, "usage_snapshot", return_value={}):
                self.run_workflow("delegate", "2", "--role", "worker", "--brief", str(self.review_brief),
                                  "--write-path", "docs", "--managed")
            with workflow_state.lock(self.root, "work", handoff=True):
                gw.git(self.root, "commit", "--allow-empty", "-m", "task 2 work")
            validation = self.run_workflow("validate", "2", "--", sys.executable, "-c", "pass")
            self.assertEqual(validation["validation"]["exit"], 0)
            self.assertEqual(self.run_workflow("finish", "2")["state"], "In review")
            self.assertEqual(self.run_workflow("sync", "2", "--managed")["status"], "UNCHANGED")
            self.assertNotEqual(gw.head_sha(root), saved["head"])
            for flags in (("--managed",), ("--reconcile", str(self.report))):
                with self.subTest(flags=flags), self.assertRaisesRegex(
                        AgentBoxError, r"task 1 is held by task 1 \(plan sync\).*Wait"):
                    self.run_workflow("sync", "1", *flags)
            return "Sync: UNCHANGED"

        with patch.object(workflow, "run", side_effect=provider), patch.object(workflow, "resolve", REAL_RESOLVE):
            self.assertEqual(self.run_workflow("sync", "1", "--managed")["status"], "UNCHANGED")

    def test_linked_worktrees_exclude_begin_and_plan_sync_for_the_same_task(self):
        """Both operations share a task reservation and a receipt across linked worktrees."""
        from agent_box import workflow_state

        gw = workflow.gw
        linked = Path(self.directory.name) / "linked"
        gw.git(self.root, "worktree", "add", "--detach", str(linked), "main")
        self.assertNotEqual(workflow_state.repository_key(self.root), workflow_state.repository_key(linked))
        self.assertEqual(workflow_state.repository_family_key(self.root), workflow_state.repository_family_key(linked))

        def run_linked(*args):
            with patch.object(workflow, "repository_root", return_value=linked):
                return self.run_workflow(*args)

        original_claim = workflow.claim

        def claim(*args, **kwargs):
            for command in (("begin", "1", "--resume"), ("sync", "1", "--managed")):
                with self.subTest(command=command), self.assertRaisesRegex(
                        AgentBoxError, r"task 1 is held by task 1 \(begin --resume\).*Wait"):
                    run_linked(*command)
            return original_claim(*args, **kwargs)

        with patch.object(workflow, "claim", side_effect=claim):
            self.assertEqual(self.run_workflow("begin", "1", "--resume")["task"], "1")

        def execute(*args, **kwargs):
            for command in (("begin", "1", "--resume"), ("sync", "1", "--managed")):
                with self.subTest(command=command), self.assertRaisesRegex(
                        AgentBoxError, r"task 1 is held by task 1 \(plan sync\).*Wait"):
                    run_linked(*command)
            return {"report": "Sync: BLOCKED", "route": {}, "diagnostics": {"usage": None}}

        with patch.object(workflow, "execute", side_effect=execute) as started:
            self.assertEqual(self.run_workflow("sync", "1", "--managed")["status"], "BLOCKED")
        started.assert_called_once()
        scope = plan_sync.tracker_scope(linked, self.binding, self.adapter)
        self.assertEqual(scope, self.sync_scope)
        self.assertEqual(plan_sync.last_result(linked, self.task, scope)["status"], "BLOCKED")
        with patch.object(workflow, "execute", return_value={"report": "Sync: UPDATED", "route": {},
                                                             "diagnostics": {"usage": None}}) as started:
            self.assertEqual(run_linked("sync", "1", "--managed")["status"], "UPDATED")
        self.assertIn('"stopped": "BLOCKED"', started.call_args.args[4])

    def test_pinned_instruction_imports_cannot_fall_back_to_checkout_files(self):
        """A live regular file cannot satisfy a missing or symlinked import in the recorded tree."""
        gw = workflow.gw
        (self.root / "AGENTS.md").write_text("@rules.md\n")
        gw.git(self.root, "add", "AGENTS.md")
        gw.git(self.root, "commit", "-m", "Missing import")
        missing = gw.head_sha(self.root)
        rules = self.root / "rules.md"
        rules.symlink_to("AGENTS.md")
        gw.git(self.root, "add", "rules.md")
        gw.git(self.root, "commit", "-m", "Symlinked import")
        linked = gw.head_sha(self.root)
        rules.unlink()
        rules.write_text("Uncommitted rules.\n")
        for head in (missing, linked):
            with self.subTest(head=head), self.assertRaisesRegex(AgentBoxError, "rules.md.*missing.*symlinked"):
                workflow.repository_instructions(self.root, self.config.workflow, config=self.config, head=head)

    def test_pinned_imports_exclude_private_blobs_and_count_toward_the_text_limit(self):
        """Reading committed rules must not bypass the role's history or delivery restrictions."""
        gw = workflow.gw
        (self.root / "AGENTS.md").write_text("@rules.md\n")
        for name in ("account", "rules.md"):
            (self.root / name).write_text("Synthetic private copy.\n")
        gw.git(self.root, "add", "AGENTS.md", "account", "rules.md")
        gw.git(self.root, "commit", "-m", "Imported copy")
        head = gw.head_sha(self.root)
        with patch.dict(os.environ, CODEX_AUTH_PATH=str(self.root / "account")), \
                self.assertRaisesRegex(AgentBoxError, "private integration content"):
            workflow.repository_instructions(self.root, self.config.workflow, config=self.config, head=head)
        self.config.workflow.text_max_bytes = 30
        with self.assertRaisesRegex(AgentBoxError, "TEXT_LIMIT_EXCEEDED.*including imports"):
            workflow.repository_instructions(self.root, self.config.workflow, config=self.config, head=head)

    def test_sync_uses_committed_instructions_and_imports_despite_checkout_edits(self):
        """A worker may edit or delete the rules while sync reads the same commit as HEAD."""
        gw = workflow.gw
        agents = self.root / "AGENTS.md"
        rules = self.root / "rules.md"
        agents.write_text("Committed rule.\n@rules.md\n")
        rules.write_text("Committed import.\n")
        (self.root / ".gitignore").write_text("CLAUDE.md\n")
        gw.git(self.root, "add", "AGENTS.md", "rules.md", ".gitignore")
        gw.git(self.root, "commit", "-m", "Instructions")
        head = gw.head_sha(self.root)
        (self.root / "CLAUDE.md").write_text("Local ignored rule.\n")
        agents.write_text("Local rule.\n@missing.md\n")
        rules.write_text("Local import.\n")
        for deleted in (False, True):
            if deleted:
                agents.unlink()
                rules.unlink()
            with self.subTest(deleted=deleted), patch.object(
                    workflow, "execute", return_value={"report": "Sync: UNCHANGED", "route": {},
                                                       "diagnostics": {"usage": None}}) as execute:
                result = self.run_workflow("sync", "1", "--managed")
                self.assertEqual((result["status"], result["head"]), ("UNCHANGED", head))
                prompt = execute.call_args.args[4]
                self.assertIn("Committed rule.", prompt)
                self.assertIn("Committed import.", prompt)
                for local in ("Local rule.", "Local import.", "Local ignored rule."):
                    self.assertNotIn(local, prompt)

    def test_sync_cannot_supply_a_missing_committed_import_from_an_ignored_file(self):
        """Local instructions cannot fill a gap in the recorded commit."""
        (self.root / ".gitignore").write_text("local-rules.md\n")
        (self.root / "AGENTS.md").write_text("@local-rules.md\n")
        workflow.gw.git(self.root, "add", "AGENTS.md", ".gitignore")
        workflow.gw.git(self.root, "commit", "-m", "Import local rules")
        (self.root / "local-rules.md").write_text("Local rule.\n")
        with patch.object(workflow, "execute") as execute, self.assertRaisesRegex(AgentBoxError, "local-rules.md.*missing"):
            self.run_workflow("sync", "1", "--managed")
        execute.assert_not_called()
        self.assertIsNone(plan_sync.last_result(self.root, self.task, self.sync_scope))

    def test_lost_sync_launcher_keeps_active_writer_diagnostics_and_report(self):
        """A killed launcher leaves one writer across worktrees and recovery retains its evidence."""
        body = "Saved once 🦊"
        report = "Task 1 was updated. Journaling did not complete.\nSync: ERROR"
        base = Path(self.directory.name) / "lost-launcher"
        linked = Path(self.directory.name) / "linked"
        workflow.gw.git(self.root, "worktree", "add", "--detach", str(linked), "main")
        calls = [("tracker", dict(action="get", task="1")),
                 ("tracker", dict(action="update", task="1", text=body, revision="r1")),
                 ("save_file", dict(entry="outside", text="private")),
                 ("tracker", dict(action="comment", task="1", text="unsent journal"))]

        def wait_for(name):
            deadline = time.monotonic() + 10
            while not (base / name).exists():
                self.assertLess(time.monotonic(), deadline, name)
                time.sleep(.01)

        with self.claude_sync_fixture(base, calls, report, denied=(2,), pause=True):
            launcher = os.fork()
            if not launcher:
                try:
                    self.run_workflow("sync", "1")
                except BaseException:
                    import traceback
                    traceback.print_exc()
                finally:
                    os._exit(1)
            try:
                wait_for("active")
            finally:
                os.kill(launcher, signal.SIGKILL)
                _, status = os.waitpid(launcher, 0)
            try:
                self.assertEqual(os.waitstatus_to_exitcode(status), -signal.SIGKILL)
                (base / "resume").touch()
                wait_for("answered")
                prior = plan_sync.describe(self.root, self.task, self.sync_scope, self.config)["last_result"]
                self.assertEqual(prior["status"], "RUNNING")
                recovery = prior["recovery"]
                private = Path(recovery["private_dir"])
                capture = Path(recovery["capture_dir"])
                self.assertTrue(Path(recovery["report_path"]).is_file())
                self.assertEqual(prior["outstanding_updates"], [{"task": "1", "stage": "updated"}])
                self.assertEqual([item["code"] for item in prior["tool_diagnostics"]],
                                 ["tool_outside_scope"])
                self.assertNotIn(body, json.dumps(prior["tool_diagnostics"]))
                with patch.object(workflow, "repository_root", return_value=linked), \
                     self.assertRaisesRegex(AgentBoxError, r"task 1 is held by task 1 \(plan sync\)"):
                    self.run_workflow("sync", "1")
                self.report.write_text("Verified the saved description. The journal remains unresolved.\nSync: BLOCKED\n")
                with self.assertRaisesRegex(AgentBoxError, r"task 1 is held by task 1 \(plan sync\)"):
                    self.run_workflow("sync", "1", "--reconcile", str(self.report))
                self.assertTrue(private.is_dir())
                self.assertTrue(capture.is_dir())
            finally:
                (base / "release").touch()

            deadline = time.monotonic() + 10
            while True:
                try:
                    reconciled = self.run_workflow("sync", "1", "--reconcile", str(self.report))
                except AgentBoxError as exc:
                    if "task 1 is held by task 1 (plan sync)" not in str(exc):
                        raise
                    self.assertLess(time.monotonic(), deadline)
                    time.sleep(.01)
                else:
                    break
        self.assertEqual(reconciled["status"], "BLOCKED")
        self.assertEqual(reconciled["reconciliation"]["previous_status"], "RUNNING")
        self.assertEqual(reconciled["report"], report)
        self.assertEqual(reconciled["tool_diagnostics"], prior["tool_diagnostics"])
        self.assertNotIn("recovery", reconciled)
        self.assertFalse(private.exists())
        self.assertFalse(capture.exists())
        self.assertEqual((base / "operations").read_text().splitlines(), ["get", "update"])
        self.assertEqual((base / "description").read_bytes(), body.encode())
        self.assertFalse((base / "journal").exists())

    def test_failed_reconciliation_delivery_keeps_directories_for_retry(self):
        """A failed report delivery preserves the receipt needed to clean up after retry."""
        base = Path(self.directory.name)
        recovery = {"provider": "mcode"}
        directories = {"private": base / "agent-box-api-fixture", "capture": base / "agent-box-run-fixture"}
        for kind, path in directories.items():
            path.mkdir(mode=0o700)
            info = path.stat()
            recovery.update({f"{kind}_dir": str(path), f"{kind}_identity": [info.st_dev, info.st_ino]})
        plan_sync.save(self.root, self.task, self.sync_scope,
                       {"status": "RUNNING", "backend": "managed", "recovery": recovery})
        self.report.write_text("Checked tracker writes.\nSync: UNCHANGED\n")

        def fail_delivery(*args, **kwargs):
            pending = plan_sync.last_result(self.root, self.task, self.sync_scope)
            self.assertEqual(pending["status"], "RUNNING")
            self.assertEqual(pending["recovery"], recovery)
            raise AgentBoxError("summary unavailable")

        with patch.object(plan_sync, "prepare_report", side_effect=fail_delivery):
            with self.assertRaisesRegex(AgentBoxError, "delivery failed.*summary unavailable"):
                self.run_workflow("sync", "1", "--reconcile", str(self.report))
        pending = plan_sync.last_result(self.root, self.task, self.sync_scope)
        self.assertEqual(pending["status"], "ERROR")
        self.assertEqual(pending["recovery"], recovery)
        self.assertTrue(all(path.is_dir() for path in directories.values()))
        result = self.run_workflow("sync", "1", "--reconcile", str(self.report))
        self.assertEqual(result["status"], "UNCHANGED")
        self.assertNotIn("recovery", result)
        self.assertNotIn("recovery", plan_sync.last_result(self.root, self.task, self.sync_scope))
        self.assertFalse(any(path.exists() for path in directories.values()))

    def test_reconciliation_preserves_a_replacement_temporary_directory(self):
        """A stale recovery path cannot authorize removing a different directory."""
        private = Path(self.directory.name) / "agent-box-api-fixture"
        private.mkdir(mode=0o700)
        info = private.stat()
        private.rename(private.with_name("original"))
        private.mkdir(mode=0o700)
        sentinel = private / "keep"
        sentinel.touch()
        plan_sync.save(self.root, self.task, self.sync_scope, {
            "status": "RUNNING", "backend": "managed", "recovery": {
                "provider": "mcode", "private_dir": str(private),
                "private_identity": [info.st_dev, info.st_ino],
            },
        })
        self.report.write_text("Checked tracker writes.\nSync: UNCHANGED\n")
        result = self.run_workflow("sync", "1", "--reconcile", str(self.report))
        self.assertEqual(result["status"], "UNCHANGED")
        self.assertTrue(sentinel.is_file())

    def test_direct_sync_tracker_does_not_route_requests_through_the_endpoint(self):
        """Tracker commands from the shell must restore both missing and overridden transport variables."""
        from agent_box.tracker import cli
        baseline = self.root / "baseline"
        baseline.write_text(json.dumps({"HTTP_PROXY": None, "https_proxy": "http://coordinator",
                                        "SSL_CERT_DIR": "/coordinator", "NO_PROXY": "tracker.test"}))
        def check(args):
            self.assertIsNone(os.environ.get("HTTP_PROXY"))
            self.assertEqual(os.environ["https_proxy"], "http://coordinator")
            self.assertEqual(os.environ["SSL_CERT_DIR"], "/coordinator")
            self.assertEqual(os.environ["NO_PROXY"], "tracker.test")
        with patch.dict(os.environ, clear=True, AGENT_BOX_SYNC_PARENT="", AGENT_BOX_API_BASELINE=str(baseline),
                        HTTP_PROXY="http://model", https_proxy="http://model", SSL_CERT_DIR="/other", NO_PROXY=""), \
                patch.object(cli, "dispatch", side_effect=check), patch.object(cli, "emit"):
            self.assertEqual(cli.main(["get", "1"]), 0)

    def test_codex_sync_carries_the_same_parent_through_fallback(self):
        """A replacement sync must not gain permission to edit another task tree."""
        from agent_box import config
        def launch(argv, **kwargs):
            if Path(argv[0]).name == "claude":
                raise FileNotFoundError
            from agent_box import role_tools
            self.assertIn("shell_tool", argv)
            self.assertIn("read-only", argv)
            self.assertIn('mcp_servers.scope.tools.tracker.approval_mode="approve"', argv)
            self.assertNotIn("network.enabled=true", " ".join(argv))
            self.assertNotEqual(kwargs["cwd"], self.root)
            option = next(arg for arg in argv if arg.startswith("mcp_servers.scope.args="))
            path = tomllib.loads(option)["mcp_servers"]["scope"]["args"][-1]
            scope = json.loads(Path(path).read_bytes())
            self.assertEqual(scope["assignment"], {"parent": "42", "source": "1", "scope": "same-assignment"})
            with patch.object(role_tools.subprocess, "run", return_value=Mock(returncode=0, stdout='{"id":"1"}')) as run:
                role_tools.tracker(self.root, scope, dict(action="get", task="1"))
                self.assertEqual(run.call_args.kwargs["env"]["AGENT_BOX_SYNC_PARENT"], "42")
                self.assertEqual(run.call_args.kwargs["env"]["AGENT_BOX_SYNC_SCOPE"], "same-assignment")
            Path(argv[argv.index("-o") + 1]).write_text("Sync: UNCHANGED")
            return Mock(returncode=0)
        spec = dict(candidate("claude", "haiku", "default"), fallbacks=[candidate("codex", "fixture", "high")])
        with patch.object(config, "effective_config", return_value=self.config), \
                patch.object(provider_runner.subprocess, "Popen", side_effect=launch):
            result = workflow.execute(self.config.workflow, spec, "sync", self.root, "brief",
                                      assignment={"source": "1", "parent": "42", "scope": "same-assignment"})
            self.assertEqual(result["route"]["provider"], "codex")

    def test_sync_rejects_lifecycle_and_unversioned_edits_before_dispatch(self):
        """The CLI must apply the same constraints to shell and structured sync calls."""
        from agent_box.tracker import cli
        for argv in (["state", "1", "Done"], ["update", "1", "--description-file", "-"],
                     ["update", "1", "--revision", "r", "--description-file", "-", "--title", "changed"]):
            with self.subTest(argv=argv), patch.dict(os.environ, AGENT_BOX_SYNC_PARENT="42"), \
                    patch.object(cli, "context") as context, self.assertRaisesRegex(cli.TrackerError, "Plan sync"):
                cli.dispatch(cli.parser().parse_args(argv))
            context.assert_not_called()

    def test_timeout_identifies_every_unfinished_update_without_repeating_completed_work(self):
        """Only the journal confirmation discharges a verified update during a partial sync."""
        from agent_box import config, role_tools

        def launch(argv, **kwargs):
            server = json.loads(argv[argv.index("--mcp-config") + 1])["mcpServers"]["scope"]
            scope = json.loads(Path(server["args"][-1]).read_text())
            with patch.object(role_tools.subprocess, "run") as run:
                def call(action, task):
                    run.return_value = Mock(returncode=0, stdout=json.dumps({"id": task, "description": "private"}))
                    role_tools.tracker(self.root, scope, dict(action=action, task=task, revision="r", text="private"))
                call("get", "1")
                for target in ("2", "APP-3", "owner/repo#4"):
                    call("update", target)
                call("get", "APP-3")
                call("get", "2")
                call("comment", "2")
            process = Mock(pid=None, returncode=-9)
            process.communicate.side_effect = subprocess.TimeoutExpired("claude", 1)
            return process

        self.config.workflow.sync.models = [candidate("claude", "haiku", "default")]
        with patch.object(config, "effective_config", return_value=self.config), \
                patch.object(provider_runner, "subprocess", wraps=subprocess) as runner, \
                patch.object(provider_runner.os, "killpg"):
            runner.TimeoutExpired = subprocess.TimeoutExpired
            runner.Popen.side_effect = launch
            with self.assertRaisesRegex(AgentBoxError, "timeout"):
                self.run_workflow("sync", "1", "--managed")
            runner.Popen.assert_called_once()
            result = plan_sync.last_result(self.root, self.task, self.sync_scope)
            self.assertEqual(result["status"], "ERROR")
            self.assertEqual(result["outstanding_updates"],
                             [{"task": "APP-3", "stage": "verified"}, {"task": "owner/repo#4", "stage": "updated"}])
            self.assertNotIn("private", result["reason"])

    def test_interruption_during_answer_parsing_keeps_the_tracker_checkpoint(self):
        """A stopped coordinator cannot depend on the provider's temporary directory for recovery."""
        from agent_box import config, role_tools

        def launch(argv, **kwargs):
            server = json.loads(argv[argv.index("--mcp-config") + 1])["mcpServers"]["scope"]
            scope = json.loads(Path(server["args"][-1]).read_text())
            replies = [dict(id="1"), dict(id="2"), dict(id="2", description="saved"), dict(id=71)]
            with patch.object(role_tools.subprocess, "run",
                              side_effect=[Mock(returncode=0, stdout=json.dumps(item)) for item in replies]):
                for action, task in (("get", "1"), ("update", "2"), ("get", "2"), ("comment", "2")):
                    role_tools.tracker(self.root, scope, dict(action=action, task=task, revision="r", text="saved"))
            kwargs["stdout"].write(json.dumps({"result": "Sync: UPDATED"}))
            return Mock(returncode=0)

        self.config.workflow.sync.models = [candidate("claude", "haiku", "default")]
        with patch.object(config, "effective_config", return_value=self.config), \
                patch.object(provider_runner, "subprocess", wraps=subprocess) as runner, \
                patch.object(provider_runner, "parse_result", side_effect=KeyboardInterrupt):
            runner.Popen.side_effect = launch
            with self.assertRaises(KeyboardInterrupt):
                self.run_workflow("sync", "1", "--managed")
            runner.Popen.assert_called_once()
        result = plan_sync.last_result(self.root, self.task, self.sync_scope)
        self.assertEqual(result["status"], "RUNNING")
        self.assertEqual(result["confirmed_updates"], [{"task": "2", "comment": "71"}])
        self.assertNotIn("saved", str(result))

    def test_reconciliation_waits_for_outliving_tracker_mutations(self):
        """A killed sync server may still have an active tracker child finishing its write."""
        from agent_box import config, role_tools

        def launch(argv, **kwargs):
            server = json.loads(argv[argv.index("--mcp-config") + 1])["mcpServers"]["scope"]
            scope = json.loads(Path(server["args"][-1]).read_text())

            def exchange(*args, **options):
                with role_tools.work_locks(scope) as fds, patch.object(role_tools.subprocess, "run") as tracker:
                    tracker.return_value = Mock(returncode=0, stdout='{"id":"1"}')
                    role_tools.tracker(self.root, scope, dict(action="get", task="1"), fds)
                    self.assertFalse(tracker.call_args.kwargs.get("pass_fds"))
                    role_tools.tracker(self.root, scope, dict(action="update", task="1", text="edit", revision="r"), fds)
                    for fd in tracker.call_args.kwargs.get("pass_fds", ()):
                        child.callback(os.close, os.dup(fd))
                raise KeyboardInterrupt
            return Mock(pid=None, returncode=0, communicate=exchange)

        self.config.workflow.sync.models = [candidate("claude", "haiku", "default")]
        self.report.write_text("Checked the saved update.\nSync: UPDATED\n")
        with contextlib.ExitStack() as child, patch.object(config, "effective_config", return_value=self.config), \
                patch.object(provider_runner, "subprocess", wraps=subprocess) as runner:
            runner.Popen.side_effect = launch
            runner.TimeoutExpired = subprocess.TimeoutExpired
            with self.assertRaisesRegex(AgentBoxError, "interrupted"):
                self.run_workflow("sync", "1", "--managed")
            with self.assertRaisesRegex(AgentBoxError, r"task 1 is held by task 1 \(plan sync\)"):
                self.run_workflow("sync", "1", "--reconcile", str(self.report))
        self.assertEqual(self.run_workflow("sync", "1", "--reconcile", str(self.report))["status"], "UPDATED")

    def test_streaming_sync_retains_safe_tool_evidence_when_the_turn_stops(self):
        """An interrupted turn retains safe tool issues and confirmed writes through reconciliation."""
        from agent_box import agy_launch, config, mcode_launch, role_tools
        from test_agy_workflow import ROUTE
        from test_mcode_workflow import events, stream

        confirmed = [{"task": "1", "comment": "73"}]
        arguments = {"commit": "private-argument"}
        body, journal = "Private changed description", "Private journal"

        def managed(route, role, api_config, private, env, root, read_paths, **kwargs):
            server, failed = role_tools.server(route, role, private, root, read_paths, config=api_config)
            scope.update(json.loads(Path(server["args"][-1]).read_text()))
            model = {"modelId": "fixture"} if provider == "mcode" else ROUTE["model"]
            allowed = role_tools.names(role) if provider == "mcode" else {"tracker", "history"}
            return [provider], env, private, model, allowed, failed

        def launch(argv, **kwargs):
            replies = (dict(id="1"), dict(id="1"), dict(id="1", description=body), dict(id="73"))
            calls = [dict(action="get"), dict(action="update", text=body, revision="r1"),
                     dict(action="get", canonical_id=True), dict(action="comment", text=journal)]
            with patch.object(role_tools.subprocess, "run",
                              side_effect=[Mock(returncode=0, stdout=json.dumps(reply)) for reply in replies]) as tracker:
                for call in calls:
                    role_tools.tracker(self.root, scope, dict(task="1", **call))
                action = len(scope["launcher"]) + 1
                self.assertEqual([call.args[0][action] for call in tracker.call_args_list],
                                 ["get", "update", "get", "comment"])

            if provider == "mcode":
                rows = events({"modelId": "fixture"}, "Sync: UPDATED")
                history = dict(id="history", type="tool_call",
                               toolCall=dict(name="mcp__scope__history", arguments=arguments, status=1))
                failed = dict(history, toolCall=dict(history["toolCall"], status=3))
                rows = [*rows[:3], dict(rows[3], item=history), dict(rows[4], item=failed),
                        dict(rows[3], item=dict(history, id="retry"))]
                prefix = stream([dict(row, sequence=i) for i, row in enumerate(rows, 1)])
            else:
                params = dict(ServerName="scope", ToolName="history", Arguments=arguments)
                init = dict(event="init", conversation_id="turn", init=dict(
                    cwd=str(kwargs["cwd"]), model=ROUTE["model"], agent="scope"))
                history = dict(conversation_id="turn", step_type="tool", tool_name="call_mcp_tool",
                               tool_info=dict(name="call_mcp_tool", parameters=params), step_index=1, state="ACTIVE")
                rows = [init, *(dict(event="step_update", step_update=step) for step in (
                    history, dict(history, state="ERROR"), dict(history, step_index=2)))]
                rows.append(dict(event="result", result=dict(
                    conversation_id="turn", status="SUCCESS", response="Private provider report",
                    permission_denials=[dict(tool_name="private-tool", tool_input=arguments)])))
                prefix = stream(rows)
            kwargs["stdout"].buffer.write(prefix + b'{"truncated":')
            kwargs["stdout"].flush()

            def communicate(*args, **kwargs):
                deadline = time.monotonic() + 5
                while True:
                    prior = plan_sync.last_result(self.root, self.task, self.sync_scope)
                    if prior.get("provider_tool_issues"):
                        break
                    self.assertLess(time.monotonic(), deadline, "safe checkpoint was not saved")
                    time.sleep(.01)
                self.assertEqual(prior["status"], "RUNNING")
                self.assertEqual(prior["provider_tool_issues"], issues)
                self.assertEqual(prior["confirmed_updates"], confirmed)
                self.assertNotIn("report_path", prior["recovery"])
                self.assertNotIn("private-argument", repr(prior))
                if interruption == "timeout":
                    raise subprocess.TimeoutExpired(provider, 1)
                if interruption == "interrupted":
                    raise provider_runner.Interrupted
                os.kill(os.getpid(), signal.SIGKILL)

            return Mock(returncode=None, communicate=communicate)

        for provider, model in (("mcode", "minimax/MiniMax-M3"), ("agy", ROUTE["model"])):
            issues = [{"category": "operation_failed", "tool": "history"}]
            if provider == "agy":
                issues.append({"category": "out_of_scope", "tool": "private-tool"})
            issues.append({"category": "operation_incomplete", "tool": "history"})
            for interruption in ("timeout", "interrupted", "launcher-lost"):
                scope = {}
                selected = dict(candidate(provider, model, "default"), fallbacks=[])
                with (self.subTest(provider=provider, interruption=interruption),
                      patch.object(config, "effective_config", return_value=self.config),
                      patch.object(workflow, "candidates", return_value=selected),
                      patch.object(mcode_launch if provider == "mcode" else agy_launch, "managed", side_effect=managed),
                      patch.object(provider_runner, "subprocess", wraps=subprocess) as runner):
                    runner.Popen.side_effect = launch
                    runner.TimeoutExpired = subprocess.TimeoutExpired
                    if interruption == "launcher-lost":
                        launcher = os.fork()
                        if not launcher:
                            try:
                                self.run_workflow("sync", "1", "--managed")
                            finally:
                                os._exit(1)
                        _, status = os.waitpid(launcher, 0)
                        self.assertEqual(os.waitstatus_to_exitcode(status), -signal.SIGKILL)
                    else:
                        with self.assertRaisesRegex(AgentBoxError, f'"category": "{interruption}"'):
                            self.run_workflow("sync", "1", "--managed")
                    saved = plan_sync.last_result(self.root, self.task, self.sync_scope)
                    self.assertEqual(saved["status"], "RUNNING" if interruption == "launcher-lost" else "ERROR")
                    self.assertEqual(saved["confirmed_updates"], confirmed)
                    self.assertEqual(saved["provider_tool_issues"], issues)
                    for hidden in ("private-argument", "Private provider report", body, journal, "truncated"):
                        self.assertNotIn(hidden, repr(saved))
                    self.assertNotIn("report", saved)
                    if interruption == "launcher-lost":
                        recovery = saved["recovery"]
                        private = Path(recovery["private_dir"])
                        capture = Path(recovery["capture_dir"])
                        self.assertTrue(private.is_dir())
                        self.assertTrue(capture.is_dir())
                    self.report.write_text("Verified the saved description and its single journal entry.\nSync: UPDATED\n")
                    result = self.run_workflow("sync", "1", "--reconcile", str(self.report))
                    self.assertEqual(result["provider_tool_issues"], issues)
                    self.assertEqual(result["confirmed_updates"], confirmed)
                    if interruption == "launcher-lost":
                        self.assertFalse(private.exists())
                        self.assertFalse(capture.exists())
                    self.assertEqual(runner.Popen.call_count, 0 if interruption == "launcher-lost" else 1)

    def test_timeout_keeps_confirmed_journal_ids_alongside_unfinished_updates(self):
        """Recovery keeps task confirmation for opaque journal IDs alongside unfinished updates."""
        from agent_box import config, role_tools

        padded_comment = "IC_kwDOT5cVg88AAAABzXyEHg=="
        long_comment = "x" * 4097
        unicode_comment = "東京 73"
        comment_ids = (padded_comment, 72, long_comment, unicode_comment)

        def launch(argv, **kwargs):
            server = json.loads(argv[argv.index("--mcp-config") + 1])["mcpServers"]["scope"]
            scope = json.loads(Path(server["args"][-1]).read_text())

            def call(action, task, **fields):
                role_tools.tracker(self.root, scope, dict(action=action, task=task, **fields))

            replies = [dict(id="1")]
            for comment in comment_ids:
                replies.extend([dict(id="1"), dict(id="1", description="private text"), dict(id=comment)])
            replies.append(dict(id="2"))
            with patch.object(role_tools.subprocess, "run",
                              side_effect=[Mock(returncode=0, stdout=json.dumps(item)) for item in replies]):
                call("get", "1")
                for _ in comment_ids:
                    call("update", "1", revision="rev", text="private text")
                    call("get", "1", canonical_id=True)
                    call("comment", "1", text="private comment")
                call("update", "2", revision="rev", text="private text")
            process = Mock(returncode=None)
            process.communicate.side_effect = subprocess.TimeoutExpired("fixture", 1)
            return process

        self.config.workflow.sync.models = [candidate("claude", "haiku", "default")]
        with patch.object(config, "effective_config", return_value=self.config), \
                patch.object(provider_runner, "subprocess", wraps=subprocess) as runner:
            runner.Popen.side_effect = launch
            runner.TimeoutExpired = subprocess.TimeoutExpired
            with self.assertRaisesRegex(AgentBoxError, "timeout"):
                self.run_workflow("sync", "1", "--managed")
            runner.Popen.assert_called_once()
        result = plan_sync.last_result(self.root, self.task, self.sync_scope)
        self.assertEqual(result["status"], "ERROR")
        self.assertCountEqual(result["confirmed_updates"], [
            {"task": "1", "comment": key} for key in (padded_comment, "72", "(opaque)", "(opaque)")
        ])
        self.assertEqual(result["outstanding_updates"], [{"task": "2", "stage": "updated"}])
        self.assertNotIn(long_comment, str(result))
        self.assertNotIn(unicode_comment, str(result))
        self.assertNotIn("private text", str(result))
        self.assertNotIn("private comment", str(result))

    def test_unconfirmed_write_preserves_target_even_when_the_cli_cannot_report(self):
        """A tracker mutation may land before the adapter's confirmation read fails."""
        from agent_box import config, role_tools

        def launch(argv, **kwargs):
            server = json.loads(argv[argv.index("--mcp-config") + 1])["mcpServers"]["scope"]
            scope = json.loads(Path(server["args"][-1]).read_text())
            with patch.object(role_tools.subprocess, "run", side_effect=[
                    Mock(returncode=0, stdout='{"id":"1"}'), Mock(returncode=2, stderr="private detail")]) as run:
                role_tools.tracker(self.root, scope, dict(action="get", task="1"))
                with self.assertRaises(ValueError):
                    role_tools.tracker(self.root, scope, dict(action="update", task="owner/project#42",
                                                             revision="r", text="private description"))
                with self.assertRaises((ValueError, OSError)):
                    role_tools.tracker(self.root, scope, dict(action="update", task="3", revision="r", text="retry"))
                self.assertEqual(run.call_count, 2)
            kwargs["stdout"].write(json.dumps({"result": "Sync: UPDATED"}))
            return Mock(returncode=0)

        self.config.workflow.sync.models = [candidate("claude", "haiku", "default"), candidate("codex", "other", "high")]
        with patch.object(config, "effective_config", return_value=self.config), \
                patch.object(provider_runner, "subprocess", wraps=subprocess) as runner:
            runner.Popen.side_effect = launch
            with self.assertRaisesRegex(AgentBoxError, "owner/project#42"):
                self.run_workflow("sync", "1", "--managed")
            runner.Popen.assert_called_once()
            result = plan_sync.last_result(self.root, self.task, self.sync_scope)
            self.assertEqual(result["status"], "ERROR")
            self.assertEqual(result["report"], "Sync: UPDATED")
            self.assertIn("owner/project#42", result["reason"])
            self.assertNotIn("private", result["reason"])

    def test_rejected_success_preserves_private_redacted_report_until_reconciliation(self):
        """The journal is missing, so retain the explanation without accepting or replaying the update."""
        from agent_box import config, role_tools
        secret = "synthetic-sync-credential"
        report = f"Task 2 changed using {secret}.\nSync: UPDATED\n"

        def launch(argv, **kwargs):
            server = json.loads(argv[argv.index("--mcp-config") + 1])["mcpServers"]["scope"]
            scope = json.loads(Path(server["args"][-1]).read_text())
            replies = [dict(id="1"), dict(id="2"), dict(id="2", description="saved")]
            with patch.object(role_tools.subprocess, "run",
                              side_effect=[Mock(returncode=0, stdout=json.dumps(item)) for item in replies]):
                for action, task in (("get", "1"), ("update", "2"), ("get", "2")):
                    role_tools.tracker(self.root, scope, dict(action=action, task=task, revision="r", text="saved"))
            kwargs["stdout"].write(json.dumps({"result": report}))
            return Mock(returncode=0)

        self.config.workflow.sync.models = [candidate("claude", "haiku", "default")]
        with (patch.dict(os.environ, ANTHROPIC_API_KEY=secret),
              patch.object(config, "effective_config", return_value=self.config),
              patch.object(provider_runner, "subprocess", wraps=subprocess) as runner):
            runner.Popen.side_effect = launch
            with self.assertRaisesRegex(AgentBoxError, "contradicts tracker activity") as caught:
                self.run_workflow("sync", "1", "--managed")
            saved = plan_sync.last_result(self.root, self.task, self.sync_scope)
            self.assertEqual(saved["status"], "ERROR")
            self.assertEqual(saved["report"], report.replace(secret, "<redacted credential>"))
            self.assertEqual(saved["outstanding_updates"], [{"task": "2", "stage": "verified"}])
            self.assertNotIn(secret, json.dumps(saved))
            self.assertNotIn("Task 2 changed", str(caught.exception))
            self.report.write_text("Task 2 checked and comment confirmed.\nSync: UPDATED")
            result = self.run_workflow("sync", "1", "--reconcile", str(self.report))
            self.assertEqual(result["report"], saved["report"])
            self.assertEqual(result["reconciliation"]["previous_status"], "ERROR")
            runner.Popen.assert_called_once()

    def test_unauthorized_operations_and_malformed_refusals_still_deny_success(self):
        """A failed tool outside the catalog or malformed refusal cannot prove safe completion."""
        from agent_box import config, mcode_launch
        from test_mcode_workflow import events, stream
        from workflow_fixtures import codex_reply
        secret = "synthetic-denied-key"
        report = f"Unverified work with {secret}.\nSync: UNCHANGED"
        model = {"modelId": "fixture"}

        def mini(route, role, api_config, private, env, *args, **kwargs):
            return ["mcode"], env, private, model, set(), private / "tool-failed"

        def launch(argv, **kwargs):
            output = kwargs["stdout"]
            if provider == "claude":
                output.write(json.dumps(dict(result=report, permission_denials=[{"tool_name": "Bash"}, {}])))
            elif provider == "codex":
                for tool in ("save_file", "tracker"):
                    item = dict(type="mcp_tool_call", server="scope", tool=tool, status="failed")
                    output.write(json.dumps(dict(type="item.completed", item=item)) + "\n")
                codex_reply(output, report)
            else:
                rows = events(model, report)
                tool = dict(id="b", type="tool_call", toolCall=dict(name="forbidden", status=2))
                rows[3:3] = [dict(row, item=tool) for row in rows[3:5]]
                output.buffer.write(stream([dict(row, sequence=i) for i, row in enumerate(rows, 1)]))
            return Mock(returncode=0)

        for provider in ("claude", "codex", "mcode"):
            checkpoint = {}
            name = "minimax/MiniMax-M3" if provider == "mcode" else "fixture"
            spec = dict(candidate(provider, name, "default"), assignment={"source": "1", "parent": ""})
            with (self.subTest(provider=provider), patch.dict(os.environ, OPENAI_API_KEY=secret),
                  patch.object(config, "effective_config", return_value=self.config),
                  patch.object(mcode_launch, "managed", side_effect=mini),
                  patch.object(provider_runner.subprocess, "Popen", side_effect=launch)):
                with self.assertRaises(ProviderFailure) as caught:
                    provider_runner.run(spec, "sync", self.root, "brief", on_sync_checkpoint=checkpoint.update)
                self.assertEqual(caught.exception.category, "denied")
                self.assertFalse(caught.exception.before_work)
                self.assertEqual(checkpoint["report"], report.replace(secret, "<redacted credential>"))
                self.assertNotIn("Unverified work", str(caught.exception.diagnostic))
                tool = {"claude": "Bash", "codex": "save_file", "mcode": "forbidden"}[provider]
                expected = [{"category": "out_of_scope", "tool": tool}]
                if provider == "codex":
                    expected.append({"category": "operation_failed", "tool": "tracker"})
                elif provider == "claude":
                    expected.append({"category": "permission_denied"})
                self.assertEqual(caught.exception.diagnostic["provider_tool_issues"], expected)

    def test_failed_verification_keeps_redacted_partial_writes_pending_without_replay(self):
        """An unresolved scope read must leave the coordinator enough evidence to reconcile."""
        from agent_box import config, role_tools
        secret = "synthetic-key-for-sync"
        report = f"Task 2 updated. Readback failed with {secret}.\nSync: ERROR\n"

        def launch(argv, **kwargs):
            server = json.loads(argv[argv.index("--mcp-config") + 1])["mcpServers"]["scope"]
            scope = json.loads(Path(server["args"][-1]).read_text())
            read = dict(action="get", task="2")
            with patch.object(role_tools.subprocess, "run", side_effect=[
                    Mock(returncode=0, stdout='{"id":"1"}'), Mock(returncode=0, stdout='{"id":"2"}'),
                    OSError(), OSError()]):
                role_tools.tracker(self.root, scope, dict(action="get", task="1"))
                role_tools.tracker(self.root, scope, dict(action="update", task="2", revision="r", text="new"))
                for _ in range(2):
                    self.assertIn("Retry", role_tools.tracker(self.root, scope, read))
            kwargs["stdout"].write(json.dumps({"result": report}))
            return Mock(returncode=0)

        self.config.workflow.sync.models = [candidate("claude", "haiku", "default")]
        with patch.dict(os.environ, ANTHROPIC_API_KEY=secret), \
                patch.object(config, "effective_config", return_value=self.config), \
                patch.object(provider_runner, "subprocess", wraps=subprocess) as runner:
            runner.Popen.side_effect = launch
            result = self.run_workflow("sync", "1", "--managed")
            self.assertEqual(result["status"], "ERROR")
            self.assertEqual(result["report"], report.replace(secret, "<redacted credential>"))
            self.assertEqual(result["outstanding_updates"], [{"task": "2", "stage": "updated"}])
            self.assertEqual(plan_sync.last_result(self.root, self.task, self.sync_scope), result)
            runner.Popen.assert_called_once()

    def test_unchanged_requires_rereading_a_refused_write_and_no_previous_dispatch(self):
        """A concurrent fix can remove the need for an update without undoing earlier edits."""
        from agent_box import config, role_tools
        spec = dict(candidate("claude", "haiku", "default"), assignment={"parent": "1", "source": "1"})

        def launch(argv, **kwargs):
            cfg = json.loads(argv[argv.index("--mcp-config") + 1])
            path = Path(cfg["mcpServers"]["scope"]["args"][-1])
            scope = json.loads(path.read_text())
            if earlier:
                (path.parent / "tracker-attempted").touch()
            read = Mock(returncode=0, stdout='{"id":"1","description":"intended"}')
            refused = Mock(returncode=1, stderr='{"write_dispatched":false}')
            with patch.object(role_tools.subprocess, "run", side_effect=[read, refused, read]):
                role_tools.tracker(self.root, scope, dict(action="get", task="1"))
                role_tools.tracker(self.root, scope, dict(action="update", task="1", revision="old", text="intended"))
                if reread:
                    role_tools.tracker(self.root, scope, dict(action="get", task="1", canonical_id=True))
            kwargs["stdout"].write(json.dumps({"result": "Sync: UNCHANGED"}))
            return Mock(returncode=0)

        for earlier, reread in ((False, False), (True, True), (False, True)):
            with self.subTest(earlier=earlier, reread=reread), \
                    patch.object(config, "effective_config", return_value=self.config), \
                    patch.object(provider_runner.subprocess, "Popen", side_effect=launch):
                if earlier or not reread:
                    with self.assertRaises(ProviderFailure):
                        provider_runner.run(spec, "sync", self.root, "brief")
                else:
                    self.assertEqual(provider_runner.run(spec, "sync", self.root, "brief"), "Sync: UNCHANGED")

    def test_claude_sync_checks_tool_activity_before_acceptance_or_retry(self):
        """A denied write, missing MCP server or late error must not conceal tracker effects."""
        from agent_box import config
        spec = dict(candidate("claude", "haiku", "default"), assignment={"parent": "1", "source": "1"})
        quota = (Path(__file__).parent / "fixtures/claude-initial-quota.json").read_text()
        for events, response, accepted in (
                ([], {"result": "Sync: UNCHANGED"}, False),
                (["read"], {"result": "Sync: UNCHANGED"}, True),
                (["read"], {"result": "Sync: UPDATED"}, False),
                (["read", "attempted"], {"result": "Sync: UPDATED"}, False),
                (["read", "attempted"], {"result": "Sync: UNCHANGED"}, False),
                (["read", "attempted", "verified"], {"result": "Sync: UPDATED"}, True),
                (["read", "attempted", "verified"], {"result": "Sync: UNCHANGED"}, False),
                (["read"], {"result": "Sync: UNCHANGED", "permission_denials": [{"tool_name": "Bash"}]}, True),
                (["read", "attempted", "verified", "unverified"], {"result": "Sync: UPDATED"}, False),
                (["read", "attempted", "verified", "pending"], {"result": "Sync: UPDATED"}, False),
                (["read", "pending-read"], {"result": "Sync: UNCHANGED"}, False),
                (["read", "attempted", "verified", "pending-read"], {"result": "Sync: UPDATED"}, False),
                (["read", "pending-read"], {"result": "Sync: ERROR\nSync: UPDATED"}, False),
                (["read", "pending-read"], {"result": "Sync: BLOCKED"}, False),
                (["read", "pending-read", "pending"], {"result": "Sync: ERROR"}, False),
                (["read", "pending-search"], {"result": "Sync: UNCHANGED"}, True),
                (["read", "attempted", "verified", "pending-search"], {"result": "Sync: UPDATED"}, True),
                (["pending-read"], json.loads(quota), False),
                (["pending-search"], json.loads(quota), False),
                (["read"], json.loads(quota), False),
                (["read", "attempted"], json.loads(quota), False)):
            def launch(argv, **kwargs):
                self.assertFalse(Path(kwargs["cwd"]).is_relative_to(self.root))
                cfg = json.loads(argv[argv.index("--mcp-config") + 1])
                path = Path(cfg["mcpServers"]["scope"]["args"][-1])
                self.assertEqual(json.loads(path.read_text())["assignment"], spec["assignment"])
                markers = {"unverified": "journal-task", "pending-read": "pending-read-task",
                           "pending-search": "pending-search-task"}
                for event in events:
                    (path.parent / markers.get(event, "tracker-" + event)).touch()
                kwargs["stdout"].write(json.dumps(response))
                return Mock(returncode=0)

            with self.subTest(events=events, result=response.get("result")), \
                    patch.object(config, "effective_config", return_value=self.config), \
                    patch.object(provider_runner.subprocess, "Popen", side_effect=launch):
                if accepted:
                    diagnostics = {}
                    self.assertEqual(provider_runner.run(spec, "sync", self.root, "brief", diagnostics=diagnostics),
                                     response["result"])
                    if "pending-search" in events:
                        self.assertEqual(len(diagnostics.get("warnings", [])), 1)
                        self.assertIn("1 unresolved tracker search", diagnostics["warnings"][0])
                    else:
                        self.assertNotIn("warnings", diagnostics)
                else:
                    with self.assertRaises(ProviderFailure) as error:
                        provider_runner.run(spec, "sync", self.root, "brief")
                    self.assertFalse(error.exception.before_work)

    def test_unresolved_search_warns_and_persists_while_retry_clears_warning(self):
        """A finished plan sync with unresolved searches must succeed with a persisted warning count."""
        from agent_box import config
        self.config.workflow.sync.models = [candidate("claude", "haiku", "default")]
        real_popen = subprocess.Popen
        cases = (
            ("UNCHANGED", ["tracker-read", "pending-search-a"], "1 unresolved tracker search"),
            ("UPDATED", ["tracker-read", "tracker-attempted", "tracker-verified",
                         "pending-search-a", "pending-search-b"], "2 unresolved tracker searches"),
            ("UNCHANGED", ["tracker-read"], None),
        )
        for status, markers, expected_warning in cases:
            def launch(argv, **kwargs):
                if "--mcp-config" not in argv:
                    return real_popen(argv, **kwargs)
                cfg = json.loads(argv[argv.index("--mcp-config") + 1])
                scope_path = Path(cfg["mcpServers"]["scope"]["args"][-1])
                for marker in markers:
                    (scope_path.parent / marker).touch()
                kwargs["stdout"].write(json.dumps({"result": f"Checked.\nSync: {status}\n"}))
                return Mock(returncode=0)

            with self.subTest(status=status, markers=markers), \
                    patch.object(config, "effective_config", return_value=self.config), \
                    patch.object(provider_runner.subprocess, "Popen", side_effect=launch):
                result = plan_sync.run(self.root, self.binding, self.adapter, self.config, self.task, managed=True)
                saved = plan_sync.last_result(self.root, self.task, self.sync_scope)
                self.assertEqual((result["status"], saved["status"]), (status, status))
                if expected_warning:
                    for record in (result, saved):
                        self.assertEqual(len(record.get("warnings", [])), 1)
                        self.assertIn(expected_warning, record["warnings"][0])
                        self.assertIn("missed", record["warnings"][0])
                else:
                    self.assertNotIn("warnings", result)
                    self.assertNotIn("warnings", saved)

    def test_scoped_sync_configures_tracker_and_cli_timeouts(self):
        """Managed CLIs must not cut off a 10-minute scoped tracker call before role_tools reports it."""
        from agent_box import agy_launch, config, mcode_launch, role_tools
        self.assertEqual(role_tools.TRACKER_CALL_TIMEOUT_SECONDS, 600)
        self.assertGreater(role_tools.CLIENT_TOOL_TIMEOUT_SECONDS, role_tools.TRACKER_CALL_TIMEOUT_SECONDS)

        seen = {}

        def capture_launch(argv, **kwargs):
            seen["argv"] = list(argv)
            seen["env"] = dict(kwargs["env"])
            if "-o" in argv:
                Path(argv[argv.index("-o") + 1]).write_text("Sync: UNCHANGED\n")
            else:
                kwargs["stdout"].write(json.dumps({"result": "Sync: UNCHANGED"}))
            return Mock(returncode=0)

        with patch.object(config, "effective_config", return_value=self.config), \
                patch.object(provider_runner.subprocess, "Popen", side_effect=capture_launch):
            provider_runner.run(candidate("codex", "gpt-sync", "high"), "sync", self.root, "brief")
        self.assertIn(f"mcp_servers.scope.tool_timeout_sec={role_tools.CLIENT_TOOL_TIMEOUT_SECONDS}", seen["argv"])

        seen.clear()
        with patch.object(config, "effective_config", return_value=self.config), \
                patch.object(provider_runner.subprocess, "Popen", side_effect=capture_launch):
            provider_runner.run(candidate("claude", "haiku", "default"), "sync", self.root, "brief")
        self.assertEqual(seen["env"].get("MCP_TOOL_TIMEOUT"), str(role_tools.CLIENT_TOOL_TIMEOUT_SECONDS * 1000))

        with tempfile.TemporaryDirectory() as tmp:
            private = Path(tmp) / "mcode"
            private.mkdir(mode=0o700)
            profile = private / "profile"
            profile.mkdir(mode=0o700)
            with patch.object(mcode_launch, "role_environment", return_value=("mcode", profile, {})), \
                    patch.object(mcode_launch, "builtin", return_value=("minimax/MiniMax-M2.5", {})):
                mcode_launch.managed(candidate("mcode", "minimax/MiniMax-M2.5", "default"), "sync",
                                     self.config, private, {}, self.root, ())
            scope = json.loads((profile / "mcp.json").read_text())["mcpServers"]["scope"]
            self.assertEqual(scope["timeout"], role_tools.CLIENT_TOOL_TIMEOUT_SECONDS * 1000)

        with tempfile.TemporaryDirectory() as tmp:
            private = Path(tmp) / "agy"
            private.mkdir(mode=0o700)
            probe_cwd = private / "work"
            probe_cwd.mkdir(mode=0o700)
            with patch.object(agy_launch, "role_environment", return_value=("agy", {}, probe_cwd)), \
                    patch.object(agy_launch, "_billing", return_value="gemini"):
                agy_launch.managed(candidate("agy", "gemini-3-flash", "default"), "sync",
                                   self.config, private, {}, self.root, (), redactions=set())
            from agent_box import paths
            scope = json.loads(paths.agy_mcp_path(private / paths.CONTAINER_AGY_ROOT.name).read_text())["mcpServers"]["scope"]
            self.assertEqual(scope["timeoutSeconds"], role_tools.CLIENT_TOOL_TIMEOUT_SECONDS)

    def test_profile_and_runner_keep_tracker_access_separate_from_file_editing(self):
        self.assertLess(len(plan_sync.RULES.split()), 300)
        spec = candidate("codex", "gpt-sync", "high")
        profile = tomllib.loads(agent_profiles.body("codex", "sync", None, spec))
        self.assertNotIn("sandbox_mode", profile)
        self.assertEqual(profile["permissions"]["agent_box_sync"]["extends"], ":read-only")
        self.assertTrue(profile["permissions"]["agent_box_sync"]["network"]["enabled"])
        command = provider_runner.build_command(spec, "sync", self.root, self.report)
        self.assertNotIn("workspace-write", command)
        self.assertIn("read-only", command)
        self.assertNotIn("permissions.agent_box_sync.network.enabled=true", command)
        claude = provider_runner.build_command(candidate("claude", "haiku", "default"), "sync", self.root, self.report)
        tools = claude[claude.index("--tools") + 1]
        self.assertEqual(tools, "")
        allowed = claude[claude.index("--allowedTools") + 1]
        self.assertIn("mcp__scope__tracker", allowed)
        self.assertNotIn("Bash", allowed)
        self.assertIn("--strict-mcp-config", claude)

    def test_only_native_codex_sync_uses_heredocs_and_managed_temp_is_private(self):
        """Bash writes a heredoc of 8 KiB or more to a temporary file; a fully read-only
        sandbox made every long description update fail, while project files must stay closed."""
        spec = candidate("codex", "gpt-sync", "high")
        filesystem = tomllib.loads(agent_profiles.body("codex", "sync", None, spec))["permissions"]["agent_box_sync"]["filesystem"]
        self.assertEqual(filesystem, {":tmpdir": "write", ":slash_tmp": "write", ":workspace_roots": {".": "read"}})
        command = provider_runner.build_command(spec, "sync", self.root, self.report)
        self.assertNotIn("permissions.agent_box_sync", " ".join(command))
        self.assertNotIn("slash_tmp", " ".join(command))
        seen = {}
        def popen(command, **kwargs):
            scratch = Path(kwargs["env"]["TMPDIR"])
            seen.update(tmpdir=scratch, private=scratch.is_dir() and scratch.stat().st_mode & 0o077 == 0)
            Path(command[command.index("-o") + 1]).write_text("Sync: UNCHANGED\n")
            return Mock(returncode=0)
        with patch.object(provider_runner.subprocess, "Popen", side_effect=popen), \
                patch.dict(os.environ, {"TMPDIR": "/tmp"}):
            provider_runner.run(spec, "sync", self.root, "brief")
        self.assertTrue(seen["private"])
        self.assertNotEqual(seen["tmpdir"], Path("/tmp"))
        self.assertFalse(seen["tmpdir"].exists())

    def test_settings_round_trip_menu_and_tiers_share_the_existing_model_mechanism(self):
        settings = self.config.workflow.sync
        settings.policy, settings.scope = "always", "parent"
        settings.events = ["before", "after", "plan"]
        settings.tiers["1"] = [candidate("claude", "tier-sync", "high")]
        parsed = Config.from_dict(json.loads(json.dumps(self.config.to_dict())))
        self.assertEqual(parsed.workflow.sync.scope, "parent")
        path, models = parsed.workflow.models_for("sync", 1)
        self.assertEqual(path, "workflow.sync.tiers.1")
        self.assertEqual(models[0]["model"], "tier-sync")
        self.assertIn("sync", PROJECT_FIELDS["workflow"])
        self.assertIn("sync", config_menu.menu_keys(parsed.workflow.to_dict(), ("workflow",)))
        self.assertEqual(parsed.workflow.validate(), [])

    def test_invalid_sync_settings_fail_before_any_dispatch(self):
        for key, value in (("policy", "sometimes"), ("scope", "all-servers"),
                           ("events", ["merge-whatever"]), ("paths", [1])):
            with self.subTest(key=key):
                config = Config.from_dict({"workflow": {"sync": {key: value}}})
                self.assertTrue(any(f"workflow.sync.{key}" in error for error in config.workflow.validate()))
