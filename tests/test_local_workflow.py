"""Local landing proves integration from Git without GitHub or stored merge state."""
import os
import subprocess
import tempfile
import unittest
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from agent_box import git_workflow as gw
from agent_box import plan_sync, workflow
from agent_box import workflow_state
from agent_box.config import Config
from agent_box.errors import AgentBoxError
from agent_box.repo_binding import Binding
from agent_box.tracker.core import Task
from workflow_fixtures import (
    BINDING, LandingCase, answer, candidate, clone, install_profiles, repository, routing_session, selected_route,
)


class LocalLandTests(LandingCase):

    def staged_pass(self):
        review = self.config.workflow.review
        final = candidate("codex", "final-model", "high")
        review.policy, review.final_review = "always", True
        review.models, review.final_reviewer = [final], final.copy()
        evidence = workflow.evidence(self.root, self.parent, workflow.scope(self.root, "main"), "main")
        return {**evidence, "validation": {"exit": 0}, "review": {"verdict": "PASS", "route": final}}

    def test_staged_merge_requires_the_expected_destination_when_git_advances_it(self):
        """A concurrent fast-forward to an ancestor changes the scope without causing a merge conflict."""
        from agent_box import local_workflow

        middle = gw.head_sha(self.root)
        gw.git(self.root, "commit", "--allow-empty", "-m", "head reviewed on the old base")
        head = gw.head_sha(self.root)
        saved = self.staged_pass()
        constraints = local_workflow._constraints

        def check_and_move(root, task):
            result = constraints(root, task)
            gw.git(self.root, "update-ref", "refs/heads/main", middle, saved["base_head"])
            return result

        with patch.object(local_workflow, "_constraints", side_effect=check_and_move), \
             self.assertRaisesRegex(AgentBoxError, "from the checked scope"):
            self.operate("merge", saved=saved)
        self.assertEqual(gw.local_branch_head(self.root, "main"), middle)
        self.assertEqual(gw.current_branch(self.root), "ab/7-parent")
        self.adapter.set_state.assert_not_called()

        self.assertEqual(self.operate("merge", saved=self.staged_pass())["state"], "Done")
        self.assertEqual(gw.current_branch(self.root), "main")
        self.assertEqual(gw.head_sha(self.root), head)
        self.assertEqual(gw.worktree_changes(self.root), [])

    def test_direct_ref_update_preserves_an_occupied_base(self):
        """The guarded ref update remains unsafe for an occupied base, which must advance in place."""
        checkout = Path(self.temporary.name) / "other-checkout"
        gw.git(self.root, "worktree", "add", checkout, "main")
        saved = self.staged_pass()
        with self.assertRaisesRegex(AgentBoxError, "worktree"):
            gw.advance_local_base(self.root, "main", saved["head"], saved["base_head"])
        self.assertEqual(gw.head_sha(checkout), saved["base_head"])

        self.assertEqual(self.operate("merge", saved=saved)["state"], "Done")
        self.assertEqual(gw.head_sha(checkout), saved["head"])
        self.assertEqual(gw.worktree_changes(checkout), [])
        self.assertEqual(gw.current_branch(self.root), self.info["branch"])

    def test_retry_after_tracker_failure_keeps_the_task_branch_when_base_is_occupied(self):
        """A retry completes Done after a fast-forward in another checkout."""
        checkout = Path(self.temporary.name) / "base-checkout"
        gw.git(self.root, "worktree", "add", checkout, "main")
        saved = self.staged_pass()
        workflow.save_evidence(self.root, self.parent, saved)

        def set_state(task, state):
            if self.adapter.set_state.call_count == 1:
                raise AgentBoxError("tracker unavailable")
            task.state = state

        self.adapter.set_state.side_effect = set_state
        command = ["land", self.parent.id, "merge"]
        with patch.object(gw, "fast_forward_worktree", wraps=gw.fast_forward_worktree) as integrate:
            with self.assertRaisesRegex(AgentBoxError, "tracker unavailable"):
                self.dispatch(command)
            self.assertEqual(self.parent.state, "In review")
            self.assertEqual(gw.head_sha(checkout), saved["head"])
            self.assertEqual(gw.current_branch(self.root), self.info["branch"])

            self.assertEqual(self.dispatch(command)["state"], "Done")
            integrate.assert_called_once()

        self.assertEqual(self.parent.state, "Done")
        self.assertEqual(gw.current_branch(self.root), self.info["branch"])
        self.assertEqual(gw.current_branch(checkout), "main")
        self.assertEqual(gw.head_sha(checkout), saved["head"])
        self.assertEqual(gw.worktree_changes(checkout), [])

    def test_staged_retry_reuses_a_guarded_merge_but_rejects_a_new_external_integration(self):
        """A recorded fast-forward proves the original fork only while its integration remains in place."""
        middle = gw.head_sha(self.root)
        gw.git(self.root, "commit", "--allow-empty", "-m", "reviewed head")
        head = gw.head_sha(self.root)
        saved = self.staged_pass()
        self.adapter.set_state.side_effect = AgentBoxError("tracker unavailable")
        with self.assertRaisesRegex(AgentBoxError, "tracker unavailable"):
            self.operate("merge", saved=saved)
        self.adapter.set_state.side_effect = None
        gw.git(self.root, "switch", "ab/7-parent")
        inspected = self.dispatch(["inspect", "7"])
        self.assertEqual(inspected["scope"], saved["scope"])
        self.assertFalse(inspected["review"]["required"])
        self.assertIn("ab-land", inspected["next_step"])
        self.assertEqual(self.operate("merge", saved=saved)["state"], "Done")
        self.adapter.set_state.reset_mock()

        gw.git(self.root, "switch", "ab/7-parent")
        gw.git(self.root, "update-ref", "refs/heads/main", middle, head)
        gw.git(self.root, "update-ref", "refs/heads/main", head, middle)
        with self.assertRaisesRegex(AgentBoxError, "No acceptance is recorded"):
            self.operate("merge", saved=saved)
        self.adapter.set_state.assert_not_called()

    def test_merge_fast_forwards_exact_task_head_without_push_or_github(self):
        task_head = gw.git(self.root, "rev-parse", "ab/7-parent")
        with patch("agent_box.github_workflow.gh") as github, \
             patch.object(gw, "push_parent") as push:
            result = self.operate("merge")
        self.assertEqual(gw.current_branch(self.root), "main")
        self.assertEqual(gw.head_sha(self.root), task_head)
        self.assertEqual(result["merge"]["head"], task_head)
        self.adapter.set_state.assert_called_once_with(self.parent, "Done")
        github.assert_not_called()
        push.assert_not_called()

    def test_landing_a_parent_discards_its_raw_review_streams_only_once_it_is_done(self):
        """Streams explain open review rounds; a failed Done write still needs them, a landed parent does not."""
        from agent_box import review_results
        run = review_results.stream_run(workflow.WORKFLOW_STATE, self.root, "7", "round")
        (run / "stdout").write_text("events\n")
        streams = run.parent
        other = review_results.stream_run(workflow.WORKFLOW_STATE, self.root, "9", "round")
        self.adapter.set_state.side_effect = AgentBoxError("tracker unavailable")
        with self.assertRaisesRegex(AgentBoxError, "tracker unavailable"):
            self.operate("merge")
        self.assertTrue(streams.is_dir())
        self.adapter.set_state.side_effect = None
        self.assertEqual(self.operate("merge", saved=workflow.read_evidence(self.root, self.parent))["state"], "Done")
        self.assertFalse(streams.exists())
        self.assertTrue(other.is_dir())

    def test_reservation_between_dispatch_and_acceptance_blocks_finish_and_landing(self):
        """A cached PASS cannot survive a new round before the acceptance lock is acquired."""
        self.config.workflow.review.policy = "always"
        self.saved["review"] = {"verdict": "PASS"}
        base_head = gw.local_branch_head(self.root, "main")
        for command in (["finish", "7"], ["land", "7", "merge"]):
            self.parent.state = "In progress" if command[0] == "finish" else "In review"
            workflow.save_evidence(self.root, self.parent, self.saved)
            original_lock = workflow.lock
            reserved = []

            @contextmanager
            def interleave(root, purpose, **options):
                if not reserved:
                    reserved.append(True)
                    workflow.start_review(root, BINDING, self.parent, 3,
                                            "new-round", self.saved["scope"], "managed")
                with original_lock(root, purpose, **options):
                    yield

            with self.subTest(command=command), patch.object(workflow, "lock", interleave), \
                 self.assertRaisesRegex(AgentBoxError, "PASS review"):
                self.dispatch(command)
            self.assertTrue(reserved)
            self.assertEqual(gw.local_branch_head(self.root, "main"), base_head)
            self.adapter.set_state.assert_not_called()

    def test_integrated_parent_retains_acceptance_until_landing_retries_done(self):
        """The base checkout and the task checkout must both direct recovery to the same merge."""
        accepted = self.failed_tracker_merge()
        self.assertIn("workflow land 7 merge", self.dispatch(["inspect", "7"])["next_step"])
        gw.git(self.root, "switch", self.info["branch"])
        inspected = self.dispatch(["inspect", "7"])
        self.assertEqual(inspected["scope"], accepted["scope"])
        self.assertIn("workflow land 7 merge", inspected["next_step"])
        for args in (["validate", "7", "--", "false"], ["review", "7"], ["approve", "7", "--reason", "New"]):
            with self.subTest(args=args), self.assertRaisesRegex(AgentBoxError, "workflow land 7 merge"):
                self.dispatch(args)
            self.assertEqual(workflow.read_evidence(self.root, self.parent), accepted)
        self.assertEqual(self.dispatch(["land", "7", "merge"])["state"], "Done")

    def test_late_verdict_cannot_withdraw_the_acceptance_that_already_landed(self):
        """A round left pending under a human approval may answer between the merge and a retried Done."""
        review = self.config.workflow.review
        review.policy, review.models = "always", [candidate("codex", "gpt-review", "high")]
        install_profiles(self.config)
        workflow.save_evidence(self.root, self.parent, self.saved)
        report = Path(self.temporary.name) / "report.md"
        report.write_text("Verdict: NEEDS_WORK\n\n- [HIGH] change.py:1 — Late finding.\n")
        with routing_session("codex"):
            self.dispatch(["review", "7", "--native", "--author", "claude"])
            self.dispatch(["approve", "7", "--reason", "Accepted without waiting"])
            self.adapter.set_state.side_effect = AgentBoxError("tracker unavailable")
            with self.assertRaisesRegex(AgentBoxError, "tracker unavailable"):
                self.dispatch(["land", "7", "merge"])
            self.adapter.set_state.side_effect = None
            accepted = workflow.read_evidence(self.root, self.parent)
            gw.git(self.root, "switch", self.info["branch"])
            late = self.dispatch(["review", "7", "--result", str(report), "--provider", "codex", "--model", "gpt-review",
                                  "--effort", "high"])
        self.assertEqual((late["verdict"], late["reconciliation"]["status"]), ("NEEDS_WORK", "superseded"))
        self.assertIn("workflow land 7 merge", late["reconciliation"]["reason"])
        self.assertEqual(workflow.read_evidence(self.root, self.parent), accepted)
        self.assertEqual(self.dispatch(["land", "7", "merge"])["state"], "Done")

    def test_failed_revalidation_withdraws_success_but_keeps_review(self):
        """A failing rerun on the same commit must close the gate even if a PASS is still current."""
        self.saved["review"] = {"verdict": "PASS"}
        workflow.save_evidence(self.root, self.parent, self.saved)
        with self.assertRaisesRegex(AgentBoxError, "Validation failed"):
            self.dispatch(["validate", "7", "--", "false"])
        inspected = self.dispatch(["inspect", "7"])
        self.assertIsNone(inspected["validation"])
        self.assertEqual(inspected["review"]["independent_verdict"], "PASS")
        self.assertIn("workflow validate 7", inspected["next_step"])
        with self.assertRaisesRegex(AgentBoxError, "validation"):
            self.dispatch(["land", "7", "merge"])
        self.dispatch(["validate", "7", "--", "true"])
        self.assertEqual(self.dispatch(["land", "7", "merge"])["state"], "Done")

    def test_validation_does_not_restore_pass_retired_while_checks_run(self):
        """Validation adds its result to current evidence, never its cached acceptance."""
        self.saved["review"] = {"verdict": "PASS"}
        workflow.save_evidence(self.root, self.parent, self.saved)
        original_run = workflow.subprocess.run

        def run(command, *args, **kwargs):
            if command == ["validation-fixture"]:
                workflow.start_review(self.root, BINDING, self.parent, 3,
                                        "validation-round", self.saved["scope"], "managed")
                return SimpleNamespace(returncode=0)
            return original_run(command, *args, **kwargs)

        with patch.object(workflow.subprocess, "run", run):
            result = self.dispatch(["validate", "7", "--", "validation-fixture"])
        self.assertEqual(result["validation"]["exit"], 0)
        self.assertNotIn("review", result)
        self.assertNotIn("review", workflow.read_evidence(self.root, self.parent))

    def test_the_project_command_keeps_its_own_options_after_the_separator(self):
        """An option after -- belongs to the project command; without -- it cannot be told from a workflow option."""
        commands = []
        original_run = workflow.subprocess.run

        def run(command, *args, **kwargs):
            if command[:1] == ["validation-fixture"]:
                commands.append(command)
                return SimpleNamespace(returncode=0)
            return original_run(command, *args, **kwargs)

        with patch.object(workflow.subprocess, "run", run):
            result = self.dispatch(["validate", "7", "--", "validation-fixture", "--help"])
            self.assertEqual(result["validation"]["exit"], 0)
            self.assertEqual(commands, [["validation-fixture", "--help"]])
            with self.assertRaisesRegex(AgentBoxError, r"after --: agent-box workflow validate ID -- COMMAND"):
                self.dispatch(["validate", "7", "validation-fixture", "--verbose"])
        self.assertEqual(len(commands), 1)

    def test_landing_keeps_reservation_out_until_acceptance_is_consumed(self):
        """The other ordering allows landing and rejects a concurrent new reservation."""
        from agent_box import local_workflow

        self.config.workflow.review.policy = "always"
        self.saved["review"] = {"verdict": "PASS"}
        workflow.save_evidence(self.root, self.parent, self.saved)
        original_publish = local_workflow._publish

        def publish(*args, **kwargs):
            with self.assertRaisesRegex(AgentBoxError, "Another local review-budget"):
                workflow.start_review(self.root, BINDING, self.parent, 3,
                                        "too-late", self.saved["scope"], "managed")
            return original_publish(*args, **kwargs)

        with patch.object(local_workflow, "_publish", publish):
            result = self.dispatch(["land", "7", "merge"])
        self.assertEqual(result["state"], "Done")
        self.assertEqual(workflow.read_review_budget(self.root, BINDING, self.parent, 3)["used"], 0)

    def test_a_repeated_merge_rereads_acceptance_revoked_by_a_new_round(self):
        """A reservation after dispatch retires the acceptance the merged head rests on."""

        self.config.workflow.review.policy = "always"
        self.saved["review"] = {"verdict": "PASS"}
        self.adapter.set_state.side_effect = AgentBoxError("tracker unavailable")
        with self.assertRaisesRegex(AgentBoxError, "tracker unavailable"):
            self.operate("merge")
        self.adapter.set_state.side_effect = None
        self.adapter.set_state.reset_mock()
        original_landing = workflow.landing

        def interleave(*args, **kwargs):
            workflow.start_review(self.root, BINDING, self.parent, 3,
                                    "recovery-round", workflow.scope(self.root, "main"), "managed")
            return original_landing(*args, **kwargs)

        with patch.object(workflow, "landing", interleave), \
             self.assertRaisesRegex(AgentBoxError, "No acceptance is recorded"):
            self.dispatch(["land", "7", "merge"])
        self.adapter.set_state.assert_not_called()

    def test_github_refreshes_local_acceptance_but_retains_current_head_remote_approval(self):
        """A new local round removes cached PASS without invalidating GitHub's own approval."""
        from agent_box import github_review, github_workflow as github

        self.config.workflow.merge_mode = "github"
        self.config.workflow.review.policy = "always"
        self.config.credentials.github.token = True
        self.saved["review"] = {"verdict": "PASS"}
        head = gw.head_sha(self.root)
        opened = {"number": 9, "url": "https://github.com/o/r/pull/9", "state": "OPEN",
                  "isDraft": False, "mergeable": "MERGEABLE", "mergeStateStatus": "CLEAN",
                  "headRefOid": head, "headRefName": self.info["branch"], "baseRefName": "main",
                  "statusCheckRollup": []}
        original_landing = workflow.landing

        def interleave(*args, **kwargs):
            workflow.start_review(self.root, BINDING, self.parent, 3,
                                    "github-round", self.saved["scope"], "managed")
            return original_landing(*args, **kwargs)

        for approved in (False, True):
            workflow.save_evidence(self.root, self.parent, self.saved)
            reviews = [{"user": {"login": "maintainer", "type": "User"},
                        "state": "APPROVED", "commit_id": head}] if approved else []
            with self.subTest(approved=approved), patch.object(workflow, "landing", interleave), \
                 patch.object(github_review, "paginate", return_value=reviews), \
                 patch.object(gw, "github_origin", return_value="o/r"), \
                 patch.object(github, "find_pr", return_value=9), \
                 patch.object(github, "threads", return_value=[]), \
                 patch.object(github, "view", return_value=opened), patch.object(github, "gh") as gh:
                if approved:
                    self.dispatch(["land", "7", "merge"])
                    self.assertEqual(gh.call_args.args[1:3], ("pr", "merge"))
                else:
                    with self.assertRaisesRegex(AgentBoxError, "fresh independent PASS"):
                        self.dispatch(["land", "7", "merge"])
                    gh.assert_not_called()

    def test_inspect_explains_runtime_route_and_exact_auto_boundary_without_mutation(self):
        """A two-file change must expose the real review trigger before landing."""
        (self.root / "second.py").write_text("value = 2\n")
        gw.git(self.root, "add", "second.py")
        gw.git(self.root, "commit", "-m", "second file")
        self.config.workflow.review.policy = "auto"
        self.config.workflow.review.max_files = 2
        result = self.dispatch(["inspect", "7"])
        self.assertEqual(result["configuration"]["merge_mode"], "local")
        self.assertFalse(result["configuration"]["auto_push"])
        self.assertEqual(result["review"]["files"], 2)
        self.assertIn("changed files 2 >= max_files 2", result["review"]["reasons"])
        self.assertTrue(result["review"]["required"])
        self.assertEqual(gw.current_branch(self.root), "ab/7-parent")
        self.adapter.set_state.assert_not_called()

    def approve(self, reason="User explicitly accepted this result"):
        workflow.save_evidence(self.root, self.parent, self.saved)
        return self.dispatch(["approve", "7", "--reason", reason])

    def test_local_finish_and_inspect_name_the_runnable_landing_command(self):
        """Both hints must explain how to reach landing without promising premature completion."""
        self.parent.state = "In progress"
        self.approve()
        before = self.dispatch(["inspect", "7"])["next_step"]
        self.assertIn("In review", before)
        command = before.split("agent-box workflow ", 1)[1].split()
        self.assertEqual(command, ["finish", "7"])
        finished = self.dispatch(command)
        self.assertEqual(finished["state"], "In review")
        hint = finished["next"]
        self.parent.state = "In review"
        self.assertEqual(self.dispatch(["inspect", "7"])["next_step"], hint)
        self.assertIn("ab-land skill", hint)
        command = hint.split("agent-box workflow ", 1)[1].split()
        self.assertEqual(command, ["land", "7", "inspect"])
        self.adapter.set_state.reset_mock()
        self.assertEqual(self.dispatch(command)["blockers"], [])
        self.adapter.set_state.assert_not_called()
        self.assertEqual(gw.current_branch(self.root), "ab/7-parent")

    def test_explicit_human_acceptance_lands_and_cleans_up_without_fabricating_review(self):
        """Human approval is separate evidence and retains the normal completion path."""
        self.parent.state = "In progress"
        self.config.workflow.review.policy = "always"
        self.config.workflow.cleanup_local_branches = True
        self.config.workflow.cleanup_remote_branches = True
        approval = self.approve()
        self.assertEqual(approval["human_acceptance"]["actor"], "1")
        saved = workflow.read_evidence(self.root, self.parent)
        self.assertNotIn("review", saved)
        self.dispatch(["finish", "7"])
        self.adapter.set_state.assert_called_with(self.parent, "In review")
        self.parent.state = "In review"
        with patch("agent_box.branch_cleanup.remote_task_refs", side_effect=AgentBoxError("SSH host key unavailable")):
            result = self.dispatch(["land", "7", "merge"])
        self.assertEqual(result["state"], "Done")
        self.assertEqual(result["cleanup"]["local"]["status"], "deleted")
        self.assertEqual(result["cleanup"]["remote"]["status"], "error")
        self.assertIn("SSH host key unavailable", result["cleanup"]["remote"]["reason"])
        self.assertEqual(gw.current_branch(self.root), "main")
        self.assertEqual(gw.git(self.root, "branch", "--list", "ab/7-parent"), "")

    def test_an_open_manual_check_blocks_landing_but_not_acceptance_or_review(self):
        """A check nobody can run from a container once held up the round that judges the code."""
        self.parent.state = "In progress"
        self.parent.description = "## Acceptance\n- [x] accepted\n\n## Validation\n- [ ] user checks the real payload"
        self.assertEqual(self.approve()["human_acceptance"]["actor"], "1")
        self.assertEqual(self.dispatch(["finish", "7"])["state"], "In review")
        self.parent.state = "In review"
        with self.assertRaisesRegex(AgentBoxError, "checklist remains incomplete"):
            self.dispatch(["land", "7", "merge"])

    def test_human_approval_requires_a_reason_and_validation_of_the_current_head(self):
        """A vague acceptance or an unvalidated head cannot acquire a review exception."""
        workflow.save_evidence(self.root, self.parent, self.saved)
        with self.assertRaisesRegex(AgentBoxError, "reason"):
            self.approve("   ")
        self.saved.pop("validation")
        with self.assertRaisesRegex(AgentBoxError, "validation"):
            self.approve()
        self.adapter.set_state.assert_not_called()

    def test_human_acceptance_expires_on_new_work_and_does_not_approve_another_scope(self):
        """An accepted commit does not authorize later edits, even after validation."""
        self.config.workflow.review.policy = "always"
        self.approve()
        gw.git(self.root, "commit", "--allow-empty", "-m", "new work")
        saved = workflow.evidence(self.root, self.parent, workflow.scope(self.root, "main"))
        saved["validation"] = {"exit": 0}
        workflow.save_evidence(self.root, self.parent, saved)
        with self.assertRaisesRegex(AgentBoxError, "PASS review"):
            self.dispatch(["land", "7", "merge"])
        self.adapter.set_state.assert_not_called()

    def test_human_acceptance_recovery_preserves_original_scope_after_tracker_failure(self):
        """The same approval survives base advancement and later card edits."""
        self.config.workflow.review.policy = "always"
        self.approve()
        self.adapter.set_state.side_effect = AgentBoxError("tracker unavailable")
        with self.assertRaisesRegex(AgentBoxError, "tracker unavailable"):
            self.dispatch(["land", "7", "merge"])
        self.adapter.set_state.side_effect = None
        self.adapter.set_state.reset_mock()
        result = self.dispatch(["land", "7", "merge"])
        self.assertEqual(result["state"], "Done")
        self.parent.description += "\n- [x] clarified requirement"
        self.assertEqual(self.dispatch(["land", "7", "merge"])["state"], "Done")

    def test_human_acceptance_cannot_waive_ownership_of_the_result(self):
        """Acceptance speaks for the coordinator's own result, not for work someone else holds."""
        self.parent.assignees = ["someone-else"]
        with self.assertRaisesRegex(AgentBoxError, "assigned"):
            self.approve()
        self.assertNotIn("human_acceptance", workflow.read_evidence(self.root, self.parent))

    def test_human_acceptance_replaces_the_parent_review_in_github_mode_too(self):
        """The user's explicit decision closes a looping review in either merge mode."""
        self.config.workflow.review.policy = "always"
        self.parent.state = "In progress"
        self.config.workflow.merge_mode = "github"
        workflow.save_evidence(self.root, self.parent, self.saved)
        with self.assertRaisesRegex(AgentBoxError, "PASS review"):
            self.dispatch(["finish", "7"])
        self.approve()
        self.assertEqual(self.dispatch(["finish", "7"])["state"], "In review")

    def test_offline_inspection_previews_clean_and_conflicting_divergence(self):
        """A preview explains independent changes and identifies conflicts without moving refs or writing objects."""
        for filename, expected in (("unrelated.txt", "clean"), ("change.py", "conflicts")):
            gw.git(self.root, "switch", "main")
            (self.root / filename).write_text("base work\n")
            gw.git(self.root, "add", filename)
            gw.git(self.root, "commit", "-m", f"base changes {filename}")
            gw.git(self.root, "switch", "ab/7-parent")
            before = gw.git(self.root, "for-each-ref"), (self.root / "change.py").read_bytes()
            objects = sorted((self.root / ".git/objects").rglob("*"))
            with patch.object(gw, "_query_origin", side_effect=AssertionError("local inspection queried origin")):
                result = self.operate("inspect")
                early = self.dispatch(["inspect", "7"])
            preview = result["base_change"]["preview"]
            self.assertEqual(preview["status"], expected)
            self.assertEqual(preview, early["base_change"]["preview"])
            if expected == "conflicts":
                self.assertEqual(preview["paths"], ["'change.py'"])
                self.assertIn("change.py", result["blockers"][0])
            self.assertEqual((gw.git(self.root, "for-each-ref"), (self.root / "change.py").read_bytes()), before)
            self.assertEqual(sorted((self.root / ".git/objects").rglob("*")), objects)

    def test_preview_is_unavailable_for_a_submodule_conflict(self):
        """Only the real checkout can prove the two dependency updates are compatible."""
        directory = Path(self.temporary.name) / "module-source"
        directory.mkdir()
        source = repository(directory, remote=False)
        original = gw.head_sha(source)
        gw.git(source, "commit", "--allow-empty", "-m", "first dependency bump")
        older = gw.head_sha(source)
        gw.git(source, "commit", "--allow-empty", "-m", "second dependency bump")
        newer = gw.head_sha(source)

        branch = "ab/7-parent"
        gw.git(self.root, "switch", "main")
        gw.git(self.root, "-c", "protocol.file.allow=always", "submodule", "add", source, "module")
        module = self.root / "module"
        gw.git(module, "switch", "--detach", original)
        gw.git(self.root, "add", "module")
        gw.git(self.root, "commit", "-m", "record original dependency")
        gw.git(self.root, "switch", branch)
        gw.git(self.root, "merge", "--no-edit", "main")
        gw.git(module, "switch", "--detach", older)
        gw.git(self.root, "commit", "-am", "record first dependency bump")
        gw.git(self.root, "switch", "main")
        gw.git(module, "switch", "--detach", newer)
        gw.git(self.root, "commit", "-am", "record second dependency bump")
        gw.git(self.root, "switch", branch)
        gw.git(module, "switch", "--detach", older)

        change = self.operate("inspect")["base_change"]
        self.assertEqual(change["status"], "diverged")
        self.assertEqual(change["preview"], {"status": "unavailable"})
        gw.git(self.root, "merge", "--no-edit", "main")
        self.assertEqual(gw.git(self.root, "rev-parse", "HEAD:module"), newer)

    def test_partial_clone_inspection_never_fetches_missing_diff_blobs(self):
        """Both aggregate and incremental statistics block until their promised objects are local."""
        origin = Path(self.temporary.name) / "origin.git"
        branch = "ab/7-parent"
        reviewed, fork = gw.head_sha(self.root), gw.local_branch_head(self.root, "main")
        missing = gw.git(self.root, "rev-parse", f"{reviewed}:change.py")
        (self.root / "change.py").write_text("value = 2\n")
        gw.git(self.root, "commit", "-am", "revise task work")
        head = gw.head_sha(self.root)
        gw.git(self.root, "push", "origin", branch)
        gw.git(origin, "config", "uploadpack.allowFilter", "true")
        gw.git(origin, "config", "uploadpack.allowAnySHA1InWant", "true")
        partial = Path(self.temporary.name) / "partial"
        gw.git(self.root, "clone", "--filter=blob:none", "--branch", branch, origin.as_uri(), partial)
        self.root = partial
        gw.git(partial, "branch", "main", "refs/remotes/origin/main")

        def snapshot():
            return (gw.git(partial, "show-ref"), (partial / ".git/index").read_bytes(),
                    (partial / "change.py").read_bytes(), sorted((partial / ".git/objects").rglob("*")))

        self.assertIn(f"?{missing}", gw.git(partial, "rev-list", "--objects", "--missing=print", "HEAD").splitlines())
        self.assertEqual(workflow.diff_stats(partial, "main", self.config.workflow.review), (["change.py"], 1))
        self.config.workflow.review.policy = "auto"
        self.config.workflow.review.incremental = "LOW"
        workflow.save_evidence(partial, self.parent, {"review_round": "earlier", "review_base": fork})
        record = {"round": "earlier", "status": "applied", "receipt": "earlier", "changes": [], "reason": ""}
        receipt = {"descriptor": {"task": "7", "delegation": "earlier", "head": reviewed,
                                  "binding": workflow.review_binding(BINDING), "base_head": fork,
                                  "repository": workflow_state.repository_family_key(partial),
                                  "scope": workflow.scope_fingerprint(reviewed, fork)},
                   "output": {"report": {"verdict": "PASS"}}}
        before = snapshot()
        with patch.object(workflow, "read_review_state", return_value={"used": 1, "results": [record]}), \
             patch.object(workflow.review_results, "read", return_value=(receipt, None)):
            early = self.dispatch(["inspect", "7"])
            landing = self.dispatch(["land", "7", "inspect"])
        self.assertFalse(early["acceptance"]["available"])
        for result in (early, landing):
            self.assertIsNone(result["review"]["files"])
            self.assertIsNone(result["review"]["lines"])
            self.assertIsNone(result["review"]["delta"])
            self.assertIn(f"git cat-file -t {missing}", result["review"]["reasons"][0])
        self.assertTrue(any(missing in reason for reason in landing["blockers"]))
        self.assertEqual(snapshot(), before)

        gw.git(partial, "branch", "-f", "main", reviewed)
        before = snapshot()
        for command in (["inspect", "7"], ["land", "7", "inspect"]):
            result = self.dispatch(command)
            self.assertIsNone(result["review"]["files"])
            self.assertIn(missing, result["review"]["reasons"][0])
        self.assertEqual(snapshot(), before)

        self.assertEqual(gw.git(partial, "cat-file", "-t", missing), "blob")
        self.assertEqual(workflow.diff_stats(partial, "main", self.config.workflow.review, span=f"{reviewed}..{head}"),
                         (["change.py"], 2))
        self.assertEqual(self.dispatch(["inspect", "7"])["review"]["files"], 1)

    def test_offline_inspection_keeps_unrelated_git_failures_distinct(self):
        """A broken Git read does not report a missing promised object or a zero diff."""
        run = gw._run

        def invalid_diff(args, **kwargs):
            if "--numstat" in args:
                return subprocess.CompletedProcess(args, 128, b"", b"fatal: index file corrupt\n")
            return run(args, **kwargs)

        with patch.object(gw, "_run", side_effect=invalid_diff):
            for command in (["inspect", "7"], ["land", "7", "inspect"]):
                with self.assertRaisesRegex(AgentBoxError, "index file corrupt"):
                    self.dispatch(command)

    def test_offline_status_reports_unknown_cleanliness_for_a_smudged_file(self):
        """A safe offline comparison cannot call a clean smudged worktree dirty."""
        attrs = self.root / ".gitattributes"
        attrs.write_text("change.py filter=example\n")
        gw.git(self.root, "add", ".gitattributes")
        gw.git(self.root, "commit", "-m", "configure an example filter attribute")
        gw.git(self.root, "config", "filter.example.clean", "touch .git/filter-ran && sed 's/9/1/'")
        change = self.root / "change.py"
        original = change.stat()
        change.write_text("value = 9\n")
        os.utime(change, ns=(original.st_atime_ns, original.st_mtime_ns - 2_000_000_000))
        index = (self.root / ".git/index").read_bytes()
        for command in (["inspect", "7"], ["land", "7", "inspect"]):
            with self.assertRaisesRegex(AgentBoxError, "cleanliness is unavailable offline.*change.py"):
                self.dispatch(command)
        marker = self.root / ".git/filter-ran"
        self.assertFalse(marker.exists())
        self.assertEqual((self.root / ".git/index").read_bytes(), index)

        self.assertEqual(gw.worktree_changes(self.root), [])
        self.assertTrue(marker.exists())

    def test_offline_status_checks_nested_submodules_without_running_their_filters(self):
        """A recursive status must use each worktree's filter overrides and still detect Git changes."""
        sources = []
        for name in ("nested-source", "module-source"):
            directory = Path(self.temporary.name) / name
            directory.mkdir()
            sources.append(repository(directory, remote=False))
        nested_source, module_source = sources
        for name, content in ((".gitattributes", "filtered.txt filter=example\n"),
                              ("filtered.txt", "canonical\n"), ("plain.txt", "tracked\n")):
            (nested_source / name).write_text(content)
        gw.git(nested_source, "add", ".")
        gw.git(nested_source, "commit", "-m", "nested fixture")
        gw.git(module_source, "-c", "protocol.file.allow=always", "submodule", "add", nested_source, "nested")
        gw.git(module_source, "commit", "-am", "record nested module")
        gw.git(self.root, "-c", "protocol.file.allow=always", "submodule", "add", module_source, "module")
        gw.git(self.root, "-c", "protocol.file.allow=always", "submodule", "update", "--init", "--recursive")
        gw.git(self.root, "commit", "-am", "record module")

        nested = self.root / "module/nested"
        with gw.offline_reads():
            self.assertEqual(gw.worktree_changes(self.root), [])
            (nested / "plain.txt").write_text("unstaged tracked edit\n")
            self.assertIn(" M module", gw.worktree_changes(self.root))
            (nested / "plain.txt").write_text("tracked\n")
            untracked = nested / "untracked.txt"
            untracked.touch()
            self.assertIn(" M module", gw.worktree_changes(self.root))
            untracked.unlink()
        gw.git(nested, "-c", "user.name=Test", "-c", "user.email=test@example.invalid",
               "commit", "--allow-empty", "-m", "advance nested commit")
        with gw.offline_reads():
            self.assertIn(" M module", gw.worktree_changes(self.root))

        # Configuring only the process driver catches a nested repository that
        # inherits the parent's options but has its own active filter.
        gw.git(nested, "config", "filter.example.process", "touch filter-ran")
        (nested / "filtered.txt").write_text("smudged content\n")
        with gw.offline_reads(), self.assertRaisesRegex(AgentBoxError, "cleanliness is unavailable.*module/nested/filtered.txt"):
            gw.worktree_changes(self.root)
        self.assertFalse((nested / "filter-ran").exists())

    def test_tracking_branch_cannot_supply_a_missing_local_landing_base(self):
        """Parent review needs the branch that landing will actually advance."""
        gw.git(self.root, "branch", "-D", "main")
        self.assertEqual(gw.branch_refs(self.root, "main"), ["refs/remotes/origin/main"])
        before = gw.git(self.root, "show-ref"), (self.root / "change.py").read_bytes()
        with (patch.object(gw, "_query_origin", side_effect=AssertionError("queried live origin")),
              patch.object(workflow, "review") as review):
            inspected = self.dispatch(["inspect", "7"])
            self.assertEqual(inspected["base_change"]["status"], "missing")
            self.assertFalse(inspected["acceptance"]["available"])
            self.assertIsNone(inspected["integration_target_head"])
            self.assertIn("create or restore refs/heads/main", inspected["next_step"])
            for command in (["review", "7"], ["land", "7", "inspect"]):
                with self.assertRaisesRegex(AgentBoxError, "Local base branch main is missing"):
                    self.dispatch(command)
            review.assert_not_called()
        self.assertEqual((gw.git(self.root, "show-ref"), (self.root / "change.py").read_bytes()), before)

    def test_online_discovery_requires_an_absent_recorded_default(self):
        """An init-and-fetch checkout can resolve online, while inspect needs a direct recorded default."""
        ref = "refs/remotes/origin/HEAD"
        gw.git(self.root, "symbolic-ref", "--delete", ref)
        gw._DEFAULT_BASE.clear()
        with patch.object(gw, "_query_origin", wraps=gw._query_origin) as query:
            self.config.workflow.auto_push = True
            for command in (["inspect", "7"], ["land", "7", "inspect"], ["land", "7", "merge"]):
                with self.assertRaisesRegex(AgentBoxError, "No default branch recorded"):
                    self.dispatch(command)
            query.assert_not_called()
            self.assertEqual(self.dispatch(["validate", "7", "--", "true"])["base_head"], self.saved["base_head"])
            self.assertEqual(sum(call.args[1] == "HEAD" for call in query.call_args_list), 1)
            query.reset_mock()
            gw.git(self.root, "update-ref", ref, self.saved["base_head"])
            with self.assertRaisesRegex(AgentBoxError, "Invalid refs/remotes/origin/HEAD"):
                self.dispatch(["validate", "7", "--", "true"])
            gw.git(self.root, "symbolic-ref", ref, "refs/remotes/origin/alias")
            gw.git(self.root, "symbolic-ref", "refs/remotes/origin/alias", "refs/remotes/origin/main")
            with self.assertRaisesRegex(AgentBoxError, "Invalid refs/remotes/origin/HEAD"):
                self.dispatch(["validate", "7", "--", "true"])
            query.assert_not_called()
        self.adapter.set_state.assert_not_called()

    def test_fetched_base_work_warns_while_the_local_base_still_allows_landing(self):
        """A fetched origin advance is advisory across parent preflights until local main contains it."""
        other = clone(self.temporary.name)
        gw.git(other, "commit", "--allow-empty", "-m", "independent origin work")
        known = gw.head_sha(other)
        gw.git(other, "push", "origin", "main")
        gw.git(self.root, "fetch", "origin")
        workflow.save_evidence(self.root, self.parent, self.saved)
        before = gw.git(self.root, "show-ref"), (self.root / "change.py").read_bytes()
        with patch.object(gw, "_query_origin", side_effect=AssertionError("local inspection queried origin")):
            early = self.dispatch(["inspect", "7"])
            landing = self.dispatch(["land", "7", "inspect"])
        self.assertIsNone(early["base_change"])
        self.assertTrue(early["acceptance"]["available"])
        self.assertIsNone(landing["base_change"])
        self.assertEqual(landing["blockers"], [])
        self.assertEqual((gw.git(self.root, "show-ref"), (self.root / "change.py").read_bytes()), before)
        warning, = landing["warnings"]
        for detail in (f"Last known refs/remotes/origin/main at {known[:12]}", "may be stale", "Check live origin"):
            self.assertIn(detail, warning)
        self.assertIn(warning, early["warnings"])
        with patch.object(workflow, "claim", return_value=(self.parent, False)):
            resumed = self.dispatch(["resume", "7"])
        self.assertIn(warning, resumed["warnings"])

        self.parent.state = "In progress"
        child = Task("8", "1", "Child", state="In progress", assignees=["1"], parent="7")
        self.parent.children = ["8"]
        self.adapter.get.side_effect = {"7": self.parent, "8": child}.__getitem__
        gw.git(self.root, "switch", "-c", "ab/8-child")
        gw.git(self.root, "commit", "--allow-empty", "-m", "child work")
        self.dispatch(["validate", "8", "--", "true"])
        finished = self.dispatch(["finish", "8"])
        self.assertEqual(finished["state"], "Done")
        self.assertEqual(finished["parent_base_change"]["base_head"], known)
        self.assertIn("Fetched origin/main", finished["parent_base_change"]["message"])
        self.assertIn(warning, finished["warnings"])

        gw.git(self.root, "switch", "main")
        gw.git(self.root, "merge", "--ff-only", "refs/remotes/origin/main")
        gw.git(self.root, "switch", "ab/7-parent")
        updated = self.dispatch(["inspect", "7"])
        self.assertEqual(updated["base_change"]["status"], "diverged")
        self.assertNotIn(warning, updated["warnings"])
        self.assertEqual(self.dispatch(["land", "7", "inspect"])["warnings"], [])

    def test_preview_is_unavailable_when_repository_disables_rename_detection(self):
        """The default merge can be clean even though this repository reports a modify/delete conflict."""
        gw.git(self.root, "switch", "main")
        (self.root / "original.txt").write_text("original content\n")
        gw.git(self.root, "add", "original.txt")
        gw.git(self.root, "commit", "-m", "add file")
        gw.git(self.root, "switch", "ab/7-parent")
        gw.git(self.root, "merge", "--no-edit", "main")
        (self.root / "original.txt").write_text("task edits\n")
        gw.git(self.root, "commit", "-am", "edit before rename")
        gw.git(self.root, "switch", "main")
        gw.git(self.root, "mv", "original.txt", "renamed.txt")
        gw.git(self.root, "commit", "-m", "rename file")
        gw.git(self.root, "switch", "ab/7-parent")
        self.assertEqual(self.operate("inspect")["base_change"]["preview"]["status"], "clean")
        before = gw.git(self.root, "for-each-ref"), (self.root / "original.txt").read_bytes()
        objects = sorted((self.root / ".git/objects").rglob("*"))
        for setting, value in (("diff.renames", "false"), ("merge.renameLimit", "1"),
                               ("merge.example.driver", "false"), ("merge.renames", "false")):
            with self.subTest(setting=setting):
                gw.git(self.root, "config", setting, value)
                self.assertEqual(self.operate("inspect")["base_change"]["preview"], {"status": "unavailable"})
                if setting != "merge.renames":
                    gw.git(self.root, "config", "--unset", setting)
        self.assertEqual((gw.git(self.root, "for-each-ref"), (self.root / "original.txt").read_bytes()), before)
        self.assertEqual(sorted((self.root / ".git/objects").rglob("*")), objects)
        with self.assertRaises(AgentBoxError):
            gw.git(self.root, "merge", "--no-edit", "main")
        self.assertEqual(gw.git(self.root, "diff", "--name-only", "--diff-filter=U"), "original.txt")

    def test_preview_refuses_external_attributes_and_respects_disabled_system_attributes(self):
        """Git's external attributes can change conflict resolution and must not be ignored in the preview."""
        gw.git(self.root, "switch", "main")
        (self.root / "change.py").write_text("base work\n")
        gw.git(self.root, "add", "change.py")
        gw.git(self.root, "commit", "-m", "conflicting base work")
        gw.git(self.root, "switch", "ab/7-parent")
        attributes = Path(self.temporary.name) / "external attributes"
        attributes.write_text("change.py merge=union\n")
        before = gw.git(self.root, "show-ref"), (self.root / "change.py").read_bytes()
        run = gw._run

        def system_attributes(args, **kwargs):
            if args == ["git", "var", "GIT_ATTR_SYSTEM"]:
                return subprocess.CompletedProcess(args, 0, os.fsencode(attributes) + b"\n", b"")
            return run(args, **kwargs)

        with patch.object(gw, "_run", side_effect=system_attributes), \
             patch.dict(os.environ, {"GIT_ATTR_NOSYSTEM": "0"}):
            self.assertEqual(self.operate("inspect")["base_change"]["preview"], {"status": "unavailable"})
        with patch.object(gw, "_run", side_effect=system_attributes), \
             patch.dict(os.environ, {"GIT_ATTR_NOSYSTEM": "1"}):
            self.assertEqual(self.operate("inspect")["base_change"]["preview"]["status"], "conflicts")
            gw.git(self.root, "config", "core.attributesFile", str(attributes))
            self.assertEqual(self.operate("inspect")["base_change"]["preview"], {"status": "unavailable"})
        self.assertEqual((gw.git(self.root, "show-ref"), (self.root / "change.py").read_bytes()), before)

    def test_resumed_child_checks_its_parent_and_return_checks_main(self):
        """A finished sibling changes the child's base and a later main tip belongs to the parent."""
        self.parent.state = "In progress"
        first = Task("8", "1", "First", state="In progress", assignees=["1"], parent="7")
        second = Task("9", "1", "Second", state="In progress", assignees=["1"], parent="7")
        self.parent.children = ["8", "9"]
        self.adapter.get.side_effect = {"7": self.parent, "8": first, "9": second}.__getitem__
        gw.git(self.root, "branch", "ab/9-second")
        gw.git(self.root, "switch", "-c", "ab/8-first")
        (self.root / "change.py").write_text("value = 2\n")
        gw.git(self.root, "commit", "-am", "finish first")
        self.dispatch(["validate", "8", "--", "true"])
        self.assertEqual(self.dispatch(["finish", "8"])["state"], "Done")
        first.state = "Done"
        gw.git(self.root, "switch", "main")
        gw.git(self.root, "commit", "--allow-empty", "-m", "unrelated main work")
        gw.git(self.root, "switch", "ab/9-second")
        (self.root / "change.py").write_text("value = 3\n")
        gw.git(self.root, "commit", "-am", "second work")
        with patch.object(workflow, "claim", return_value=(second, False)):
            resumed = self.dispatch(["begin", "9", "--resume"])
        self.assertTrue(any("ab/7-parent" in warning and "change.py" in warning for warning in resumed["warnings"]))
        with self.assertRaisesRegex(AgentBoxError, "ab/7-parent.*diverged"):
            self.dispatch(["review", "9"])
        with self.assertRaisesRegex(AgentBoxError, "ab/7-parent.*diverged"):
            self.dispatch(["finish", "9"])
        with self.assertRaises(AgentBoxError):
            gw.git(self.root, "merge", "--no-edit", "ab/7-parent")
        (self.root / "change.py").write_text("sibling = 2\nvalue = 3\n")
        gw.git(self.root, "add", "change.py")
        gw.git(self.root, "commit", "--no-edit")
        self.assertIsNone(self.dispatch(["inspect", "9"])["base_change"])
        self.dispatch(["validate", "9", "--", "true"])
        result = self.dispatch(["finish", "9"])
        self.assertEqual(result["parent_base_change"]["base"], "main")
        self.assertEqual(result["parent_base_change"]["preview"]["status"], "clean")
        self.assertEqual((self.root / "change.py").read_text(), "sibling = 2\nvalue = 3\n")

    def test_merge_refuses_dirty_or_diverged_work_before_switching(self):
        (self.root / "dirty").write_text("dirty")
        with self.assertRaisesRegex(AgentBoxError, "requires a clean working tree"):
            self.operate("merge")
        self.assertEqual(gw.current_branch(self.root), "ab/7-parent")
        (self.root / "dirty").unlink()
        gw.git(self.root, "switch", "main")
        gw.git(self.root, "commit", "--allow-empty", "-m", "base moved")
        gw.git(self.root, "switch", "ab/7-parent")
        with self.assertRaisesRegex(AgentBoxError, "diverged"):
            self.operate("merge")
        self.assertEqual(gw.current_branch(self.root), "ab/7-parent")

    def test_merge_rereads_ownership_dependencies_children_and_checklist(self):
        child = Task("8", "1", "Child", state="In progress", parent="7",
                     description="- [x] child\n- [ ] manual validation")
        dependency = Task("9", "1", "Dependency", state="In progress")
        self.parent.children = ["8"]
        self.parent.blockers = ["9"]
        self.parent.assignees = ["2"]
        self.parent.description = "- [ ] accepted"
        self.adapter.get.side_effect = lambda ident: {
            "7": self.parent, "8": child, "9": dependency}[ident]
        with self.assertRaisesRegex(AgentBoxError, "assigned.*subtasks.*checklist.*8 item 2.*Dependency"):
            self.operate("merge")
        self.adapter.set_state.assert_not_called()

    def test_merge_requires_local_base_validation_and_configured_review(self):
        self.config.workflow.review.policy = "always"
        with self.assertRaisesRegex(AgentBoxError, "PASS review"):
            self.operate("merge")
        with self.assertRaisesRegex(AgentBoxError, "validation"):
            self.operate("merge", saved={})
        self.config.workflow.review.policy = "off"
        gw.git(self.root, "branch", "-D", "main")
        with self.assertRaisesRegex(AgentBoxError, "Local base branch main is missing"):
            self.operate("merge")

    def test_merge_refuses_ancestry_without_acceptance_even_for_an_unchanged_branch(self):
        """Integration alone must never manufacture validation or a PASS review."""
        gw.git(self.root, "switch", "main")
        gw.git(self.root, "branch", "-f", "ab/7-parent", "main")
        self.config.workflow.review.policy = "always"
        with self.assertRaisesRegex(AgentBoxError, "No acceptance is recorded"):
            self.operate("merge", saved={})
        self.adapter.set_state.assert_not_called()
        self.assertEqual(self.parent.state, "In review")

    def test_merge_refuses_a_raw_manual_merge_without_acceptance(self):
        """Manual Git inclusion is not evidence of workflow acceptance."""
        task_head = gw.git(self.root, "rev-parse", "ab/7-parent")
        gw.git(self.root, "switch", "main")
        gw.git(self.root, "merge", "--ff-only", task_head)
        with self.assertRaisesRegex(AgentBoxError, "No acceptance is recorded"):
            self.operate("merge", saved={})
        self.adapter.set_state.assert_not_called()

    def failed_tracker_merge(self):
        self.adapter.set_state.side_effect = AgentBoxError("tracker unavailable")
        with self.assertRaisesRegex(AgentBoxError, "tracker unavailable"):
            self.operate("merge")
        self.adapter.set_state.side_effect = None
        self.adapter.set_state.reset_mock()
        return workflow.read_evidence(self.root, self.parent)

    def test_merge_rejects_a_changed_head_even_after_the_new_work_is_integrated(self):
        """A repeated merge cannot reuse acceptance of the previous task tip."""
        accepted = self.failed_tracker_merge()
        gw.git(self.root, "switch", "ab/7-parent")
        gw.git(self.root, "commit", "--allow-empty", "-m", "new work")
        for _ in range(2):
            with self.assertRaisesRegex(AgentBoxError, "(?s)Cannot merge locally.*workflow validate"):
                self.operate("merge", saved=accepted)
            gw.git(self.root, "switch", "main")
            gw.git(self.root, "merge", "--ff-only", "ab/7-parent")
        self.adapter.set_state.assert_not_called()
        self.assertEqual(self.parent.state, "In review")

    def test_merge_rejects_evidence_that_was_lost_after_the_merge(self):
        """Without acceptance recorded for it, the merged head is not completed."""
        self.failed_tracker_merge()
        with self.assertRaisesRegex(AgentBoxError, "No acceptance is recorded.*workflow validate"):
            self.operate("merge", saved={})
        self.adapter.set_state.assert_not_called()
        self.assertEqual(self.parent.state, "In review")

    def test_a_repeated_merge_reuses_the_recorded_acceptance_after_card_edits(self):
        """Links, labels, a tier or a new checked item cannot demand another review after a tracker outage."""
        accepted = self.failed_tracker_merge()
        self.parent.related.append("99")
        self.parent.labels = ["ordinary", "ab:tier:3"]
        self.parent.description += "\n- [x] clarified requirement"
        with patch.object(workflow, "execute") as review, patch.object(workflow, "scope") as scope:
            result = self.operate("merge", saved=accepted)
        self.assertEqual(result["state"], "Done")
        review.assert_not_called()
        scope.assert_not_called()

    def test_a_repeated_merge_applies_the_current_review_policy_to_the_original_diff(self):
        """After merge the base diff is empty, but auto review still covers original work."""
        self.saved["review"] = {"verdict": "SKIPPED"}
        accepted = self.failed_tracker_merge()
        for policy in ("always", "auto"):
            self.config.workflow.review.policy = policy
            self.config.workflow.review.max_files = 1
            with self.assertRaisesRegex(AgentBoxError, "PASS review"):
                self.operate("merge", saved=accepted)
        self.adapter.set_state.assert_not_called()

    def test_a_repeated_merge_accepts_a_real_review_under_always_and_auto_policies(self):
        """A saved PASS retains its scope across the base fast-forward."""
        self.config.workflow.review.policy = "always"
        self.saved["review"] = {"verdict": "PASS", "summary": "Independent review"}
        accepted = self.failed_tracker_merge()
        for policy in ("always", "auto", "off"):
            self.config.workflow.review.policy = policy
            result = self.operate("merge", saved=accepted)
            self.assertEqual(result["state"], "Done")

    def test_dispatch_preserves_premerge_acceptance_after_base_advances_further(self):
        """Recovery loads original acceptance but proves inclusion from the live base."""
        self.config.workflow.review.policy = "auto"
        self.config.workflow.sync.policy = "always"
        self.saved["review"] = {"verdict": "SKIPPED"}
        workflow.save_evidence(self.root, self.parent, self.saved)
        self.adapter.set_state.side_effect = AgentBoxError("tracker unavailable")
        with self.assertRaisesRegex(AgentBoxError, "tracker unavailable"):
            self.dispatch(["land", "7", "merge"])
        gw.git(self.root, "commit", "--allow-empty", "-m", "later base work")
        self.adapter.set_state.side_effect = None
        result = self.dispatch(["land", "7", "merge"])
        self.assertEqual(result["state"], "Done")
        self.assertEqual((result["plan_sync"]["status"], result["plan_sync"]["head"]),
                         ("REQUIRED", self.saved["head"]))

    def test_done_land_from_an_unrelated_worktree_preserves_the_after_request(self):
        """A cleanup-only retry must leave the original integration request usable from the base."""
        self.config.workflow.sync.policy = "always"
        workflow.save_evidence(self.root, self.parent, self.saved)
        request = self.dispatch(["land", "7", "merge"])["plan_sync"]
        self.assertEqual(request["head"], self.saved["head"])
        self.parent.state = "Done"
        scope = plan_sync.tracker_scope(self.root, BINDING, self.adapter)
        receipt = plan_sync.record_path(self.root, self.parent, scope)
        original = receipt.read_bytes()
        linked = Path(self.temporary.name) / "linked"
        gw.git(self.root, "worktree", "add", "--detach", str(linked), self.saved["base_head"])
        gw.git(linked, "commit", "--allow-empty", "-m", "unrelated work")
        args = workflow.parser().parse_args(["land", "7", "merge"])
        self.adapter.get.reset_mock()
        result = workflow.landing(args, linked, self.config, self.adapter, binding=BINDING)
        self.adapter.get.assert_called_once_with("7")
        self.assertEqual(result["plan_sync"], request)
        self.assertEqual(receipt.read_bytes(), original)

    def test_required_native_reconciliation_restores_the_landed_after_request(self):
        """A failed manual spawn must leave the actual landing commit available for after sync."""
        self.config.workflow.sync.policy = "always"
        self.config.workflow.sync.models = [candidate("codex", "gpt-sync", "high")]
        install_profiles(self.config)
        workflow.save_evidence(self.root, self.parent, self.saved)
        request = self.dispatch(["land", "7", "merge"])["plan_sync"]
        self.assertEqual((request["status"], request["event"], request["head"]),
                         ("REQUIRED", "after", self.saved["head"]))
        self.parent.state = "Done"
        scope = plan_sync.tracker_scope(self.root, BINDING, self.adapter)
        report = Path(self.temporary.name) / "sync-report.md"

        with routing_session("codex"):
            opened = self.dispatch(["sync", "7", "--native"])
            self.assertEqual((opened["status"], opened["event"], opened["head"]),
                             ("NATIVE", "manual", request["head"]))
            self.assertNotIn("displaced", opened)
            pending = self.dispatch(["inspect", "7"])["plan_sync"]["last_result"]
            self.assertNotIn("displaced", pending)
            report.write_text("Spawn failed before work and no tracker writes occurred.\nSync: REQUIRED\n")
            reconciled = self.dispatch(["sync", "7", "--reconcile", str(report)])
            self.assertEqual(reconciled["status"], "REQUIRED")
            self.assertEqual(self.dispatch(["inspect", "7"])["plan_sync"]["last_result"], request)
            saved = plan_sync.last_result(self.root, self.parent, scope)
            self.assertEqual(saved["reconciled_attempt"], reconciled)

            self.dispatch(["sync", "7", "--native", "--event", "after"])
            report.write_text("Sync: UNCHANGED\n")
            completed = self.dispatch(["sync", "7", "--result", str(report)])
        self.assertEqual((completed["status"], completed["event"], completed["head"]),
                         ("UNCHANGED", "after", request["head"]))
        self.assertEqual(plan_sync.last_result(self.root, self.parent, scope), completed)

    def test_done_land_recovers_a_missing_request_at_the_local_base_head(self):
        """The recorded local base covers landed work even when the retry has no validation evidence."""
        self.operate("merge")
        self.parent.state = "Done"
        gw.git(self.root, "commit", "--allow-empty", "-m", "later base work")
        base_head = gw.local_branch_head(self.root, "main")
        self.assertNotEqual(base_head, self.saved["head"])
        self.config.workflow.sync.policy = "always"
        linked = Path(self.temporary.name) / "linked"
        gw.git(self.root, "worktree", "add", "--detach", str(linked), self.saved["base_head"])
        args = workflow.parser().parse_args(["land", "7", "merge"])
        self.adapter.get.reset_mock()
        result = workflow.landing(args, linked, self.config, self.adapter, binding=BINDING)
        self.assertEqual((result["plan_sync"]["status"], result["plan_sync"]["head"]), ("REQUIRED", base_head))
        self.adapter.get.assert_called_once_with("7")

    def test_done_land_recovers_sync_at_the_validated_task_head_after_local_base_advances(self):
        """Persist the accepted source head before removing the landed parent's checkout."""
        user_checkout = self.move_parent_to_managed_worktree()
        self.config.workflow.sync.policy = "always"
        self.config.workflow.sync.models = [candidate("codex", "gpt-sync", "high")]
        install_profiles(self.config)

        def mark_done(task, state):
            task.state = state

        self.adapter.set_state.side_effect = mark_done
        with patch.object(plan_sync, "schedule", side_effect=OSError("request write interrupted")):
            with self.assertRaisesRegex(OSError, "request write interrupted"):
                workflow.landing(workflow.parser().parse_args(["land", "7", "merge"]), user_checkout,
                                 self.config, self.adapter, binding=BINDING)
        self.assertEqual(self.parent.state, "Done")
        self.assertTrue(self.root.is_dir())
        self.assertEqual(gw.head_sha(user_checkout), self.saved["head"])
        gw.git(user_checkout, "commit", "--allow-empty", "-m", "another parent's landing")
        self.assertNotEqual(gw.head_sha(user_checkout), self.saved["head"])

        result = workflow.landing(workflow.parser().parse_args(["land", "7", "merge"]), user_checkout,
                                  self.config, self.adapter, binding=BINDING)

        self.assertEqual(result["checkout"], str(self.root))
        request = result["plan_sync"]
        self.assertEqual((request["status"], request["event"], request["head"]),
                         ("REQUIRED", "after", self.saved["head"]))
        self.adapter.set_state.assert_called_once_with(self.parent, "Done")
        self.assertEqual(result["cleanup"]["worktree"]["status"], "removed")
        self.assertFalse(self.root.exists())
        self.root = user_checkout
        with routing_session("codex"):
            opened = self.dispatch(["sync", "7", "--native", "--event", "after"])
        # The removed worktree leaves the user checkout, whose later commit contains the request head.
        self.assertEqual((opened["status"], opened["head"]), ("NATIVE", gw.head_sha(user_checkout)))
        self.assertTrue(gw._is_ancestor(user_checkout, self.saved["head"], opened["head"]))

    def test_snapshot_write_failure_stops_before_git_mutation(self):
        """A tracker failure must never strand a merge without its acceptance snapshot."""
        with patch.object(workflow, "save_evidence", side_effect=OSError("disk full")):
            with self.assertRaisesRegex(OSError, "disk full"):
                self.operate("merge")
        self.assertEqual(gw.current_branch(self.root), "ab/7-parent")
        self.adapter.set_state.assert_not_called()

    def test_recorded_acceptance_must_reproduce_its_own_scope(self):
        """Acceptance names two commits; an edited pair describes a diff nobody accepted."""
        accepted = self.failed_tracker_merge()
        for key in ("head", "base_head"):
            with self.subTest(key=key):
                with self.assertRaisesRegex(AgentBoxError, "No acceptance is recorded"):
                    self.operate("merge", saved={**accepted, key: "f" * 40})
        self.adapter.set_state.assert_not_called()

    def test_acceptance_is_not_a_merge_registry_and_a_rewound_base_is_merged_again(self):
        """Acceptance survives a failed tracker write; inclusion is always read from Git."""
        original_base = gw.local_branch_head(self.root, "main")
        accepted = self.failed_tracker_merge()
        gw.git(self.root, "reset", "--hard", original_base)
        gw.git(self.root, "switch", "ab/7-parent")
        result = self.operate("merge", saved=accepted)
        self.assertEqual((result["state"], result["merge"]["head"]), ("Done", gw.head_sha(self.root)))
        self.assertEqual(gw.local_branch_head(self.root, "main"), accepted["head"])

    def test_merge_rechecks_the_branch_after_the_acceptance_checks(self):
        """Concurrent task work cannot be completed using the earlier accepted head."""
        from agent_box import local_workflow
        accepted = self.failed_tracker_merge()
        check = local_workflow.acceptance_reasons if hasattr(local_workflow, "acceptance_reasons") else None
        self.assertIsNone(check, "acceptance reasons are imported inside operate, not module state")
        original = workflow.acceptance_reasons

        def move_head(*args, **kwargs):
            reasons = original(*args, **kwargs)
            gw.git(self.root, "commit", "--allow-empty", "-m", "concurrent work")
            gw.git(self.root, "branch", "-f", "ab/7-parent", "main")
            return reasons

        with patch.object(workflow, "acceptance_reasons", side_effect=move_head):
            with self.assertRaisesRegex(AgentBoxError, "moved after acceptance was checked"):
                self.operate("merge", saved=accepted)
        self.adapter.set_state.assert_not_called()

    def test_off_policy_recovery_needs_validation_and_acceptance_of_the_absorbed_work(self):
        """Turning off review never turns off validation, and an empty diff still proves nothing."""
        self.failed_tracker_merge()
        workflow.evidence_path(self.root, self.parent).unlink()
        with self.assertRaisesRegex(AgentBoxError, "workflow validate"):
            self.dispatch(["land", "7", "merge"])
        gw.git(self.root, "switch", "ab/7-parent")
        self.dispatch(["validate", "7", "--", "true"])
        with self.assertRaisesRegex(AgentBoxError, "original work is unproven"):
            self.dispatch(["land", "7", "merge"])
        self.dispatch(["approve", "7", "--reason", "User accepted the merged implementation"])
        self.assertEqual(self.dispatch(["land", "7", "merge"])["state"], "Done")

    def test_missing_cache_can_recover_with_fresh_validation_and_independent_review(self):
        """Auto must request an actual review when the original diff has been lost."""
        self.failed_tracker_merge()
        workflow.evidence_path(self.root, self.parent).unlink()
        with self.assertRaisesRegex(AgentBoxError, "workflow validate"):
            self.dispatch(["land", "7", "merge"])
        self.config.workflow.review.models = [candidate("claude", "m", "high")]
        self.config.workflow.review.policy = "auto"
        gw.git(self.root, "switch", "ab/7-parent")
        self.dispatch(["validate", "7", "--", "true"])
        with self.assertRaisesRegex(AgentBoxError, "original work is unproven"):
            self.dispatch(["land", "7", "merge"])
        report = answer("Verdict: PASS\n\nReviewed complete implementation.\n")
        brief = Path(self.temporary.name) / "review-brief.md"
        brief.write_text("Changes/reasons: integrated implementation. Risks: recovered history. Validation: true passed; no live proof.\n")
        with patch.object(workflow, "candidates", side_effect=selected_route), \
             patch.object(workflow.shutil, "which", return_value="provider-cli"), \
             patch.object(workflow, "execute", return_value={"report": report, "route": {"provider": "claude", "model": "m", "effort": "high", "tier": 1}}) as reviewer:
            self.dispatch(["review", "7", "--brief", str(brief)])
        reviewer.assert_called_once()
        self.assertIn("review the complete implementation", reviewer.call_args.args[-1])
        result = self.dispatch(["land", "7", "merge"])
        self.assertEqual(result["state"], "Done")

    def test_tracker_failure_after_merge_is_recovered_without_merging_again(self):
        task_head = gw.git(self.root, "rev-parse", "ab/7-parent")
        self.adapter.set_state.side_effect = AgentBoxError("tracker unavailable")
        with self.assertRaisesRegex(AgentBoxError, "tracker unavailable"):
            self.operate("merge")
        self.assertEqual((gw.current_branch(self.root), gw.head_sha(self.root)),
                         ("main", task_head))
        self.adapter.set_state.side_effect = None
        result = self.operate("merge", saved=workflow.read_evidence(self.root, self.parent))
        self.assertEqual(result["merge"]["head"], task_head)

    def test_local_merge_method_preserves_fast_forward_semantics(self):
        """Spelling out merge must still land exactly the accepted commit without a merge commit."""
        result = self.operate("merge", method="merge")
        self.assertIn("fast-forward", result["warnings"][0])
        self.assertEqual(gw.local_branch_head(self.root, "main"), self.saved["head"])
        self.assertEqual(result["state"], "Done")

    def test_local_mode_rejects_pull_requests_and_squash_without_github(self):
        """Local landing is fast-forward only, and a cloud reviewer has no pull request to answer in."""
        from agent_box import local_workflow
        with patch("agent_box.github_workflow.gh") as github:
            with self.assertRaisesRegex(AgentBoxError, "local merge mode"):
                local_workflow.operate(SimpleNamespace(command="pr"), self.root, self.config,
                                       self.adapter, self.parent)
            self.config.workflow.review.github_provider = "codex"
            self.assertFalse(workflow.cloud_review(self.config, self.parent, self.parent))
            with self.assertRaisesRegex(AgentBoxError, "--method"):
                self.operate("merge", method="squash")
        github.assert_not_called()


class LocalPushTests(LandingCase):

    def remote_head(self):
        return gw.git(Path(self.temporary.name) / "origin.git", "rev-parse", "main")

    def reject_push(self):
        hook = Path(self.temporary.name) / "origin.git/hooks/pre-receive"
        hook.write_text("#!/bin/sh\nexit 1\n")
        hook.chmod(0o755)
        return hook

    def commit_local_base_work(self, checkout):
        (checkout / "change.py").write_text("value = 2\n")
        gw.git(checkout, "add", "change.py")
        gw.git(checkout, "commit", "-m", "independent local base work")
        return gw.head_sha(checkout)

    def test_other_landing_explains_divergence_and_carries_clean_acceptance(self):
        """A published sibling needs integration, but its disjoint files need no second paid review."""
        main = self.move_parent_to_managed_worktree()
        self.config.workflow.auto_push = True
        self.config.workflow.review.policy = "always"
        approval = self.dispatch(["approve", "7", "--reason", "Accepted the original change"])["human_acceptance"]
        (main / "other").write_text("independent")
        gw.git(main, "add", "other")
        gw.git(main, "commit", "-m", "other task")
        gw.git(main, "push", "origin", "main")
        before = self.dispatch(["land", "7", "inspect"])
        self.assertEqual(before["base_change"]["status"], "diverged")
        with self.assertRaises(AgentBoxError) as refused:
            self.dispatch(["land", "7", "merge"])
        for message in (" ".join(before["blockers"]), str(refused.exception),
                        self.dispatch(["inspect", "7"])["next_step"]):
            for detail in ("merge main, then run", "workflow inspect 7", "workflow validate 7 -- ", "review requirement"):
                self.assertIn(detail, message)
        gw.git(self.root, "merge", "--no-edit", "main")
        for command in (["inspect", "7"], ["land", "7", "inspect"]):
            self.assertEqual(self.dispatch(command)["review"]["carried"]["approval"], approval["scope"])
        self.dispatch(["validate", "7", "--", "true"])
        self.assertEqual(self.dispatch(["land", "7", "merge"])["state"], "Done")

    def test_retry_publishes_only_the_accepted_head_from_an_advanced_worktree_base(self):
        """A later local landing can remain unpublished while the first task retries from its checkout."""
        main = self.move_parent_to_managed_worktree()
        self.config.workflow.auto_push = True
        hook = self.reject_push()
        with self.assertRaisesRegex(AgentBoxError, "publication failed"):
            self.dispatch(["land", "7", "merge"])
        hook.unlink()
        gw.git(main, "commit", "--allow-empty", "-m", "later local landing")
        later = gw.head_sha(main)
        self.assertIn("workflow land 7 merge", self.dispatch(["inspect", "7"])["next_step"])
        self.assertEqual(self.dispatch(["land", "7", "merge"])["state"], "Done")
        self.assertEqual(self.remote_head(), self.saved["head"])
        self.assertEqual(gw.head_sha(main), later)

    def test_managed_land_publishes_the_accepted_head_with_a_diverged_user_base(self):
        """Local user commits stay in place while publication lands the original reviewed scope."""
        user_checkout = self.move_parent_to_managed_worktree()
        local = self.commit_local_base_work(user_checkout)
        self.config.workflow.auto_push = True
        self.config.workflow.review.policy = "always"
        self.saved["review"] = {"verdict": "PASS"}
        workflow.save_evidence(self.root, self.parent, self.saved)

        with patch.object(gw, "_query_origin", side_effect=AssertionError("inspection queried origin")):
            inspected = self.dispatch(["land", "7", "inspect"])
        self.assertIn("diverged", inspected["blockers"][0])
        self.assertIn("Publication alone", inspected["warnings"][-1])
        self.assertEqual(inspected["scope"], self.saved["scope"])
        self.assertEqual(inspected["base_change"]["status"], "diverged")

        result = self.dispatch(["land", "7", "merge"])

        self.assertEqual(result["state"], "Done")
        self.assertTrue(result["publication"]["pushed"])
        self.assertEqual(self.remote_head(), self.saved["head"])
        self.assertEqual(gw.current_branch(user_checkout), "main")
        self.assertEqual(gw.head_sha(user_checkout), local)
        self.assertEqual((user_checkout / "change.py").read_text(), "value = 2\n")
        self.assertEqual(gw.worktree_changes(user_checkout), [])
        self.assertEqual(gw.current_branch(self.root), self.info["branch"])
        for detail in (str(user_checkout), "diverged", "Reconcile"):
            self.assertIn(detail, result["warnings"][0])
        self.adapter.set_state.assert_called_once_with(self.parent, "Done")

    def test_managed_land_with_a_diverged_base_refuses_when_publication_is_disabled(self):
        """Local-only landing preserves the divergent base and leaves the task open."""
        user_checkout = self.move_parent_to_managed_worktree()
        local = self.commit_local_base_work(user_checkout)
        refs = gw.git(self.root, "show-ref")

        with patch.object(gw, "_query_origin", side_effect=AssertionError("local-only landing queried origin")):
            with self.assertRaisesRegex(AgentBoxError, "Cannot merge locally.*have diverged"):
                self.dispatch(["land", "7", "merge"])

        self.assertEqual(gw.git(self.root, "show-ref"), refs)
        self.assertEqual(gw.current_branch(user_checkout), "main")
        self.assertEqual(gw.head_sha(user_checkout), local)
        self.assertEqual((user_checkout / "change.py").read_text(), "value = 2\n")
        self.assertEqual(gw.current_branch(self.root), self.info["branch"])
        self.assertEqual(self.remote_head(), self.saved["base_head"])
        self.adapter.set_state.assert_not_called()

    def test_single_checkout_diverged_base_retry_completes_without_pushing_twice(self):
        """After publication a failed Done write leaves the task branch ready for an idempotent retry."""
        gw.git(self.root, "switch", "main")
        local = self.commit_local_base_work(self.root)
        gw.git(self.root, "switch", self.info["branch"])
        self.config.workflow.auto_push = True
        workflow.save_evidence(self.root, self.parent, self.saved)
        self.adapter.set_state.side_effect = AgentBoxError("tracker unavailable")

        with self.assertRaisesRegex(AgentBoxError, "tracker unavailable"):
            self.dispatch(["land", "7", "merge"])

        self.assertEqual(self.remote_head(), self.saved["head"])
        self.assertEqual(gw.current_branch(self.root), self.info["branch"])
        self.adapter.set_state.reset_mock(side_effect=True)

        with patch.object(gw, "git", wraps=gw.git) as git:
            result = self.dispatch(["land", "7", "merge"])

        self.assertFalse(any("push" in call.args[1:] for call in git.call_args_list))
        self.assertEqual(result["state"], "Done")
        self.assertFalse(result["publication"]["pushed"])
        self.assertEqual(gw.local_branch_head(self.root, "main"), local)
        self.assertEqual(gw.current_branch(self.root), self.info["branch"])
        self.assertEqual(self.remote_head(), self.saved["head"])
        self.assertIn("diverged", result["warnings"][0])
        self.assertRegex(result["warnings"][0], "git fetch origin.*Reconcile the local base")
        self.adapter.set_state.assert_called_once_with(self.parent, "Done")

        self.parent.state = "Done"
        self.config.workflow.sync.policy = "always"
        recovered = self.dispatch(["land", "7", "merge"])["plan_sync"]
        self.assertEqual((recovered["status"], recovered["head"]), ("REQUIRED", self.saved["head"]))

    def test_diverged_base_publication_refuses_origin_advanced_past_the_reviewed_fork(self):
        """An origin advance can change reviewed scope even if the accepted head includes it."""
        self.config.workflow.auto_push = True
        middle = self.saved["head"]
        gw.git(self.root, "commit", "--allow-empty", "-m", "complete reviewed work")
        self.saved = {**workflow.evidence(self.root, self.parent, workflow.scope(self.root, "main"), "main"),
                      "validation": {"exit": 0}}
        gw.git(self.root, "push", "origin", f"{middle}:refs/heads/main")

        gw.git(self.root, "switch", "main")
        local = self.commit_local_base_work(self.root)
        gw.git(self.root, "switch", self.info["branch"])

        with self.assertRaisesRegex(AgentBoxError, "Origin's base differs from the reviewed fork"):
            self.operate("merge")

        self.assertEqual(self.remote_head(), middle)
        self.assertEqual(gw.local_branch_head(self.root, "main"), local)
        self.assertEqual(gw.current_branch(self.root), self.info["branch"])
        self.adapter.set_state.assert_not_called()

    def test_diverged_base_publication_refuses_a_changed_task_head(self):
        """Keeping origin at the recorded fork does not extend validation to new task commits."""
        user_checkout = self.move_parent_to_managed_worktree()
        local = self.commit_local_base_work(user_checkout)
        self.config.workflow.auto_push = True
        gw.git(self.root, "commit", "--allow-empty", "-m", "new work after acceptance")

        with self.assertRaisesRegex(AgentBoxError, "validation for this head is missing"):
            self.dispatch(["land", "7", "merge"])

        self.assertEqual(self.remote_head(), self.saved["base_head"])
        self.assertEqual(gw.head_sha(user_checkout), local)
        self.adapter.set_state.assert_not_called()

    def test_managed_land_fast_forwards_and_publishes_with_unrelated_untracked_files(self):
        """The base receives the accepted tree and retains private notes outside the changed paths."""
        user_checkout = self.move_parent_to_managed_worktree()
        note = user_checkout / "user-notes.txt"
        note.write_text("private notes\n")
        self.config.workflow.auto_push = True
        self.config.workflow.cleanup_local_branches = True

        result = self.dispatch(["land", "7", "merge"])

        self.assertEqual(result["state"], "Done")
        self.assertEqual(result["publication"]["status"], "published")
        self.assertEqual(result["cleanup"]["worktree"]["status"], "removed")
        self.assertEqual(result["cleanup"]["local"]["status"], "deleted")
        self.assertEqual(gw.current_branch(user_checkout), "main")
        self.assertEqual(gw.head_sha(user_checkout), self.saved["head"])
        self.assertEqual((user_checkout / "change.py").read_text(), "value = 1\n")
        self.assertEqual(note.read_text(), "private notes\n")
        self.assertEqual(gw.worktree_changes(user_checkout), ["?? user-notes.txt"])
        self.assertNotIn("warnings", result)
        self.assertEqual(gw.remote_branch_head(user_checkout, "main"), self.saved["head"])
        self.assertIsNone(gw.local_branch_head(user_checkout, self.info["branch"], required=False))
        self.assertFalse(self.root.exists())
        self.adapter.set_state.assert_called_once_with(self.parent, "Done")

    def test_managed_land_names_an_unreachable_base_checkout_for_retry(self):
        """A registered base whose files are unavailable cannot be advanced with a ref update."""
        user_checkout = self.move_parent_to_managed_worktree()
        gw.git(user_checkout, "switch", "-c", "unrelated")
        base_checkout = Path(self.temporary.name) / "user base"
        gw.git(user_checkout, "worktree", "add", base_checkout, "main")
        hidden = base_checkout.rename(base_checkout.with_name("hidden base"))

        self.assertEqual(gw.task_worktree("main", *gw.worktree_inventory(self.root)), (base_checkout, "user-owned"))
        with self.assertRaisesRegex(AgentBoxError, "Retry from the host or a session that can access") as blocked:
            self.dispatch(["land", "7", "merge"])
        self.assertIn(str(base_checkout), str(blocked.exception))
        self.assertEqual(gw.local_branch_head(self.root, "main"), self.saved["base_head"])
        self.adapter.set_state.assert_not_called()

        hidden.rename(base_checkout)
        self.assertEqual(self.dispatch(["land", "7", "merge"])["state"], "Done")
        self.assertEqual(gw.head_sha(base_checkout), self.saved["head"])

    def test_managed_land_updates_an_unoccupied_base_without_touching_the_user_checkout(self):
        """An unoccupied base can advance even when the user's unrelated branch has edits."""
        user_checkout = self.move_parent_to_managed_worktree()
        gw.git(user_checkout, "switch", "-c", "unrelated")
        note = user_checkout / "note.txt"
        note.write_text("user edit\n")
        self.config.workflow.worktrees = False

        result = self.dispatch(["land", "7", "merge"])

        self.assertEqual(result["state"], "Done")
        self.assertEqual(gw.local_branch_head(user_checkout, "main"), self.saved["head"])
        self.assertEqual(result["cleanup"]["worktree"]["status"], "removed")
        self.assertFalse(self.root.exists())
        self.assertEqual(gw.current_branch(user_checkout), "unrelated")
        self.assertEqual(gw.head_sha(user_checkout), self.saved["base_head"])
        self.assertEqual(note.read_text(), "user edit\n")
        self.assertEqual(gw.remote_branch_head(user_checkout, "main"), self.saved["base_head"])

    def test_managed_land_publishes_with_a_dirty_user_base_and_reports_it_behind(self):
        """A publish-only landing preserves a dirty checkout, including an obstructing untracked file."""
        user_checkout = self.move_parent_to_managed_worktree()
        obstructing = user_checkout / "change.py"
        obstructing.write_text("user edit\n")
        self.config.workflow.auto_push = True
        self.config.workflow.cleanup_local_branches = True
        self.adapter.set_state.side_effect = AgentBoxError("tracker unavailable")
        with self.assertRaisesRegex(AgentBoxError, "tracker unavailable"):
            self.dispatch(["land", "7", "merge"])
        self.adapter.set_state.side_effect = None

        with patch.object(gw, "git", wraps=gw.git) as git:
            result = self.dispatch(["land", "7", "merge"])

        self.assertFalse(any("push" in call.args[1:] for call in git.call_args_list))
        self.assertEqual(result["state"], "Done")
        self.assertEqual(result["publication"]["status"], "published")
        self.assertFalse(result["publication"]["pushed"])
        self.assertIn("is behind the published head", result["warnings"][0])
        self.assertIn(str(user_checkout), result["warnings"][0])
        self.assertIn("Reconcile the local base", result["cleanup"]["worktree"]["reason"])
        self.assertEqual(self.remote_head(), self.saved["head"])
        self.assertEqual(gw.current_branch(user_checkout), "main")
        self.assertEqual(gw.head_sha(user_checkout), self.saved["base_head"])
        self.assertEqual(obstructing.read_text(), "user edit\n")
        self.assertEqual(gw.current_branch(self.root), self.info["branch"])
        # The recovery command keeps the guarded merge's protection for ignored user files.
        self.assertIn(f"merge --ff-only --no-overwrite-ignore {self.saved['head']}", result["warnings"][0])
        self.assertIn("workflow land 7 cleanup", result["warnings"][0])

        # A missing after request must use the landed task's commit, even while main still lags.
        self.parent.state = "Done"
        self.config.workflow.sync.policy = "always"
        recovered = self.dispatch(["land", "7", "merge"])["plan_sync"]
        self.assertEqual((recovered["status"], recovered["head"]), ("REQUIRED", self.saved["head"]))

    def test_publish_only_landing_retry_completes_after_origin_advances(self):
        """A later origin tip proves publication even while a dirty local base still lags."""
        user_checkout = self.move_parent_to_managed_worktree()
        dirty_file = user_checkout / "change.py"
        dirty_file.write_text("user edit\n")
        self.config.workflow.auto_push = True
        self.adapter.set_state.side_effect = AgentBoxError("tracker unavailable")
        with self.assertRaisesRegex(AgentBoxError, "tracker unavailable"):
            self.dispatch(["land", "7", "merge"])
        accepted = self.saved["head"]
        self.assertEqual(self.remote_head(), accepted)
        self.assertEqual(gw.head_sha(user_checkout), self.saved["base_head"])

        later_checkout = Path(self.temporary.name) / "later-parent"
        gw.git(self.root, "worktree", "add", "-b", "ab/8-later", later_checkout, accepted)
        gw.git(later_checkout, "commit", "--allow-empty", "-m", "later parent work")
        later = gw.head_sha(later_checkout)
        gw.git(later_checkout, "push", "origin", "HEAD:refs/heads/main")
        refs = gw.git(self.root, "show-ref")
        self.adapter.set_state.reset_mock(side_effect=True)

        with patch.object(gw, "push_local_base", wraps=gw.push_local_base) as push:
            result = self.dispatch(["land", "7", "merge"])

        push.assert_not_called()
        self.adapter.set_state.assert_called_once_with(self.parent, "Done")
        self.assertEqual((result["state"], result["integrated_head"]), ("Done", accepted))
        self.assertEqual(result["publication"], {
            "status": "published", "pushed": False, "head": later,
            "tracking": {"status": "updated", "ref": "refs/remotes/origin/main", "head": later},
        })
        self.assertIn(f"Local base main at {user_checkout} is behind", result["warnings"][0])
        self.assertEqual(gw.git(self.root, "show-ref"), refs)
        self.assertEqual(self.remote_head(), later)
        self.assertEqual(gw.current_branch(user_checkout), "main")
        self.assertEqual(gw.current_branch(self.root), self.info["branch"])
        self.assertEqual(dirty_file.read_text(), "user edit\n")

    def test_managed_land_with_colliding_untracked_file_names_it_and_preserves_it(self):
        """Git reports the obstructing path and leaves the base and task retryable."""
        user_checkout = self.move_parent_to_managed_worktree()
        note = user_checkout / "change.py"
        note.write_text("user edit\n")
        with self.assertRaisesRegex(AgentBoxError, "Cannot fast-forward main.*untracked") as blocked:
            self.dispatch(["land", "7", "merge"])
        self.assertIn(str(user_checkout), str(blocked.exception))
        self.assertIn("change.py", str(blocked.exception))
        self.assertEqual(gw.current_branch(user_checkout), "main")
        self.assertEqual(gw.head_sha(user_checkout), self.saved["base_head"])
        self.assertEqual(gw.current_branch(self.root), self.info["branch"])
        self.assertEqual(note.read_text(), "user edit\n")
        self.assertEqual(self.remote_head(), self.saved["base_head"])
        self.adapter.set_state.assert_not_called()

    def test_managed_land_rejects_a_base_advanced_after_acceptance(self):
        """An intermediate destination commit changes the scope even if Git could still fast-forward."""
        from agent_box import local_workflow

        user_checkout = self.move_parent_to_managed_worktree()
        self.config.workflow.auto_push = True
        middle = self.saved["head"]
        gw.git(self.root, "commit", "--allow-empty", "-m", "head reviewed on the original base")
        accepted = workflow.evidence(self.root, self.parent, workflow.scope(self.root, "main"), "main")
        accepted["validation"] = {"exit": 0}
        workflow.save_evidence(self.root, self.parent, accepted)
        constraints = local_workflow._constraints

        def advance_base(root, task):
            result = constraints(root, task)
            gw.git(user_checkout, "merge", "--ff-only", middle)
            return result

        with patch.object(local_workflow, "_constraints", side_effect=advance_base):
            with self.assertRaisesRegex(AgentBoxError, "changed or cannot fast-forward from the accepted base"):
                self.dispatch(["land", "7", "merge"])
        self.assertEqual(gw.head_sha(user_checkout), middle)
        self.assertEqual(self.remote_head(), self.saved["base_head"])
        self.adapter.set_state.assert_not_called()
        with self.assertRaisesRegex(AgentBoxError, "validation for this head is missing"):
            self.dispatch(["land", "7", "merge"])

    def test_managed_land_retries_after_failed_publication_and_done_without_reintegrating(self):
        """The in-place reflog recovers staged acceptance across both interruptions."""
        user_checkout = self.move_parent_to_managed_worktree()
        self.config.workflow.auto_push = True
        review = self.config.workflow.review
        review.policy, review.final_review = "always", True
        review.final_reviewer = candidate("codex", "final-model", "high")
        review.models = [review.final_reviewer]
        self.saved["review"] = {"verdict": "PASS", "route": review.final_reviewer}
        workflow.save_evidence(self.root, self.parent, self.saved)
        hook = self.reject_push()

        with patch.object(gw, "fast_forward_worktree", wraps=gw.fast_forward_worktree) as integrate:
            with self.assertRaisesRegex(AgentBoxError, "base publication failed"):
                self.dispatch(["land", "7", "merge"])
            self.adapter.set_state.assert_not_called()
            self.assertEqual(gw.head_sha(user_checkout), self.saved["head"])
            self.assertEqual(self.remote_head(), self.saved["base_head"])
            hook.unlink()

            self.adapter.set_state.side_effect = AgentBoxError("tracker unavailable")
            with self.assertRaisesRegex(AgentBoxError, "tracker unavailable"):
                self.dispatch(["land", "7", "merge"])
            self.assertEqual(self.remote_head(), self.saved["head"])

            self.adapter.set_state.side_effect = None
            with patch.object(gw, "git", wraps=gw.git) as git:
                result = self.dispatch(["land", "7", "merge"])
            self.assertFalse(any("push" in call.args[1:] for call in git.call_args_list))
            integrate.assert_called_once()

        self.assertEqual((result["state"], result["integrated_head"]), ("Done", self.saved["head"]))
        self.assertEqual(result["cleanup"]["worktree"]["status"], "removed")
        self.assertFalse(self.root.exists())
        self.assertEqual(gw.current_branch(user_checkout), "main")

    def test_retry_completes_after_another_parent_landed_on_top(self):
        """Origin already holds the accepted head inside the later landing, so the retry must finish without a push."""
        self.config.workflow.auto_push = True
        self.adapter.set_state.side_effect = AgentBoxError("tracker unavailable")
        with self.assertRaisesRegex(AgentBoxError, "tracker unavailable"):
            self.operate("merge")
        accepted = self.remote_head()
        gw.git(self.root, "commit", "--allow-empty", "-m", "another parent")
        gw.git(self.root, "push", "origin", "main")
        later = gw.head_sha(self.root)
        self.adapter.set_state.side_effect = None
        with patch.object(gw, "push_local_base") as push:
            result = self.operate("merge", saved=workflow.read_evidence(self.root, self.parent))
        push.assert_not_called()
        self.assertEqual((result["state"], result["integrated_head"]), ("Done", accepted))
        self.assertEqual(result["publication"], {
            "status": "published", "pushed": False, "head": later,
            "tracking": {"status": "updated", "ref": "refs/remotes/origin/main", "head": later},
        })

    def test_retry_repairs_stale_tracking_after_origin_already_has_the_accepted_head(self):
        """A push interrupted before its local tracking update can finish without pushing twice."""
        self.config.workflow.auto_push = True
        accepted = self.saved["head"]
        ref = "refs/remotes/origin/main"
        old = gw.git(self.root, "rev-parse", ref)
        with patch.object(gw, "_sync_tracking", side_effect=AgentBoxError("interrupted before tracking update")):
            with self.assertRaisesRegex(AgentBoxError, "interrupted before tracking update"):
                self.operate("merge")
        self.adapter.set_state.assert_not_called()
        self.assertEqual(self.remote_head(), accepted)
        self.assertEqual(gw.git(self.root, "rev-parse", ref), old)
        self.assertNotEqual(old, accepted)

        with patch.object(gw, "git", wraps=gw.git) as git:
            result = self.dispatch(["land", self.parent.id, "merge"])

        self.assertFalse(any("push" in call.args[1:] for call in git.call_args_list))
        self.assertEqual(result["state"], "Done")
        self.assertEqual(result["publication"], {
            "status": "published", "pushed": False, "head": accepted,
            "tracking": {"status": "updated", "ref": ref, "head": accepted},
        })
        self.assertEqual(gw.git(self.root, "rev-parse", ref), accepted)
        self.adapter.set_state.assert_called_once_with(self.parent, "Done")

    def test_retry_completes_when_origin_holds_exactly_the_accepted_head(self):
        """An already published parent can finish while a later landing remains local."""
        user_checkout = self.move_parent_to_managed_worktree()
        self.config.workflow.auto_push = True
        self.adapter.set_state.side_effect = AgentBoxError("tracker unavailable")
        with self.assertRaisesRegex(AgentBoxError, "tracker unavailable"):
            self.dispatch(["land", "7", "merge"])
        accepted = self.saved["head"]
        self.assertEqual(self.remote_head(), accepted)
        gw.git(user_checkout, "commit", "--allow-empty", "-m", "another parent, not yet published")
        self.assertNotEqual(gw.head_sha(user_checkout), accepted)
        refs = gw.git(self.root, "show-ref")
        self.adapter.set_state.reset_mock(side_effect=True)

        with patch.object(gw, "push_local_base", wraps=gw.push_local_base) as push:
            result = self.dispatch(["land", "7", "merge"])

        push.assert_not_called()
        self.adapter.set_state.assert_called_once_with(self.parent, "Done")
        self.assertEqual((result["state"], result["integrated_head"]), ("Done", accepted))
        self.assertEqual(result["publication"], {
            "status": "published", "pushed": False, "head": accepted,
            "tracking": {"status": "updated", "ref": "refs/remotes/origin/main", "head": accepted},
        })
        self.assertNotIn("warnings", result)
        self.assertEqual(gw.git(user_checkout, "show-ref"), refs)
        self.assertEqual(gw.remote_branch_head(user_checkout, "main"), accepted)

    def test_enabled_publishes_exact_base_without_task_tags_or_github(self):
        """Local transport needs no GitHub integration and publishes only accepted main."""
        self.config.workflow.auto_push = True
        gw.git(self.root, "tag", "-a", "private-tag", "-m", "private")
        gw.git(self.root, "config", "push.followTags", "true")
        gw.git(self.root, "config", "push.recurseSubmodules", "on-demand")
        gw.git(self.root, "config", "remote.origin.mirror", "true")
        gw.git(self.root, "config", "remote.origin.push", "refs/heads/*:refs/heads/*")
        with patch("agent_box.github_workflow.gh") as github:
            result = self.operate("merge")
        self.assertEqual(result["publication"]["status"], "published")
        self.assertEqual(self.remote_head(), gw.head_sha(self.root))
        self.assertEqual(gw.git(self.root, "rev-parse", "refs/remotes/origin/main"), self.remote_head())
        self.assertEqual(result["publication"]["tracking"]["status"], "updated")
        refs = gw.git(Path(self.temporary.name) / "origin.git", "for-each-ref", "--format=%(refname)")
        self.assertEqual(refs, "refs/heads/main")
        github.assert_not_called()

    def test_staged_publication_refuses_changes_hidden_by_an_unpublished_local_base(self):
        """An unpublished commit outside the validated scope must block before local integration."""
        older = self.remote_head()
        local_base = gw.head_sha(self.root)
        gw.git(self.root, "branch", "-f", "main", local_base)
        (self.root / "later.py").write_text("value = 2\n")
        gw.git(self.root, "add", "later.py")
        gw.git(self.root, "commit", "-m", "one file above a local-only change")
        head = gw.head_sha(self.root)
        self.config.workflow.auto_push = True
        review = self.config.workflow.review
        final = candidate("codex", "final-model", "high")
        review.policy, review.max_files, review.final_review = "auto", 2, True
        review.models, review.final_reviewer = [final], final.copy()
        saved = workflow.evidence(self.root, self.parent, workflow.scope(self.root, "main"), "main")
        saved["validation"] = {"exit": 0}
        self.assertEqual(len(workflow.diff_stats(self.root, "main", review)[0]), 1)
        self.assertEqual(len(workflow.diff_stats(self.root, None, review, span=f"{older}..{head}")[0]), 2)
        with self.assertRaisesRegex(AgentBoxError, "Origin's base differs from the reviewed fork"):
            self.operate("merge", saved=saved)
        self.assertEqual(self.remote_head(), older)
        self.assertEqual(gw.local_branch_head(self.root, "main"), local_base)
        self.assertEqual(gw.current_branch(self.root), "ab/7-parent")
        self.adapter.set_state.assert_not_called()

        gw.git(self.root, "push", "origin", f"{local_base}:refs/heads/main")
        result = self.operate("merge", saved=saved)
        self.assertEqual(result["publication"]["status"], "published")
        self.assertEqual(self.remote_head(), head)

    def test_staged_publication_pins_the_remote_ref_after_the_preflight_read(self):
        """An intermediate ancestor appearing before Git advertises origin still changes the scope."""
        origin = Path(self.temporary.name) / "origin.git"
        older, middle = self.remote_head(), gw.head_sha(self.root)
        gw.git(self.root, "push", "origin", f"{middle}:refs/heads/competing-work")
        gw.git(self.root, "commit", "--allow-empty", "-m", "exact reviewed head")
        self.config.workflow.auto_push = True
        review = self.config.workflow.review
        final = candidate("codex", "final-model", "high")
        review.policy, review.final_review = "always", True
        review.models, review.final_reviewer = [final], final.copy()
        saved = workflow.evidence(self.root, self.parent, workflow.scope(self.root, "main"), "main")
        saved.update(validation={"exit": 0}, review={"verdict": "PASS", "route": final})
        run = gw.git

        def advance_before_push(root, *args, **kwargs):
            if "push" in args:
                run(origin, "update-ref", "refs/heads/main", middle, older)
            return run(root, *args, **kwargs)

        with patch.object(gw, "git", side_effect=advance_before_push), \
             self.assertRaisesRegex(AgentBoxError, "base publication failed"):
            self.operate("merge", saved=saved)
        self.assertEqual(self.remote_head(), middle)
        self.adapter.set_state.assert_not_called()

    def test_fetch_mapping_and_rewrites_select_only_corresponding_tracking_ref(self):
        """A custom fetch mapping, including URL rewrites, is the tracking authority."""
        self.config.workflow.auto_push = True
        origin = str(Path(self.temporary.name) / "origin.git")
        before = gw.git(self.root, "rev-parse", "refs/remotes/origin/main")
        gw.git(self.root, "config", "remote.origin.url", "tracking-test:repo")
        gw.git(self.root, "config", f"url.{origin}.insteadOf", "tracking-test:repo")
        gw.git(self.root, "config", "remote.origin.fetch", "+refs/heads/*:refs/remotes/custom/*")
        result = self.operate("merge")
        self.assertEqual(result["publication"]["tracking"]["ref"], "refs/remotes/custom/main")
        self.assertEqual(gw.git(self.root, "rev-parse", "refs/remotes/custom/main"), self.remote_head())
        self.assertEqual(gw.git(self.root, "rev-parse", "refs/remotes/origin/main"), before)

    def test_user_chosen_final_pass_unblocks_local_merge(self):
        """A PASS recorded for a final round the user chose satisfies local final-stage landing without changing config."""
        review = self.config.workflow.review
        final = candidate("codex", "final-model", "high")
        other = candidate("claude", "chosen-model", "high")
        review.policy, review.final_review = "always", True
        review.models, review.final_reviewer = [other, final], final.copy()
        saved = workflow.evidence(self.root, self.parent, workflow.scope(self.root, "main"), "main")
        saved.update(validation={"exit": 0},
                     review={"verdict": "PASS", "route": other, "chosen_by_user": True, "final_choice": True})
        result = self.operate("merge", saved=saved)
        self.assertEqual(result["state"], "Done")
        self.assertEqual(review.final_reviewer, final)

    def test_distinct_fetch_destination_does_not_receive_published_sha(self):
        """Push-only URL rewriting must not claim the fetch repository was updated."""
        self.config.workflow.auto_push = True
        before = gw.git(self.root, "rev-parse", "refs/remotes/origin/main")
        origin = str(Path(self.temporary.name) / "origin.git")
        gw.git(self.root, "config", "remote.origin.url", "push-only:repo")
        gw.git(self.root, "config", f"url.{origin}.pushInsteadOf", "push-only:repo")
        result = self.operate("merge")
        self.assertEqual(result["publication"]["status"], "published")
        self.assertEqual(result["publication"]["tracking"]["status"], "skipped")
        self.assertIn("destinations", result["publication"]["tracking"]["reason"])
        self.assertEqual(gw.git(self.root, "rev-parse", "refs/remotes/origin/main"), before)
        self.assertEqual(self.remote_head(), gw.head_sha(self.root))

    def test_excluded_ambiguous_and_local_fetch_mappings_are_skipped(self):
        """Negative, ambiguous and non-tracking mappings cannot widen local writes."""
        self.config.workflow.auto_push = True
        for spec in ("^refs/heads/main", "+refs/heads/main:refs/remotes/other/main",
                     "+refs/heads/main:refs/heads/unrelated"):
            with self.subTest(spec=spec):
                gw.git(self.root, "config", "--add", "remote.origin.fetch", spec)
                head = gw.head_sha(self.root)
                gw.git(self.root, "switch", "main")
                gw.git(self.root, "merge", "--ff-only", head)
                before = gw.git(self.root, "for-each-ref")
                result = gw.push_local_base(self.root, "main", head)
                self.assertEqual(result["tracking"]["status"], "skipped")
                self.assertEqual(gw.git(self.root, "for-each-ref"), before)
                gw.git(self.root, "config", "--unset-all", "remote.origin.fetch")
                gw.git(self.root, "config", "remote.origin.fetch", "+refs/heads/*:refs/remotes/origin/*")

    def test_concurrent_tracking_change_survives_successful_publication(self):
        """A concurrent fetch wins over the pre-push snapshot, even after push succeeds."""
        self.config.workflow.auto_push = True
        original = gw._sync_tracking
        old = gw.git(self.root, "rev-parse", "refs/remotes/origin/main")
        gw.git(self.root, "commit", "--allow-empty", "-m", "later task work")
        concurrent = gw.head_sha(self.root)
        gw.git(self.root, "reset", "--soft", "HEAD~1")

        def race(root, base, url, head, snapshot):
            gw.git(root, "update-ref", "refs/remotes/origin/main", concurrent, old)
            return original(root, base, url, head, snapshot)

        with patch.object(gw, "_sync_tracking", side_effect=race):
            result = self.operate("merge")
        self.assertEqual(result["publication"]["status"], "published")
        self.assertEqual(result["publication"]["tracking"]["status"], "failed")
        self.assertEqual(gw.git(self.root, "rev-parse", "refs/remotes/origin/main"), concurrent)
        self.adapter.set_state.assert_called_once()

    def test_symbolic_replacement_during_publication_is_preserved(self):
        """OID CAS must not replace a new symref whose target still has the old OID."""
        self.config.workflow.auto_push = True
        original = gw._update_direct_ref
        gw.git(self.root, "branch", "unrelated", "main")
        before = gw.local_branch_head(self.root, "unrelated")

        def race(root, target, head, old, **kwargs):
            if target == "refs/remotes/origin/main":
                gw.git(root, "symbolic-ref", target, "refs/heads/unrelated")
            return original(root, target, head, old, **kwargs)

        with patch.object(gw, "_update_direct_ref", side_effect=race):
            result = self.operate("merge")
        self.assertEqual(result["publication"]["tracking"]["status"], "failed")
        self.assertEqual(gw.git(self.root, "symbolic-ref", "refs/remotes/origin/main"), "refs/heads/unrelated")
        self.assertEqual(gw.local_branch_head(self.root, "unrelated"), before)
        self.assertFalse((self.root / ".git/refs/remotes/origin/main.lock").exists())
        self.assertEqual(self.remote_head(), gw.head_sha(self.root))

    def test_fetch_configuration_change_during_publication_skips_local_write(self):
        """A new fetch mapping cannot inherit proof bound to the previous mapping."""
        self.config.workflow.auto_push = True
        original = gw._sync_tracking
        before = gw.git(self.root, "rev-parse", "refs/remotes/origin/main")

        def race(root, base, url, head, snapshot):
            gw.git(root, "config", "remote.origin.fetch", "+refs/heads/main:refs/remotes/new/main")
            return original(root, base, url, head, snapshot)

        with patch.object(gw, "_sync_tracking", side_effect=race):
            result = self.operate("merge")
        self.assertEqual(result["publication"]["tracking"]["status"], "failed")
        self.assertEqual(gw.git(self.root, "rev-parse", "refs/remotes/origin/main"), before)
        self.assertEqual(gw.git(self.root, "for-each-ref", "refs/remotes/new"), "")

    def test_fetch_mapping_shared_with_other_source_is_ambiguous(self):
        """One destination shared by different source branches has no unique identity."""
        self.config.workflow.auto_push = True
        gw.git(self.root, "config", "--add", "remote.origin.fetch", "+refs/heads/other:refs/remotes/origin/main")
        before = gw.git(self.root, "rev-parse", "refs/remotes/origin/main")
        result = self.operate("merge")
        self.assertEqual(result["publication"]["tracking"]["status"], "skipped")
        self.assertIn("another branch", result["publication"]["tracking"]["reason"])
        self.assertEqual(gw.git(self.root, "rev-parse", "refs/remotes/origin/main"), before)

    def test_symbolic_tracking_ref_does_not_mutate_its_target(self):
        """Landing requires a direct recorded default and publication preserves symbolic tracking refs."""
        self.config.workflow.auto_push = True
        gw.git(self.root, "branch", "unrelated", "main")
        before = gw.local_branch_head(self.root, "unrelated")
        tracking_ref = "refs/remotes/origin/main"
        gw.git(self.root, "symbolic-ref", tracking_ref, "refs/heads/unrelated")
        ref_format = "--format=%(refname) %(objectname) %(symref)"
        local_refs = gw.git(self.root, "for-each-ref", ref_format)
        remote_head = self.remote_head()
        with self.assertRaisesRegex(AgentBoxError, "Invalid refs/remotes/origin/HEAD"):
            self.operate("merge")
        self.assertEqual(gw.git(self.root, "for-each-ref", ref_format), local_refs)
        self.assertEqual(gw.current_branch(self.root), "ab/7-parent")
        self.assertEqual(self.remote_head(), remote_head)
        self.adapter.set_state.assert_not_called()

        head = self.saved["head"]
        gw.git(self.root, "switch", "main")
        gw.git(self.root, "merge", "--ff-only", head)
        result = gw.push_local_base(self.root, "main", head)
        self.assertEqual(result["tracking"], {"status": "skipped", "reason": "Remote-tracking ref is symbolic"})
        self.assertEqual(self.remote_head(), head)
        self.assertEqual(gw.local_branch_head(self.root, "unrelated"), before)
        self.assertEqual(gw.git(self.root, "symbolic-ref", tracking_ref), "refs/heads/unrelated")

    def test_tracking_lock_failure_does_not_retry_push_or_block_done(self):
        """Local ref lock failure is diagnostic, not a remote publication failure."""
        self.config.workflow.auto_push = True
        before = gw.git(self.root, "rev-parse", "refs/remotes/origin/main")
        lock = self.root / ".git/refs/remotes/origin/main.lock"
        lock.write_text("another process owns this lock\n")
        with patch.object(gw, "git", wraps=gw.git) as git:
            result = self.operate("merge")
        self.assertEqual(result["publication"]["status"], "published")
        self.assertEqual(result["publication"]["tracking"]["status"], "failed")
        self.assertEqual(sum("push" in call.args[1:] for call in git.call_args_list), 1)
        self.assertEqual(gw.git(self.root, "rev-parse", "refs/remotes/origin/main"), before)
        self.assertEqual(self.remote_head(), gw.head_sha(self.root))
        self.adapter.set_state.assert_called_once()

    def test_disabled_leaves_remote_unchanged(self):
        """An explicit opt-out completes locally without publishing."""
        before = self.remote_head()
        result = self.operate("merge")
        self.assertEqual(result["publication"], {"status": "disabled", "pushed": False})
        self.assertEqual(self.remote_head(), before)
        self.adapter.set_state.assert_called_once()

    def test_rejection_preserves_review_and_task_then_a_repeat_publishes_without_merging(self):
        """A server rejection must retain recovery evidence and postpone cleanup and Done."""
        self.config.workflow.auto_push = True
        self.config.workflow.cleanup_local_branches = True
        hook = self.reject_push()
        with self.assertRaisesRegex(AgentBoxError, "(?s)Local merge succeeded.*land 7 merge"):
            self.operate("merge")
        self.adapter.set_state.assert_not_called()
        self.assertEqual(gw.current_branch(self.root), "main")
        self.assertEqual(gw.local_branch_head(self.root, "ab/7-parent"), gw.head_sha(self.root))
        hook.unlink()
        with patch.object(gw, "git", wraps=gw.git) as git:
            self.operate("merge", saved=workflow.read_evidence(self.root, self.parent))
        self.assertFalse(any("merge" in call.args[1:] for call in git.call_args_list))
        self.assertEqual(self.remote_head(), gw.head_sha(self.root))
        self.assertEqual(gw.git(self.root, "branch", "--list", "ab/7-parent"), "")

    def test_a_repeated_merge_never_publishes_advanced_unvalidated_base(self):
        """Acceptance of the task cannot authorize unrelated later base commits."""
        self.config.workflow.auto_push = True
        hook = self.reject_push()
        with self.assertRaises(AgentBoxError):
            self.operate("merge")
        hook.unlink()
        gw.git(self.root, "commit", "--allow-empty", "-m", "unvalidated base work")
        later = gw.head_sha(self.root)
        self.assertEqual(self.dispatch(["land", "7", "merge"])["state"], "Done")
        self.assertEqual(self.remote_head(), self.saved["head"])
        self.assertEqual(gw.head_sha(self.root), later)
        self.adapter.set_state.assert_called_once_with(self.parent, "Done")

    def test_tracker_failure_after_publication_retries_already_published_head(self):
        """A successful push followed by a failed tracker write is idempotent."""
        self.config.workflow.auto_push = True
        self.adapter.set_state.side_effect = AgentBoxError("tracker unavailable")
        with self.assertRaisesRegex(AgentBoxError, "tracker unavailable"):
            self.operate("merge")
        self.reject_push()
        self.adapter.set_state.side_effect = None
        self.operate("merge", saved=workflow.read_evidence(self.root, self.parent))
        self.assertEqual(self.remote_head(), gw.head_sha(self.root))


    def test_local_acceptance_uses_the_inspected_base_after_live_default_drift(self):
        """Validation, review and approval cover the base that local landing can actually advance."""
        self.parent.state = "In progress"
        self.config.workflow.review.policy = "always"
        self.config.workflow.review.models = [candidate("claude", "m", "high")]
        gw.git(self.root, "switch", "-c", "trunk", "main")
        gw.git(self.root, "commit", "--allow-empty", "-m", "different live base")
        gw.git(self.root, "push", "origin", "trunk")
        origin = Path(self.temporary.name) / "origin.git"
        gw.git(origin, "symbolic-ref", "HEAD", "refs/heads/trunk")
        gw.git(self.root, "switch", "ab/7-parent")
        gw._DEFAULT_BASE.clear()
        self.assertEqual(gw.default_base(self.root), "trunk")
        self.assertEqual(gw.tracking_base(self.root), "main")

        self.assertEqual(self.dispatch(["inspect", "7"])["base"], "main")
        validated = self.dispatch(["validate", "7", "--", "true"])
        self.assertEqual(validated["base_head"], gw.local_branch_head(self.root, "main"))
        brief = Path(self.temporary.name) / "review-brief.md"
        brief.write_text("Changes/reasons: task work. Risks: local base selection. Validation: true passed.\n")
        report = {"report": answer(), "route": {"provider": "claude", "model": "m", "effort": "high", "tier": 1}}
        with (patch.object(workflow, "candidates", side_effect=selected_route),
              patch.object(workflow.shutil, "which", return_value="provider-cli"),
              patch.object(workflow, "execute", return_value=report)):
            review = self.dispatch(["review", "7", "--managed", "--brief", str(brief)])
        self.assertEqual(review["scope"], validated["scope"])
        self.assertEqual(review["reconciliation"]["status"], "applied")
        approved = self.dispatch(["approve", "7", "--reason", "User accepted the local scope"])
        self.assertEqual(approved["human_acceptance"]["scope"], validated["scope"])
        self.assertEqual(self.dispatch(["finish", "7"])["state"], "In review")
        self.parent.state = "In review"
        inspected = self.dispatch(["land", "7", "inspect"])
        self.assertEqual((inspected["base"], inspected["blockers"]), ("main", []))
        self.assertEqual(self.dispatch(["land", "7", "merge"])["merge"]["base"], "main")

    def test_fresh_landing_refuses_a_new_live_default_at_the_same_fork(self):
        """The reviewed fork cannot authorize a different branch, even when its tip is identical."""
        self.config.workflow.auto_push = True
        origin = Path(self.temporary.name) / "origin.git"
        gw.git(origin, "branch", "trunk", "main")
        gw.git(origin, "symbolic-ref", "HEAD", "refs/heads/trunk")
        gw.git(self.root, "branch", "trunk", "main")
        gw._DEFAULT_BASE.clear()

        def snapshot():
            return (gw.git(self.root, "show-ref"), gw.current_branch(self.root),
                    (self.root / "change.py").read_bytes(), gw.git(origin, "show-ref"))

        before = snapshot()
        self.assertEqual(self.operate("inspect")["base"], "main")
        with self.assertRaisesRegex(AgentBoxError, "Live origin default branch is trunk; local landing targeted main"):
            self.operate("merge")
        self.assertEqual(snapshot(), before)
        self.adapter.set_state.assert_not_called()

        self.config.workflow.auto_push = False
        with patch.object(gw, "_query_origin", side_effect=AssertionError("local-only landing queried origin")):
            result = self.operate("merge")
        self.assertEqual(result["merge"]["base"], "main")
        self.assertEqual(gw.local_branch_head(self.root, "trunk"), self.saved["base_head"])
        self.assertEqual(gw.git(origin, "show-ref"), before[-1])

    def test_live_default_change_and_unknown_remote_stop_before_done(self):
        """An incompatible live base must block before changing the local base or checkout."""
        self.config.workflow.auto_push = True
        origin = Path(self.temporary.name) / "origin.git"
        gw.git(origin, "branch", "renamed", "main")
        gw.git(origin, "symbolic-ref", "HEAD", "refs/heads/renamed")
        before = self.remote_head()
        local_base = gw.local_branch_head(self.root, "main")
        with self.assertRaisesRegex(AgentBoxError, "Live origin default branch is renamed; local landing targeted main"):
            self.operate("merge")
        self.assertEqual(self.remote_head(), before)
        self.adapter.set_state.assert_not_called()
        gw.git(origin, "symbolic-ref", "HEAD", "refs/heads/main")
        from workflow_fixtures import clone
        other = clone(self.temporary.name)
        gw.git(other, "commit", "--allow-empty", "-m", "remote-only work")
        gw.git(other, "push", "origin", "main")
        with self.assertRaisesRegex(AgentBoxError, "Live origin base main .*unknown or diverged") as stale:
            self.operate("merge", saved=workflow.read_evidence(self.root, self.parent))
        self.assertIn("Local tracking ref refs/remotes/origin/main is stale or missing", str(stale.exception))
        self.assertEqual(gw.local_branch_head(self.root, "main"), local_base)
        self.assertEqual(gw.current_branch(self.root), "ab/7-parent")
        gw.git(self.root, "fetch", "origin")
        with self.assertRaisesRegex(AgentBoxError, "Live origin base main .*unknown or diverged") as fresh:
            self.operate("merge", saved=workflow.read_evidence(self.root, self.parent))
        self.assertNotIn("stale or missing", str(fresh.exception))
        self.assertEqual(gw.local_branch_head(self.root, "main"), local_base)
        self.assertEqual(gw.current_branch(self.root), "ab/7-parent")
        self.adapter.set_state.assert_not_called()

    def test_unique_push_url_and_chained_rewrite_safety(self):
        """Read proof and publication must address one frozen destination."""
        self.config.workflow.auto_push = True
        origin = Path(self.temporary.name) / "origin.git"
        gw.git(self.root, "config", "--add", "remote.origin.pushurl", str(origin))
        gw.git(self.root, "config", "--add", "remote.origin.pushurl", str(origin))
        with self.assertRaisesRegex(AgentBoxError, "exactly one"):
            self.operate("merge")
        gw.git(self.root, "config", "--unset-all", "remote.origin.pushurl")
        gw.git(self.root, "config", "remote.origin.url", "publish-test:repo")
        gw.git(self.root, "config", "url." + str(origin) + ".pushInsteadOf", "publish-test:repo")
        gw.git(self.root, "config", "url.other-destination.insteadOf", str(origin))
        saved = workflow.read_evidence(self.root, self.parent)
        with self.assertRaisesRegex(AgentBoxError, "chained URL"):
            self.operate("merge", saved=saved)
        gw.git(self.root, "config", "--unset", "url.other-destination.insteadOf")
        self.operate("merge", saved=saved)
        self.assertEqual(self.remote_head(), gw.head_sha(self.root))

    def test_a_configured_remote_with_the_reserved_name_stops_publication(self):
        """Its own push URL could keep Git's tracking match unique and let Git write through symrefs."""
        self.config.workflow.auto_push = True
        before = self.remote_head()
        gw.git(self.root, "remote", "add", gw._URL_PUSH_DECOY, "elsewhere:repo")
        gw.git(self.root, "config", f"remote.{gw._URL_PUSH_DECOY}.pushurl", "elsewhere:repo")
        with self.assertRaisesRegex(AgentBoxError, "reserved"):
            self.operate("merge")
        self.assertEqual(self.remote_head(), before)

    def test_a_merge_of_a_done_task_never_publishes_later_base_work(self):
        """A completed task has only cleanup left; it is not a publication retry."""
        self.operate("merge")
        before = self.remote_head()
        self.parent.state = "Done"
        self.config.workflow.auto_push = True
        gw.git(self.root, "commit", "--allow-empty", "-m", "later unvalidated work")
        self.dispatch(["land", "7", "merge"])
        self.assertEqual(self.remote_head(), before)

    def test_explicit_opt_out_recovers_a_rejected_push_locally(self):
        """Changing policy to false intentionally permits local-only completion."""
        self.config.workflow.auto_push = True
        self.reject_push()
        before = self.remote_head()
        with self.assertRaises(AgentBoxError):
            self.operate("merge")
        self.config.workflow.auto_push = False
        self.operate("merge", saved=workflow.read_evidence(self.root, self.parent))
        self.assertEqual(self.remote_head(), before)
        self.adapter.set_state.assert_called_once()


    def test_symbolic_local_base_and_unsafe_destination_are_not_publication_targets(self):
        """Symbolic branches or option-like URLs must not redirect the accepted push."""
        head = gw.head_sha(self.root)
        gw.git(self.root, "switch", "main")
        gw.git(self.root, "merge", "--ff-only", head)
        gw.git(self.root, "symbolic-ref", "refs/heads/alias", "refs/heads/main")
        with patch.object(gw, "current_branch", return_value="alias"):
            with self.assertRaisesRegex(AgentBoxError, "symbolic"):
                gw.push_local_base(self.root, "alias", head)
        for url in ("--mirror", "other"):
            if url == "other":
                gw.git(self.root, "remote", "add", "other", str(Path(self.temporary.name) / "origin.git"))
            gw.git(self.root, "config", "remote.origin.pushurl", url)
            with self.assertRaisesRegex(AgentBoxError, "unsafe URL or remote alias"):
                gw.push_local_base(self.root, "main", head)

    def test_parent_push_still_rejects_base(self):
        """Local publication does not widen the task-branch push helper's contract."""
        gw.git(self.root, "switch", "main")
        with self.assertRaisesRegex(AgentBoxError, "parent branch"):
            gw.push_parent(self.root, "main", "main")


    def test_destination_change_during_remote_check_stops_publication(self):
        """A changed origin cannot silently receive proof obtained from its predecessor."""
        self.config.workflow.auto_push = True
        before = self.remote_head()
        original = gw._query_origin

        def change_destination(root, branch, url):
            result = original(root, branch, url)
            gw.git(root, "config", "remote.origin.pushurl", str(Path(self.temporary.name) / "other.git"))
            return result

        with patch.object(gw, "_query_origin", side_effect=change_destination):
            with self.assertRaisesRegex(AgentBoxError, "destination changed"):
                self.operate("merge")
        self.assertEqual(self.remote_head(), before)
        self.adapter.set_state.assert_not_called()


class MergeModeRoutingTests(unittest.TestCase):
    def test_github_remains_default_and_chooses_squash_when_method_is_omitted(self):
        self.assertEqual(Config().workflow.merge_mode, "github")
        args = workflow.parser().parse_args(["land", "7", "merge"])
        self.assertIsNone(args.method)

    def test_dispatch_invalidates_validation_when_task_head_moves(self):
        with tempfile.TemporaryDirectory() as directory:
            root = repository(directory)
            gw.git(root, "switch", "-c", "ab/7-parent")
            task = Task("7", "1", "Parent", state="In review", assignees=["1"],
                        description="- [x] accepted")
            adapter = Mock()
            adapter.identity.return_value = {"id": 1}
            adapter.get.return_value = task
            config = Config()
            config.workflow.enabled = True
            config.workflow.merge_mode = "local"
            config.workflow.review.policy = "off"
            state = Path(directory) / "state"
            with patch.object(workflow, "WORKFLOW_STATE", state), \
                 patch.object(workflow_state, "WORKFLOW_STATE", state):
                accepted = {"scope": workflow.scope(root, "main"),
                            "validation": {"command": ["true"], "exit": 0}}
                workflow.save_evidence(root, task, accepted)
                gw.git(root, "commit", "--allow-empty", "-m", "new work")
                with patch.object(workflow, "effective_config", return_value=config), \
                     patch.object(workflow, "repository_root", return_value=root), \
                     patch.object(Binding, "load", return_value=BINDING), \
                     patch.object(workflow, "make_adapter", return_value=adapter):
                    with self.assertRaisesRegex(AgentBoxError, "validation"):
                        workflow.dispatch(workflow.parser().parse_args(["land", "7", "merge"]))
            adapter.set_state.assert_not_called()


if __name__ == "__main__":
    unittest.main()
