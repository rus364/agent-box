"""Read-only diagnostics must not become acceptance or spend a review attempt."""
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from agent_box import git_workflow as gw, workflow, workflow_state
from agent_box.config import BalanceConfig, Config, model_entry
from agent_box.errors import AgentBoxError
from agent_box.repo_binding import Binding
from agent_box.tracker.core import Task, TrackerError
from workflow_fixtures import BINDING, install_profiles, origin_path, patch_agent_homes, repository


class InspectTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        patch_agent_homes(self, self.temporary.name)
        self.root = repository(self.temporary.name)
        gw.git(self.root, "switch", "-c", "ab/1-task")
        (self.root / "code.py").write_text("value = 1\n")
        gw.git(self.root, "add", "code.py")
        gw.git(self.root, "commit", "-m", "implementation")
        self.task = Task("1", "1", "Task", state="In progress", assignees=["1"],
                         description="## Acceptance\n- [x] implementation")
        self.tasks = {"1": self.task}
        self.adapter = Mock()
        self.adapter.get.side_effect = self.tasks.__getitem__
        self.adapter.resolve.side_effect = lambda reference, *args, **kwargs: self.adapter.get(reference)
        self.adapter.identity.return_value = {"id": 1}
        self.config = Config()
        self.config._session_container = False
        self.config.workflow.enabled = True
        self.config.workflow.merge_mode = "local"
        self.config.workflow.auto_push = False
        self.config.workflow.review.policy = "always"
        for item in (
            patch.object(workflow, "repository_root", return_value=self.root),
            patch.object(workflow, "effective_config", return_value=self.config),
            patch.object(workflow, "effective_config_source", return_value="test configuration"),
            patch.object(workflow, "make_adapter", return_value=self.adapter),
            patch.object(Binding, "load", return_value=BINDING),
            patch.object(workflow, "WORKFLOW_STATE", Path(self.temporary.name) / "state"),
            patch.object(workflow_state, "WORKFLOW_STATE", Path(self.temporary.name) / "state"),
        ):
            item.start()
            self.addCleanup(item.stop)
        self.scope = workflow.scope(self.root, "main")
        workflow.save_evidence(self.root, self.task, {
            "scope": self.scope, "validation": {"exit": 0}, "review": {"verdict": "PASS"}})
        workflow.save_review_state(self.root, BINDING, self.task, {"used": 1})

    def dispatch(self, *args):
        return workflow.dispatch(workflow.parser().parse_args(list(args)))

    def snapshot(self):
        return {str(path.relative_to(self.temporary.name)): (path.read_bytes(), path.stat().st_mtime_ns)
                for path in Path(self.temporary.name).rglob("*") if path.is_file()}

    def inspect_readonly(self, task="1"):
        before = self.snapshot()
        self.adapter.reset_mock()
        try:
            return self.dispatch("inspect", task)
        finally:
            self.assertEqual(self.snapshot(), before, "inspect changed Git, working files or evidence")
            self.assertTrue(all(call[0] in ("get", "resolve") for call in self.adapter.mock_calls), self.adapter.mock_calls)

    def test_before_begin_reports_missing_branch_and_lifecycle_appropriate_next_step(self):
        """A not-yet-started or cleaned-up task needs diagnosis without a fabricated scope."""
        gw.git(self.root, "switch", "main")
        gw.git(self.root, "branch", "-D", "ab/1-task")
        for state, next_step in (("Ready", "workflow begin 1"), ("Backlog", "ab-plan"),
                                 ("In progress", "workflow begin 1"), ("In review", "--resume"),
                                 ("Done", "do not restart")):
            with self.subTest(state=state):
                self.task.state = state
                result = self.inspect_readonly()
                self.assertIsNone(result["branch"])
                self.assertIsNone(result["task_branch"])
                self.assertEqual(result["current_branch"], "main")
                self.assertIsNone(result["scope"])
                self.assertFalse(result["acceptance"]["available"])
                self.assertIn("No branch exists", result["acceptance"]["reasons"][0])
                self.assertEqual(result["review"]["budget"]["used"], 1)
                self.assertIsNone(result["review"]["required"])
                self.assertIn(next_step, result["next_step"])

    def test_weighted_roles_defer_launch_choice_without_reading_usage_or_counters(self):
        """Inspect advertises balancing without spending the launch's turn or guessing its native profile."""
        self.config.workflow.balance = BalanceConfig("weighted", {"claude": 3, "codex": 1})
        for role in ("worker", "scout", "reviewer", "sync"):
            self.config.workflow.role(role).models = [model_entry({"provider": name, "model": name})
                                                      for name in ("claude", "codex")]
        (workflow_state.WORKFLOW_STATE / "balance.json").write_text("unreadable counters")
        for provider in ("codex", "claude", None):
            with self.subTest(provider=provider), \
                 patch.dict(os.environ, {"CLAUDECODE": "1" if provider == "claude" else "",
                                         "CODEX_THREAD_ID": "test" if provider == "codex" else ""}), \
                 patch.object(workflow, "usage_snapshot", side_effect=AssertionError("usage read")), \
                 patch.object(workflow, "balance_vendor", side_effect=AssertionError("counter consumed")):
                inspected = self.inspect_readonly()
                routes = {**inspected["execution"], "sync": inspected["plan_sync"]["execution"]}
                for role in ("worker", "scout", "reviewer", "sync"):
                    self.assertEqual(routes[role]["native"], {})
                    self.assertEqual(routes[role]["mode"], "delegate")
                    self.assertIs(routes[role]["balanced"], True)
                    if provider:
                        self.assertEqual(routes[role]["for_this_session"], "balanced")
                    else:
                        self.assertNotIn("for_this_session", routes[role])
                    command = "review" if role == "reviewer" else "sync" if role == "sync" else "delegate"
                    self.assertIn(f"agent-box workflow {command} 1", routes[role]["managed"])
                    self.assertNotIn("--native", routes[role]["managed"])

    def test_static_balance_check_respects_vendor_identity_tiers_pins_and_disabled_mode(self):
        """Shares that rotate the opener suppress a native route; tier lists and pins remain authoritative."""
        c = self.config.workflow
        c.balance = BalanceConfig("weighted", {"claude": 1, "codex": 1, "api": 1})
        c.worker.models = [model_entry({"provider": "claude", "model": "one"}),
                           model_entry({"provider": "claude", "model": "two", "api_provider": "api"})]
        c.worker.tiers["1"] = [c.worker.models[0]]
        install_profiles(self.config)
        self.assertIn("balanced", workflow.execution(self.config, "worker", None, "1"))
        self.assertNotIn("balanced", workflow.execution(self.config, "worker", 1, "1"))
        c.balance.weights["api"] = 0
        self.assertEqual(workflow.execution(self.config, "worker", None, "1")["native"], {"claude": "ab-worker"})
        c.balance.weights["api"] = 1
        c.pins["worker"] = c.worker.models
        self.assertNotIn("balanced", workflow.execution(self.config, "worker", None, "1"))
        c.pins.clear()
        c.balance.mode = "off"
        self.assertEqual(workflow.execution(self.config, "worker", None, "1")["native"], {"claude": "ab-worker"})

    def test_speed_warning_does_not_skip_a_candidate_or_hide_an_independent_blocker(self):
        """Only the login blocks this candidate. Inspect should still explain the speed choice."""
        self.config.workflow.worker.models = [model_entry(dict(provider="mcode", model="minimax/MiniMax-M4",
                                                               effort="low", speed="standard"))]
        with patch.object(workflow, "_check_mcode_login") as login:
            inspected = self.inspect_readonly()
            self.assertNotIn("skipped_candidates", inspected["execution"]["worker"])
            warning, = inspected["warnings"]
            self.assertRegex(warning, "MiniMax Code.*standard.*default speed")
            self.assertNotIn("cannot run", warning)
            login.side_effect = AgentBoxError("missing login")
            blocked = self.inspect_readonly()
            skipped, = blocked["execution"]["worker"]["skipped_candidates"]
            self.assertIn("No MiniMax login", skipped["reason"])
            self.assertIn(warning, blocked["warnings"])

    def test_skipped_reviewers_follow_the_effective_tier_and_ignore_transport_advisories(self):
        """Only disabled Fast in the active list should be reported as a skipped reviewer."""
        from test_external_config import external_config

        self.config.agents.external_apis = external_config().agents.external_apis
        self.config.agents.external_apis["deepseek"].claude.env["CLAUDE_CODE_DISABLE_FAST_MODE"] = "1"
        self.task.labels = ["ab:tier:1"]
        self.config.workflow.use_tiers = True
        review = self.config.workflow.review
        disabled = model_entry(dict(provider="claude", api_provider="deepseek", model="external-small", speed="fast"))
        available = model_entry(dict(provider="claude", model="opus", speed="fast"))
        with patch.dict(os.environ, {"CLAUDE_CODE_USE_FOUNDRY": "1"}):
            review.models, review.tiers["1"] = [disabled], [available]
            inspected = self.inspect_readonly()
            self.assertNotIn("skipped_candidates", inspected["execution"]["reviewer"])
            self.assertTrue(any("Foundry" in line and "default speed" in line for line in inspected["warnings"]))
            review.models, review.tiers["1"] = [available], [disabled]
            skipped, = self.inspect_readonly()["execution"]["reviewer"]["skipped_candidates"]
            self.assertIn("claude@deepseek:external-small", skipped["candidate"])
            self.assertIn("CLAUDE_CODE_DISABLE_FAST_MODE", skipped["reason"])

    def test_native_profile_inspection_never_reads_usage_or_consumes_a_turn(self):
        """The native reserve is a launch check; inspecting ordered lists must stay static and read-only."""
        for role in ("worker", "scout", "reviewer", "sync"):
            self.config.workflow.role(role).models = [model_entry({"provider": "codex", "model": role, "effort": "high"})]
        install_profiles(self.config)
        with patch.object(workflow, "usage_snapshot", side_effect=AssertionError("usage read")), \
                patch.object(workflow, "balance_vendor", side_effect=AssertionError("turn consumed")):
            inspected = self.inspect_readonly()
        routes = {**inspected["execution"], "sync": inspected["plan_sync"]["execution"]}
        for role, route in routes.items():
            self.assertEqual(route["native"], {"codex": f"ab-{role}"})

    def test_a_sole_weighted_vendor_behind_an_unweighted_opener_is_not_promised_natively(self):
        """Selection opens with the weighted vendor, so inspect must not advertise the unweighted opener's profile."""
        c = self.config.workflow
        c.worker.models = [model_entry({"provider": "codex", "model": "one"}),
                           model_entry({"provider": "claude", "model": "two"})]
        c.balance = BalanceConfig("weighted", {"codex": 0, "claude": 1})
        route = workflow.execution(self.config, "worker", None, "1")
        self.assertEqual((route["native"], "balanced" in route), ({}, True))
        c.balance.weights = {"codex": 1, "claude": 0}
        install_profiles(self.config)
        self.assertEqual(workflow.execution(self.config, "worker", None, "1")["native"], {"codex": "ab-worker"})

    def test_balanced_native_refusal_names_the_command_that_selects_the_launch(self):
        """The refusal must name balancing instead of falsely blaming the first candidate's provider."""
        self.config.workflow.balance = BalanceConfig("weighted", {"claude": 1, "codex": 1})
        self.config.workflow.worker.models = [model_entry({"provider": name, "model": name})
                                              for name in ("claude", "codex")]
        with patch.object(workflow, "session_provider", return_value="claude"):
            route = workflow.execution(self.config, "worker", None, "1")
            with self.assertRaisesRegex(AgentBoxError, "Weighted vendor choice.*run agent-box workflow delegate"):
                workflow.native_provider(route, "claude")

    def test_next_step_pairs_missing_validation_with_only_an_outstanding_local_review(self):
        """A PASS, an exemption or a future PR review must not start a local round."""
        workflow.evidence_path(self.root, self.task).unlink()
        validate = "agent-box workflow validate 1 -- COMMAND ARGS"
        step = self.inspect_readonly()["next_step"]
        self.assertIn(validate, step)
        self.assertIn("agent-box workflow review 1 [--native]", step)
        self.assertIn("concurrently on this committed head", step)
        self.assertIn("execution.reviewer", step)
        # A round already open for this head continues; only validation is relaunched.
        pending = {**workflow.read_review_state(self.root, BINDING, self.task),
                   "pending": "r1", "pending_backend": "native", "results": [], "pending_scope": self.scope}
        with patch.object(workflow, "read_review_state", return_value=pending):
            self.assertEqual(self.inspect_readonly()["next_step"],
                             f"Validate this head with {validate}; the open review round continues")
            # Validation finishing first must not invite a second launch over the open round.
            workflow.save_evidence(self.root, self.task, {"scope": self.scope, "validation": {"exit": 0}})
            self.assertIn("Wait for the open review round", self.inspect_readonly()["next_step"])
            # A native fallback after a cloud timeout keeps its round on a cloud route too.
            self.config.workflow.merge_mode = "github"
            self.config.workflow.review.github_provider = "codex"
            self.assertIn("Wait for the open review round", self.inspect_readonly()["next_step"])
            self.config.workflow.merge_mode = "local"
        with patch.object(workflow, "read_review_state", return_value=dict(pending, pending_backend="cloud")):
            self.assertEqual(self.inspect_readonly()["next_step"],
                             "Poll the open pull request review with agent-box workflow review 1")
        workflow.evidence_path(self.root, self.task).unlink(missing_ok=True)
        # A round left by an earlier commit or a managed round that ended needs a new review.
        for state, status in ((dict(pending, pending_scope="earlier"), None),
                              (dict(pending, pending_backend="managed"), "ended_without_response")):
            with (self.subTest(state=state["pending_scope"], backend=state["pending_backend"]),
                  patch.object(workflow, "read_review_state", return_value=state),
                  patch.object(workflow, "managed_round_status", return_value=status)):
                inspected = self.inspect_readonly()
                self.assertIn("concurrently on this committed head", inspected["next_step"])
                if state["pending_scope"] != self.scope:
                    self.assertEqual(inspected["review"]["pending_round"]["status"], "outdated")

        validation_only = f"Validate this head with {validate}"
        self.config.workflow.review.policy = "off"
        self.assertEqual(self.inspect_readonly()["next_step"], validation_only)
        self.config.workflow.review.policy = "always"
        self.config.workflow.merge_mode = "github"
        self.config.workflow.review.github_provider = "codex"
        self.assertEqual(self.inspect_readonly()["next_step"], validation_only)
        self.config.workflow.merge_mode = "local"
        workflow.save_evidence(self.root, self.task, {"scope": self.scope, "review": {"verdict": "PASS"}})
        self.assertEqual(self.inspect_readonly()["next_step"], validation_only)

    def test_next_step_reuses_validation_across_review_and_finish(self):
        """A recorded success must retire the hint to run the suite again."""
        workflow.save_evidence(self.root, self.task, {"scope": self.scope, "validation": {"exit": 0}})
        step = self.inspect_readonly()["next_step"]
        self.assertIn("workflow review 1 [--native]", step)
        self.assertIn("execution.reviewer", step)
        self.assertNotIn("workflow validate", step)
        workflow.save_evidence(self.root, self.task, {"scope": self.scope, "validation": {"exit": 0},
                                                      "review": {"verdict": "PASS"}})
        self.assertIn("workflow finish 1", self.inspect_readonly()["next_step"])
        self.task.state = "In review"
        self.assertIn("ab-land", self.inspect_readonly()["next_step"])
        self.config.workflow.merge_mode = "github"
        self.assertIn("ab-pr", self.inspect_readonly()["next_step"])
        # A PASS covers this head on every route; another paid round would add nothing.
        self.config.workflow.review.github_provider = "codex"
        self.assertNotIn("workflow review 1", self.inspect_readonly()["next_step"])
        # Without one, the verdict comes from the pull request rather than from
        # a local round the parent cannot open.
        workflow.save_evidence(self.root, self.task, {"scope": self.scope, "validation": {"exit": 0}})
        self.assertIn("workflow review 1", self.inspect_readonly()["next_step"])
        self.assertNotIn("--native", self.inspect_readonly()["next_step"])
        self.task.state = "In progress"
        self.assertIn("workflow finish 1", self.inspect_readonly()["next_step"])

    def test_findings_and_budget_stops_do_not_prompt_an_automatic_repeat(self):
        """A new round on unchanged work needs a deliberate decision."""
        for verdict in ("NEEDS_WORK", "INCONCLUSIVE"):
            workflow.save_evidence(self.root, self.task, {
                "scope": self.scope, "validation": {"exit": 0}, "review": {"verdict": verdict}})
            step = self.inspect_readonly()["next_step"]
            self.assertIn("Fix or answer", step)
            self.assertNotIn("workflow review 1", step)
        self.config.workflow.review.policy = "auto"
        self.assertIn("Fix or answer", self.inspect_readonly()["next_step"])
        self.config.workflow.review.policy = "always"
        for state in ({"used": self.config.workflow.review.max_rounds}, {"used": 1, "failures": 2}):
            workflow.save_review_state(self.root, BINDING, self.task, state)
            step = self.inspect_readonly()["next_step"]
            self.assertIn("Ask the user", step)
            self.assertIn("workflow review-budget 1", step)

    def test_cloud_route_does_not_suggest_skipped_review_or_hide_required_approval(self):
        """The PR route cannot turn a policy exemption into a review or approve absorbed work."""
        self.config.workflow.merge_mode = "github"
        self.config.workflow.review.github_provider = "codex"
        self.task.state = "In review"
        workflow.save_evidence(self.root, self.task, {"scope": self.scope, "validation": {"exit": 0}})
        for policy in ("off", "auto"):
            self.config.workflow.review.policy = policy
            self.assertNotIn("workflow review 1", self.inspect_readonly()["next_step"])
        self.config.workflow.review.policy = "off"
        self.config.workflow.merge_mode = "local"
        gw.git(self.root, "branch", "-f", "main", "HEAD")
        workflow.save_evidence(self.root, self.task, {
            "scope": workflow.scope(self.root, "main"), "validation": {"exit": 0}})
        self.assertIn("workflow approve 1 --reason", self.inspect_readonly()["next_step"])
        self.config.workflow.merge_mode = "github"
        workflow.save_evidence(self.root, self.task, {
            "scope": workflow.scope(self.root, "main"), "validation": {"exit": 0}, "review": {"verdict": "PASS"}})
        self.assertNotIn("workflow review 1", self.inspect_readonly()["next_step"])

    def test_deferred_branch_resumes_before_acceptance_counts(self):
        """An existing branch and a PASS cannot override the tracker lifecycle."""
        for state in ("Backlog", "Ready"):
            self.task.state = state
            step = self.inspect_readonly()["next_step"]
            self.assertNotIn("workflow finish", step)
            self.assertNotIn("workflow validate", step)
            self.assertIn("workflow resume 1", step)
            self.assertEqual("ask them first" in step, state == "Backlog")

    def test_done_parent_without_branch_never_suggests_begin(self):
        """A normal cleanup must not turn completion into an instruction to restart."""
        self.task.state = "Done"
        gw.git(self.root, "switch", "main")
        gw.git(self.root, "branch", "-D", "ab/1-task")
        for args in (("land", "1", "inspect"), ("finish", "1"), ("validate", "1", "--", "true"),
                     ("approve", "1", "--reason", "Already closed")):
            with self.subTest(args=args), self.assertRaises(AgentBoxError) as refusal:
                self.dispatch(*args)
            self.assertIn("Done", str(refusal.exception))
            self.assertNotIn("workflow begin", str(refusal.exception))

    def test_a_parent_branch_that_never_left_the_base_asks_for_work(self):
        """Git shows the same two commits for an unmoved branch and a base that absorbed the head."""
        gw.git(self.root, "switch", "-C", "ab/1-task", "main")
        self.assertIn("Commit the implementation", self.inspect_readonly()["next_step"])
        self.task.state = "In review"
        self.assertNotIn("Commit the implementation", self.inspect_readonly()["next_step"])

    def test_an_unstarted_subtask_is_sent_to_work_and_a_done_one_to_its_parent(self):
        """A finished subtask's branch is released, so proposing a switch to it sent work nowhere."""
        child = Task("2", "1", "Child", parent="1", state="In progress", assignees=["1"],
                     description="## Acceptance\n- [ ] child work")
        self.tasks["2"] = child
        self.task.children = ["2"]
        gw.git(self.root, "switch", "-c", "ab/2-child")
        self.assertIn("Commit the implementation", self.inspect_readonly("2")["next_step"])
        (self.root / "child.py").write_text("value = 2\n")
        gw.git(self.root, "add", "child.py")
        gw.git(self.root, "commit", "-m", "child work")
        workflow.save_evidence(self.root, child, {"scope": workflow.scope(self.root, "ab/1-task"),
                                                  "validation": {"exit": 0}, "review": {"verdict": "PASS"}})
        self.assertIn("workflow finish 2", self.inspect_readonly("2")["next_step"])
        child.state = "Done"
        gw.git(self.root, "switch", "ab/1-task")
        for released in (False, True):
            if released:
                gw.git(self.root, "branch", "-D", "ab/2-child")
            with self.subTest(released=released):
                step = self.inspect_readonly("2")["next_step"]
                self.assertNotIn("ab/2-child", step)
                self.assertIn("workflow inspect 1", step)

    def test_an_integrated_subtask_branch_is_not_mistaken_for_one_that_never_moved(self):
        """A failed Done write leaves the child's commits inside the parent, where Git stops telling them apart."""
        child = Task("2", "1", "Child", parent="1", state="In progress", assignees=["1"],
                     description="## Acceptance\n- [x] child work")
        self.tasks["2"] = child
        self.task.children = ["2"]
        start = gw.head_sha(self.root)
        gw.git(self.root, "switch", "-c", "ab/2-child")
        (self.root / "child.py").write_text("value = 2\n")
        gw.git(self.root, "add", "child.py")
        gw.git(self.root, "commit", "-m", "child work")
        gw.git(self.root, "switch", "ab/1-task")
        gw.git(self.root, "merge", "--ff-only", "ab/2-child")
        gw.git(self.root, "switch", "ab/2-child")
        workflow.save_evidence(self.root, child, {
            "child_start": {"head": start, "parent": "1", "work_observed": True},
            "scope": workflow.scope(self.root, "ab/1-task"),
            "validation": {"exit": 0}, "review": {"verdict": "PASS"}})
        self.assertIn("workflow finish 2", self.inspect_readonly("2")["next_step"])

    def test_dirty_tree_and_other_or_detached_branch_never_expose_saved_acceptance(self):
        """Even valid cached PASS belongs only to the clean checked-out task scope."""
        (self.root / "code.py").write_text("value = 2\n")
        (self.root / ".review-brief.md").write_text("temporary review input")
        result = self.inspect_readonly()
        self.assertIsNone(result["scope"])
        self.assertIsNone(result["validation"])
        self.assertIsNone(result["review"]["independent_verdict"])
        self.assertIn("code.py", result["acceptance"]["reasons"][0])
        self.assertIn(".review-brief.md", result["acceptance"]["reasons"][0])
        gw.git(self.root, "restore", "code.py")
        (self.root / ".review-brief.md").unlink()
        for destination in ("main", "--detach"):
            gw.git(self.root, "switch", destination)
            result = self.inspect_readonly()
            self.assertIsNone(result["scope"])
            self.assertEqual(result["branch"], "ab/1-task")
            self.assertEqual(result["task_branch"], "ab/1-task")
            self.assertEqual(result["current_branch"], "main" if destination == "main" else None)
            self.assertIn("not task branch", result["acceptance"]["reasons"][0])
        gw.git(self.root, "switch", "ab/1-task")
        result = self.inspect_readonly()
        self.assertEqual(result["scope"], self.scope)
        self.assertTrue(result["acceptance"]["available"])
        self.assertEqual(result["validation"], {"exit": 0})
        self.assertEqual(result["review"]["independent_verdict"], "PASS")

    def test_subtask_needs_its_own_branch_and_uses_parent_as_diff_base(self):
        """The parent's checked-out branch cannot supply acceptance for an unstarted child."""
        child = Task("2", "1", "Child", parent="1", state="Ready",
                     description="## Acceptance\n- [ ] child work")
        self.tasks["2"] = child
        self.task.children = ["2"]
        result = self.inspect_readonly("2")
        self.assertEqual(result["branch"], "ab/1-task")
        self.assertIsNone(result["task_branch"])
        self.assertIsNone(result["scope"])
        gw.git(self.root, "switch", "-c", "ab/2-child")
        result = self.inspect_readonly("2")
        self.assertEqual(result["task_branch"], "ab/2-child")
        self.assertEqual(result["scope"], workflow.scope(self.root, "ab/1-task"))

    def test_preview_and_begin_agree_when_the_parent_must_also_be_created(self):
        """The child forks from the prospective parent even when both start at main's commit."""
        parent = self.tasks["3"] = Task("3", "1", "New parent", state="In progress", assignees=["1"])
        child = self.tasks["2"] = Task("2", "1", "Child", state="In progress", assignees=["1"], parent=parent.id)
        head = gw.local_branch_head(self.root, "main")
        expected = {"branch": "ab/2-child", "from_branch": "ab/3-new-parent", "commit": head}
        expected_parent = {"branch": "ab/3-new-parent", "from_branch": "main", "commit": head}
        preview = self.inspect_readonly(child.id)
        began = self.dispatch("begin", child.id, "--resume")
        for result in (preview, began):
            self.assertEqual(result["branch_start"], expected)
            self.assertEqual(result["parent_branch_start"], expected_parent)
            self.assertEqual(result["integration_target"], "ab/3-new-parent")
            self.assertEqual(result["base"], "main")
        self.assertEqual(gw.head_sha(self.root), head)
        self.assertEqual(workflow.read_evidence(self.root, parent)["branch_root"], parent.id)

    def test_remote_only_default_supplies_the_start_without_becoming_the_upstream(self):
        """A tag with the default branch's name cannot redirect a new task away from origin."""
        task = self.tasks["3"] = Task("3", "1", "New task", state="In progress", assignees=["1"])
        base_head = gw.local_branch_head(self.root, "main")
        gw.git(self.root, "branch", "-d", "main")
        gw.git(self.root, "tag", "main", "HEAD")
        preview = self.inspect_readonly(task.id)
        result = self.dispatch("begin", task.id, "--resume")
        self.assertEqual(preview["branch_start"], result["branch_start"])
        self.assertEqual(result["branch_start"]["commit"], base_head)
        self.assertEqual(gw.head_sha(self.root), base_head)
        self.assertEqual(gw.git(self.root, "for-each-ref", "--format=%(upstream)", "refs/heads/ab/3-new-task"), "")

    def test_standalone_branch_moved_under_a_working_parent(self):
        """The tracker move needs parent work only once, before either entry point can claim or switch."""
        child = self.tasks["2"] = Task("2", "1", "Child", state="Ready", assignees=["1"])
        self.adapter.update.side_effect = lambda task, fields: task

        def set_state(task, state):
            task.state = state
            return task

        self.adapter.set_state.side_effect = set_state
        task_branch, target = "ab/2-child", "ab/1-task"
        main = gw.local_branch_head(self.root, "main")
        target_head = gw.local_branch_head(self.root, target)
        standalone = self.dispatch("begin", child.id)
        self.assertEqual(standalone["branch_start"], {"branch": task_branch, "from_branch": "main", "commit": main})
        child.parent = self.task.id
        reason = self.inspect_readonly(child.id)["resume_blocker"]
        self.assertIn("already contains the task head", reason)
        self.assertIn("If the branch was empty or work must continue, preserve any existing work "
                      f"and start from {target}", reason)
        (self.root / "child.py").write_text("value = 2\n")
        gw.git(self.root, "add", "child.py")
        gw.git(self.root, "commit", "-m", "standalone work")
        child_head = gw.head_sha(self.root)
        checked_out = self.inspect_readonly(child.id)
        self.assertEqual(checked_out["acceptance"], {"available": True, "reasons": []})
        self.assertEqual(checked_out["review"]["files"], 1)
        gw.git(self.root, "switch", "main")
        preview = self.inspect_readonly(child.id)
        self.assertEqual(preview["task_branch_head"], child_head)
        self.assertEqual(preview["integration_target"], target)
        self.assertIsNone(preview["branch_start"])
        reason = preview["resume_blocker"]
        self.assertEqual(reason, checked_out["resume_blocker"])
        self.assertEqual(reason, preview["next_step"])
        self.assertIsNone(preview["base_change"])
        for detail in (task_branch, child_head, target, target_head, "replay only"):
            self.assertIn(detail, reason)
        with patch.object(workflow, "claim", side_effect=AssertionError("premature claim")):
            for args in (("begin", child.id, "--resume"), ("resume", child.id)):
                with self.assertRaises(AgentBoxError) as refusal:
                    self.dispatch(*args)
                self.assertEqual(str(refusal.exception), reason)
                self.assertEqual(gw.current_branch(self.root), "main")
                self.assertEqual(gw.local_branch_head(self.root, task_branch), child_head)

        gw.git(self.root, "branch", "-m", task_branch, "preserved-child")
        creation = {"branch": task_branch, "from_branch": target, "commit": target_head}
        self.assertEqual(self.inspect_readonly(child.id)["branch_start"], creation)
        self.assertEqual(self.dispatch("begin", child.id, "--resume")["branch_start"], creation)
        gw.git(self.root, "switch", target)
        gw.git(self.root, "commit", "--allow-empty", "-m", "later parent work")
        self.assertEqual(self.dispatch("resume", child.id)["task_branch_head"], target_head)

    def test_shallow_clone_blocks_reparented_task_when_parent_is_a_proven_descendant(self):
        """A visible path from the task to its new parent proves the missing work even at a shallow boundary."""
        gw.git(self.root, "push", "origin", "HEAD:main")
        root = Path(self.temporary.name) / "shallow"
        gw.git(self.root, "clone", "--depth=1", origin_path(self.temporary.name).as_uri(), root)
        self.assertEqual(gw.git(root, "rev-parse", "--is-shallow-repository"), "true")
        child = self.tasks["2"] = Task("2", "1", "Child", state="In progress", assignees=["1"])
        task_branch, target = "ab/2-child", "ab/1-task"
        with patch.object(workflow, "repository_root", return_value=root):
            child_head = gw.head_sha(root)
            self.dispatch("begin", child.id, "--resume")
            gw.git(root, "switch", "-c", target, "main")
            gw.git(root, "-c", "user.name=Test", "-c", "user.email=test@example.invalid",
                   "commit", "--allow-empty", "-m", "parent work")
            target_head = gw.head_sha(root)
            child.parent = self.task.id
            gw.git(root, "switch", "main")
            refs = gw.git(root, "show-ref")
            reason = self.inspect_readonly(child.id)["resume_blocker"]
            self.assertIsNotNone(reason)
            for detail in (f"refs/heads/{task_branch} at {child_head}", f"refs/heads/{target} at {target_head}",
                           "already contains the task head"):
                self.assertIn(detail, reason)
            for args in (("begin", child.id, "--resume"), ("resume", child.id)):
                with self.subTest(args=args), patch.object(workflow, "claim") as claim, \
                        patch.object(gw, "switch_branch") as switch:
                    with self.assertRaises(AgentBoxError) as refusal:
                        self.dispatch(*args)
                    self.assertEqual(str(refusal.exception), reason)
                    claim.assert_not_called()
                    switch.assert_not_called()
                    self.assertEqual(gw.current_branch(root), "main")
                    self.assertEqual(gw.git(root, "show-ref"), refs)

    def test_existing_child_replayed_onto_its_new_parent_can_resume(self):
        """A child creation record still describes its no-work start after its selected root changes."""
        child = self.tasks["2"] = Task("2", "1", "Child", parent="1", state="In progress", assignees=["1"])
        start = {"parent": "3", "head": gw.local_branch_head(self.root, "main"), "work_observed": True}
        workflow.save_evidence(self.root, child, {"child_start": start})
        gw.git(self.root, "branch", "ab/2-child", "ab/1-task")
        self.assertIsNone(self.dispatch("begin", child.id, "--resume")["branch_start"])
        self.assertEqual(workflow.read_evidence(self.root, child)["child_start"], start)
        gw.git(self.root, "switch", "ab/1-task")
        gw.git(self.root, "commit", "--allow-empty", "-m", "more work on the same parent")
        resumed = self.dispatch("resume", child.id)
        self.assertEqual(len(resumed["warnings"]), 1)
        self.assertIn("Base ab/1-task advanced", resumed["warnings"][0])
        self.assertIn("already contains ab/2-child", resumed["warnings"][0])
        self.assertIsNone(self.inspect_readonly(child.id)["resume_blocker"])

    def test_reparented_branch_without_a_merge_base_has_no_inspectable_diff(self):
        """Resume provenance can explain a refusal even when unrelated histories prevent a diff."""
        child = self.tasks["2"] = Task("2", "1", "Child", parent="1", state="In progress", assignees=["1"])
        unrelated = gw.git(self.root, "commit-tree", "HEAD^{tree}", "-m", "separate history")
        gw.git(self.root, "switch", "-c", "ab/2-child", unrelated)
        workflow.save_evidence(self.root, child, {"branch_root": child.id})

        result = self.inspect_readonly(child.id)
        self.assertIn("Recorded root 2", result["resume_blocker"])
        self.assertFalse(result["acceptance"]["available"])
        self.assertIn("No merge base", result["acceptance"]["reasons"][0])
        self.assertIsNone(result["scope"])

    def test_parent_history_without_a_record_is_advisory(self):
        """An externally created child can resume with both observed heads available for manual inspection."""
        child = self.tasks["2"] = Task("2", "1", "Child", parent="1", state="In progress", assignees=["1"])
        gw.git(self.root, "branch", "ab/2-child", "main")
        preview = self.inspect_readonly(child.id)
        for output in (preview, self.dispatch("begin", child.id, "--resume"), self.dispatch("resume", child.id)):
            warning = next(message for message in output["warnings"] if "tracker relationship" in message)
            self.assertIn(preview["task_branch_head"], warning)
            self.assertIn(preview["integration_target_head"], warning)
            self.assertIn("diff", warning)
        self.assertNotIn("branch_root", workflow.read_evidence(self.root, child))

    def test_ambiguous_refs_and_failed_git_tracker_or_budget_reads_remain_errors(self):
        """Diagnostic availability must not hide broken authority as ordinary missing work."""
        gw.git(self.root, "branch", "ab/1-duplicate")
        with self.assertRaisesRegex(AgentBoxError, "Several local branches"):
            self.inspect_readonly()
        gw.git(self.root, "branch", "-D", "ab/1-duplicate")
        (self.root / "dirty").write_text("untracked")
        with patch.object(self.adapter, "get", side_effect=TrackerError("unavailable")), \
             self.assertRaisesRegex(TrackerError, "unavailable"):
            self.inspect_readonly()
        original = gw._run

        def fail_status(args, **kwargs):
            if "status" in args:
                self.assertFalse(kwargs.get("text", True))
                return subprocess.CompletedProcess(args, 128, b"", b"index unavailable: file-\xff")
            return original(args, **kwargs)

        with patch.object(gw, "_run", side_effect=fail_status), \
             self.assertRaisesRegex(AgentBoxError, r"Cannot inspect working tree: index unavailable: file-\\xff"):
            self.inspect_readonly()

        def fail_branch(args, **kwargs):
            if "symbolic-ref" in args and "HEAD" in args:
                return subprocess.CompletedProcess(args, 128, "", "index unavailable")
            return original(args, **kwargs)

        with patch.object(gw, "_run", side_effect=fail_branch), \
             self.assertRaisesRegex(AgentBoxError, "Cannot read current Git branch"):
            self.inspect_readonly()
        workflow.review_budget_path(self.root, BINDING, self.task).write_text("broken")
        with self.assertRaisesRegex(AgentBoxError, "Cannot read review budget"):
            self.inspect_readonly()

    def test_in_tree_brief_blocks_acceptance_without_spending_review_budget(self):
        """The early dirty refusal leaves evidence intact; moving the same brief enables a native round."""
        # Completion owns its lock before checking cleanliness; lock-file creation
        # does not spend review budget or change acceptance evidence.
        with workflow.lock(self.root, "review-budget", task=self.task.id), workflow.lock(self.root, "work"):
            pass
        brief = self.root / ".review-brief.md"
        brief.write_text("Changes/reasons: implementation. Risks: none known. Validation: tests only.")
        for args in (("review", "1", "--native", "--brief", str(brief)),
                     ("review", "1", "--brief", str(brief)),
                     ("approve", "1", "--reason", "User accepts"),
                     ("validate", "1", "--", "true"), ("finish", "1"), ("land", "1", "merge")):
            with self.subTest(command=args[0]):
                # Family lock files carry a holder note rewritten on every reservation.
                unlocked = lambda: {k: v for k, v in self.snapshot().items()
                                    if not ("/families/" in k and k.endswith(".lock"))}
                before = unlocked()
                with self.assertRaisesRegex(AgentBoxError, "requires a clean working tree") as error:
                    self.dispatch(*args)
                self.assertIn(".review-brief.md", str(error.exception))
                self.assertNotIn("changing workflow branches", str(error.exception))
                self.assertEqual(unlocked(), before)
        external = Path(self.temporary.name) / "review-brief.md"
        brief.rename(external)
        opened = self.dispatch("review", "1", "--native", "--provider", "claude", "--brief", str(external))
        self.assertEqual(opened["scope"], self.scope)
        self.assertEqual(opened["review_budget"]["used"], 1)

    def test_dirty_filenames_are_quoted_bounded_and_keep_status_columns(self):
        """Unusual names remain recognizable without allowing an unbounded diagnostic."""
        (self.root / "code.py").write_text("modified")
        for name in (' leading name ', 'quote"name', 'line\nbreak', '名前\u2028ファイル'):
            (self.root / name).write_text("untracked")
        changes = gw.worktree_changes(self.root)
        self.assertIn(" M code.py", changes)
        self.assertTrue(any('line\\nbreak' in item for item in changes))
        self.assertTrue(any(' leading name ' in item for item in changes))
        self.assertTrue(any('名前\u2028ファイル' in item for item in changes))
        for number in range(20):
            (self.root / f"extra-{number:02}").write_text("untracked")
        reason = self.inspect_readonly()["acceptance"]["reasons"][0]
        self.assertIn("15 more", reason)
        self.assertLess(len(reason), 2400)
        self.assertNotIn("extra-19", reason)
