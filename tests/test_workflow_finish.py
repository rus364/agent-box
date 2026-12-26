"""Completion retries retain acceptance of the work that actually advanced Git."""
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path
import sys
from unittest.mock import patch

from agent_box import git_workflow as gw
from agent_box import plan_sync, workflow
from agent_box.errors import AgentBoxError
from agent_box.tracker.core import Task
from workflow_fixtures import BINDING, LandingCase


class ChildFinishTests(LandingCase):
    def setUp(self):
        LandingCase.setUp(self)
        self.parent.state = "In progress"
        self.parent.children = ["8"]
        self.child = Task("8", "1", "Child", state="In progress", assignees=["1"],
                          parent="7", description="- [x] accepted")
        self.adapter.get.side_effect = lambda ident: {"7": self.parent, "8": self.child}[ident]
        gw.git(self.root, "switch", "-c", "ab/8-child")
        self.commit("child.py")
        self.head = gw.head_sha(self.root)
        self.dispatch(["validate", "8", "--", "true"])
        self.adapter.reset_mock()

    def commit(self, name):
        (self.root / name).write_text("value = 1\n")
        gw.git(self.root, "add", name)
        gw.git(self.root, "commit", "-m", name)

    def interrupted_finish(self):
        self.adapter.set_state.side_effect = AgentBoxError("tracker unavailable")
        with self.assertRaisesRegex(AgentBoxError, "tracker unavailable"):
            self.dispatch(["finish", "8"])
        self.assertEqual(gw.local_branch_head(self.root, "ab/7-parent"), self.head)
        self.adapter.set_state.side_effect = None
        self.adapter.reset_mock()

    def test_finish_schedules_the_accepted_child_head_even_after_the_parent_advances(self):
        """Completion recovered after a tracker failure names the child commit in its advancing parent."""
        self.config.workflow.sync.policy = "always"
        self.interrupted_finish()
        self.commit("later-parent.py")
        self.assertNotEqual(gw.head_sha(self.root), self.head)
        result = self.dispatch(["finish", "8"])
        self.assertEqual((result["plan_sync"]["status"], result["plan_sync"]["head"]), ("REQUIRED", self.head))

    def test_done_finish_from_an_unrelated_worktree_preserves_after_receipts(self):
        """An unrelated HEAD must not supersede an after request, a queued request or a result."""
        self.config.workflow.sync.policy = "always"
        request = self.dispatch(["finish", "8"])["plan_sync"]
        self.assertEqual((request["status"], request["head"]), ("REQUIRED", self.head))
        self.child.state = "Done"
        scope = plan_sync.tracker_scope(self.root, BINDING, self.adapter)
        receipt = plan_sync.record_path(self.root, self.child, scope)
        queued = plan_sync.queued_path(self.root, self.child, scope)
        linked = Path(self.temporary.name) / "linked"
        gw.git(self.root, "worktree", "add", "--detach", str(linked), "main")
        gw.git(linked, "commit", "--allow-empty", "-m", "unrelated work")
        self.assertFalse(gw._is_ancestor(linked, self.head, gw.head_sha(linked)))
        for status in ("REQUIRED", "UNCHANGED", "ERROR"):
            with self.subTest(status=status):
                prior = {**request, "status": status}
                if status == "ERROR":
                    prior["event"] = "plan"
                    plan_sync._save_queued_request(self.root, self.child, scope, request)
                plan_sync.save(self.root, self.child, scope, prior)
                before = receipt.read_bytes(), queued.read_bytes() if queued.exists() else None
                result = workflow.finish(linked, self.config, self.adapter, "8", binding=BINDING)
                self.assertEqual(result["plan_sync"]["status"], status)
                self.assertEqual((receipt.read_bytes(), queued.read_bytes() if queued.exists() else None), before)

    def test_done_finish_recovers_the_validated_child_from_another_checkout(self):
        """An advanced parent can include unrelated changes that must not replace the child's source."""
        linked = Path(self.temporary.name) / "linked"
        gw.git(self.root, "worktree", "add", "--detach", str(linked), "main")
        self.dispatch(["finish", "8"])
        self.child.state = "Done"
        self.commit("later-parent.py")
        parent_head = gw.local_branch_head(self.root, "ab/7-parent")
        self.assertNotEqual(parent_head, self.head)
        self.config.workflow.sync.policy = "always"
        result = workflow.finish(linked, self.config, self.adapter, "8", binding=BINDING)
        self.assertEqual((result["plan_sync"]["status"], result["plan_sync"]["head"]), ("REQUIRED", self.head))

    def test_done_finish_skips_sync_when_the_parent_does_not_contain_the_validated_child(self):
        """Done alone cannot identify which child work to sync from the parent."""
        self.child.state = "Done"
        self.config.workflow.sync.policy = "always"
        parent = gw.local_branch_head(self.root, "ab/7-parent")
        self.assertFalse(gw._is_ancestor(self.root, self.head, parent))
        result = self.dispatch(["finish", "8"])["plan_sync"]
        self.assertEqual(result["status"], "SKIPPED")
        self.assertIn("validated subtask head", result["reason"])
        self.assertNotIn("head", result)

    def begin_ready_child(self, *, snapshot_state=None, resume=False):
        initial = replace(self.child, state=snapshot_state or self.child.state)
        authoritative = self.child
        reads = []

        def get(ident):
            if ident == self.parent.id:
                return self.parent
            reads.append(ident)
            return initial if len(reads) == 1 else self.child

        def update(task, fields):
            self.child = replace(task, **fields)
            return self.child

        previous = (self.adapter.get.side_effect, self.adapter.update.side_effect,
                    self.adapter.set_state.side_effect)
        self.adapter.get.side_effect = get
        self.adapter.update.side_effect = update
        self.adapter.set_state.side_effect = lambda task, state: update(task, {"state": state})
        try:
            result = self.dispatch(["begin", self.child.id, *(["--resume"] if resume else [])])
        finally:
            (self.adapter.get.side_effect, self.adapter.update.side_effect,
             self.adapter.set_state.side_effect) = previous
        self.assertEqual(initial.state, snapshot_state or authoritative.state)
        return result

    def test_linked_worktree_finishes_serialize_only_the_shared_parent_target(self):
        """Each child finish excludes the same parent ref while another parent can advance."""
        linked = Path(self.temporary.name) / "linked"
        gw.git(self.root, "worktree", "add", "--detach", str(linked), "main")
        gw.git(linked, "branch", "ab/9-sibling", "ab/7-parent")
        gw.git(linked, "branch", "ab/10-other-parent", "main")
        gw.git(linked, "branch", "ab/11-other-child", "ab/10-other-parent")
        other_parent = Task("10", "1", "Other parent", state="In progress", assignees=["1"])
        sibling = Task("9", "1", "Sibling", state="In progress", assignees=["1"], parent="7")
        other_child = Task("11", "1", "Other child", state="In progress", assignees=["1"], parent="10")
        self.adapter.get.side_effect = {
            task.id: task for task in (self.parent, self.child, sibling, other_parent, other_child)
        }.__getitem__
        original = workflow.finish_child

        def integrate(root, config, adapter, task, parent, info, branch, tasks):
            if task.id == "8":
                with self.assertRaisesRegex(AgentBoxError, r"target refs/heads/ab/7-parent.*task 8 \(finish\).*Wait"):
                    workflow.finish(linked, self.config, self.adapter, "9")
                gw.git(linked, "switch", "ab/11-other-child")
                workflow.save_evidence(
                    linked, other_child, {**workflow.evidence(linked, other_child,
                                          workflow.scope(linked, "ab/10-other-parent"), "ab/10-other-parent"),
                                          "validation": {"exit": 0}})
                self.assertEqual(workflow.finish(linked, self.config, self.adapter, "11")["state"], "Done")
            return original(root, config, adapter, task, parent, info, branch, tasks)

        gw.git(linked, "switch", "ab/11-other-child")
        gw.git(linked, "commit", "--allow-empty", "-m", "other child's work")
        other_head = gw.head_sha(linked)
        with patch.object(workflow, "finish_child", side_effect=integrate):
            self.assertEqual(self.dispatch(["finish", "8"])["state"], "Done")
        self.assertEqual(gw.local_branch_head(self.root, "ab/7-parent"), self.head)
        self.assertEqual(gw.local_branch_head(self.root, "ab/10-other-parent"), other_head)

    def test_approval_checks_blockers_against_the_locked_tree_and_ancestors(self):
        """A completed descendant can also be a dependency of the submitted task."""
        done = Task("9", "1", "Done", state="Done", parent="8")
        self.child.children = self.child.blockers = [done.id]
        self.adapter.get.side_effect = {task.id: task for task in (self.parent, self.child, done)}.__getitem__
        self.dispatch(["approve", "8", "--reason", "User accepted child"])
        reads = [call.args[0] for call in self.adapter.get.call_args_list]
        self.assertEqual((reads.count("7"), reads.count("9")), (1, 1))

    def test_user_acceptance_replaces_required_review_of_a_subtask(self):
        """A subtask the reviewer keeps looping on is closed by the user's explicit decision, also after a retry."""
        self.config.workflow.review.policy = "always"
        with self.assertRaisesRegex(AgentBoxError, "PASS review"):
            self.dispatch(["finish", "8"])
        self.config.workflow.merge_mode = "github"
        self.dispatch(["approve", "8", "--reason", "User accepted the inspected subtask"])
        self.config.workflow.merge_mode = "local"
        self.adapter.set_state.side_effect = AgentBoxError("tracker unavailable")
        with self.assertRaisesRegex(AgentBoxError, "tracker unavailable"):
            self.dispatch(["finish", "8"])
        self.adapter.set_state.side_effect = None
        self.assertEqual(self.dispatch(["finish", "8"])["state"], "Done")
        self.assertNotIn("review", workflow.read_evidence(self.root, self.child))

    def test_user_approval_carries_across_a_parent_merge_and_tracker_retry(self):
        """A retry must prove the original approval and the new validation even after integration."""
        self.config.workflow.review.policy = "always"
        approved = self.dispatch(["approve", "8", "--reason", "User accepted child"])
        gw.git(self.root, "switch", "ab/7-parent")
        self.commit("sibling.py")
        gw.git(self.root, "switch", "ab/8-child")
        gw.git(self.root, "merge", "--no-edit", "ab/7-parent")
        self.head = gw.head_sha(self.root)
        review = self.dispatch(["inspect", "8"])["review"]
        self.assertEqual(review["carried"]["approval"], approved["human_acceptance"]["scope"])
        self.assertFalse(review["human_accepted"])
        self.assertEqual(review["budget"]["used"], 0)
        self.dispatch(["validate", "8", "--", "true"])
        self.interrupted_finish()
        self.assertEqual(self.dispatch(["finish", "8"])["state"], "Done")

    def test_finishing_a_subtask_discards_its_raw_review_streams(self):
        """Done ends the need to diagnose the subtask's review rounds; an interrupted finish keeps them."""
        from agent_box import review_results
        run = review_results.stream_run(workflow.WORKFLOW_STATE, self.root, "8", "round")
        (run / "stderr").write_text("warning\n")
        streams = run.parent
        self.interrupted_finish()
        self.assertTrue(streams.is_dir())
        self.assertEqual(self.dispatch(["finish", "8"])["state"], "Done")
        self.assertFalse(streams.exists())

    def test_tracker_outage_retry_finishes_original_work_without_merge_or_validation(self):
        """The advanced parent must not turn the accepted child into an empty diff."""
        self.interrupted_finish()
        with patch.object(gw, "git", wraps=gw.git) as git, \
             patch.object(workflow, "scope", wraps=workflow.scope) as scope:
            result = self.dispatch(["finish", "8"])
        self.assertEqual(result["state"], "Done")
        self.adapter.set_state.assert_called_once_with(self.child, "Done")
        self.assertFalse(any(call.args[1] == "merge" for call in git.call_args_list))
        scope.assert_not_called()

    def test_reparented_integrated_child_can_inspect_the_diff_and_finish_on_original_acceptance(self):
        """A resume refusal must still direct accepted work already in the parent through finish."""
        saved = workflow.read_evidence(self.root, self.child)
        saved["branch_root"] = self.child.id
        gw.git(self.root, "switch", "ab/7-parent")
        gw.git(self.root, "merge", "--ff-only", "ab/8-child")
        self.commit("later-parent.py")
        gw.git(self.root, "switch", "ab/8-child")

        workflow.save_evidence(self.root, self.child, {**saved, "head": saved["base_head"]})
        stale_reason = self.dispatch(["inspect", "8"])["resume_blocker"]
        workflow.save_evidence(self.root, self.child, saved)
        result = self.dispatch(["inspect", "8"])
        self.assertTrue(result["acceptance"]["available"])
        self.assertEqual(result["scope"], workflow.scope(self.root, "ab/7-parent"))
        self.assertEqual(result["review"]["files"], 0)
        self.assertIn("already contains the task head", result["resume_blocker"])
        self.assertEqual(result["resume_blocker"], stale_reason)
        self.assertIn("If the desired work is already included, keep ab/8-child and run agent-box workflow finish 8",
                      result["next_step"])
        self.assertNotIn("replay", result["next_step"])
        self.assertEqual(self.dispatch(["finish", "8"])["state"], "Done")

    def test_integrated_child_metadata_edits_reuse_original_acceptance(self):
        """A child keeps its accepted content when only links and ordinary labels change."""
        self.interrupted_finish()
        self.child.related.append("99")
        self.child.labels.append("ordinary")
        with patch.object(workflow, "scope") as scope, patch.object(workflow, "execute") as review:
            result = self.dispatch(["finish", "8"])
        self.assertEqual(result["state"], "Done")
        scope.assert_not_called()
        review.assert_not_called()

    def test_retry_rejects_a_changed_integrated_head(self):
        """Ancestry of a later commit cannot reuse the acceptance of an earlier head."""
        self.interrupted_finish()
        gw.git(self.root, "switch", "ab/8-child")
        self.commit("later.py")
        gw.git(self.root, "switch", "ab/7-parent")
        gw.git(self.root, "merge", "--ff-only", "ab/8-child")
        with self.assertRaisesRegex(AgentBoxError, "No acceptance is recorded"):
            self.dispatch(["finish", "8"])
        self.adapter.set_state.assert_not_called()

    def test_integrated_child_directs_retry_without_replacing_accepted_work(self):
        """An empty post-merge diff cannot stand in for the accepted child while Done is pending."""
        self.interrupted_finish()
        saved = workflow.read_evidence(self.root, self.child)
        self.assertIn("workflow finish 8", self.dispatch(["inspect", "8"])["next_step"])
        gw.git(self.root, "switch", "ab/8-child")
        result = self.dispatch(["inspect", "8"])
        self.assertEqual(result["scope"], saved["scope"])
        self.assertIn("workflow finish 8", result["next_step"])
        for command in (["validate", "8", "--", "true"], ["review", "8"], ["approve", "8", "--reason", "New"]):
            with self.subTest(command=command), self.assertRaisesRegex(AgentBoxError, "workflow finish 8"):
                self.dispatch(command)
            self.assertEqual(workflow.read_evidence(self.root, self.child), saved)
        self.assertEqual(self.dispatch(["finish", "8"])["state"], "Done")

    def test_retry_applies_current_review_policy_to_original_changed_paths(self):
        """A stricter policy must see the original files after the parent advances."""
        self.interrupted_finish()
        self.config.workflow.review.policy = "auto"
        self.config.workflow.review.sensitive_paths = ["child.py"]
        with self.assertRaisesRegex(AgentBoxError, "sensitive path child.py"):
            self.dispatch(["finish", "8"])
        self.adapter.set_state.assert_not_called()

    def test_retry_rechecks_current_assignment(self):
        """Normalized requirements never substitute for current completion conditions."""
        self.interrupted_finish()
        self.child.assignees = ["2"]
        with self.assertRaisesRegex(AgentBoxError, "assigned"):
            self.dispatch(["finish", "8"])
        self.adapter.set_state.assert_not_called()

    def test_an_item_only_the_user_can_close_reaches_done_but_never_a_merge(self):
        """Holding the subtask for it also held the parent, its pull request and the round inside."""
        self.child.description = "- [x] accepted\n- [ ] user checks the real payload"
        self.assertEqual(self.dispatch(["finish", "8"])["state"], "Done")
        self.child.state = "Done"
        self.dispatch(["validate", "7", "--", "true"])
        self.assertEqual(self.dispatch(["finish", "7"])["state"], "In review")
        self.parent.state = "In review"
        with self.assertRaisesRegex(AgentBoxError, "checklist remains incomplete"):
            self.dispatch(["land", "7", "merge"])

    def test_enabled_publication_failure_keeps_done_unwritten_and_retryable(self):
        """Publishing the accepted parent precedes Done and can retry after Git succeeds."""
        self.config.workflow.merge_mode = "github"
        self.config.workflow.auto_push = True
        self.config.credentials.github.token = True
        with patch.object(gw, "push_parent", side_effect=AgentBoxError("publication unavailable")):
            with self.assertRaisesRegex(AgentBoxError, "ab/7-parent.*publication unavailable.*workflow finish 8"):
                self.dispatch(["finish", "8"])
        self.assertEqual(gw.local_branch_head(self.root, "ab/7-parent"), self.head)
        self.assertIn("workflow finish 8", self.dispatch(["inspect", "8"])["next_step"])
        self.adapter.set_state.assert_not_called()
        with patch.object(gw, "push_parent", return_value={"pushed": True}) as push:
            self.assertEqual(self.dispatch(["finish", "8"])["state"], "Done")
        push.assert_called_once()

    def test_retry_publishes_current_parent_containing_the_accepted_child(self):
        """Auto-push publishes the parent tip while acceptance stays bound to the child."""
        self.interrupted_finish()
        self.commit("parent-later.py")
        parent_head = gw.head_sha(self.root)
        self.config.workflow.merge_mode = "github"
        self.config.workflow.auto_push = True
        self.config.credentials.github.token = True

        def publish(root, branch, base):
            self.adapter.set_state.assert_not_called()
            self.assertEqual(gw.local_branch_head(root, branch), parent_head)
            self.assertEqual(workflow.read_evidence(root, self.child)["head"], self.head)
            return {"pushed": True, "head": parent_head}

        with patch.object(gw, "push_parent", side_effect=publish) as push, \
             patch.object(workflow, "scope", wraps=workflow.scope) as scope:
            self.assertEqual(self.dispatch(["finish", "8"])["state"], "Done")
        push.assert_called_once_with(self.root, "ab/7-parent", "main")
        scope.assert_not_called()
        self.adapter.set_state.assert_called_once_with(self.child, "Done")

    def test_parent_or_child_change_during_publication_keeps_done_unwritten(self):
        """A containing parent may be published only while both checked refs stay stable."""
        self.interrupted_finish()
        self.commit("parent-later.py")
        self.config.workflow.merge_mode = "github"
        self.config.workflow.auto_push = True
        self.config.credentials.github.token = True
        for branch in ("ab/8-child", "ab/7-parent"):
            original = gw.local_branch_head(self.root, branch)

            def publish(*args):
                gw.git(self.root, "update-ref", "refs/heads/" + branch, "main")
                return {"pushed": True}

            with self.subTest(branch=branch), patch.object(gw, "push_parent", side_effect=publish), \
                 self.assertRaisesRegex(AgentBoxError, "head changed during publication"):
                self.dispatch(["finish", "8"])
            self.adapter.set_state.assert_not_called()
            gw.git(self.root, "update-ref", "refs/heads/" + branch, original)

    def test_deleted_child_branch_and_lost_acceptance_cannot_invent_no_code_work(self):
        """Resuming In progress after integration cannot recreate the provenance lost with state."""
        self.interrupted_finish()
        gw.git(self.root, "branch", "-D", "ab/8-child")
        workflow.evidence_path(self.root, self.child).unlink()
        self.dispatch(["begin", "8", "--resume"])
        self.dispatch(["validate", "8", "--", "true"])
        with self.assertRaisesRegex(AgentBoxError, "original work is unproven"):
            self.dispatch(["finish", "8"])
        self.assertNotIn("child_start", workflow.read_evidence(self.root, self.child))
        self.adapter.set_state.assert_not_called()

    def test_stale_ready_read_cannot_resume_doing_as_a_new_child_claim(self):
        """Only a claim that itself observes Ready can prove a new no-code origin."""
        self.interrupted_finish()
        gw.git(self.root, "branch", "-D", "ab/8-child")
        workflow.evidence_path(self.root, self.child).unlink()
        reads = []

        def get(ident):
            if ident == self.parent.id:
                return self.parent
            reads.append(ident)
            return replace(self.child, state="Ready") if len(reads) == 1 else self.child

        self.adapter.get.side_effect = get
        self.dispatch(["begin", "8", "--resume"])
        self.assertNotIn("child_start", workflow.read_evidence(self.root, self.child))
        self.dispatch(["validate", "8", "--", "true"])
        with self.assertRaisesRegex(AgentBoxError, "original work is unproven"):
            self.dispatch(["finish", "8"])
        self.adapter.set_state.assert_not_called()

    def test_reopened_child_without_origin_cannot_promote_prior_acceptance_to_no_code(self):
        """Deleting an accepted branch does not make its later recreation a first start."""
        self.interrupted_finish()
        gw.git(self.root, "branch", "-D", "ab/8-child")
        self.child.state = "Ready"
        self.begin_ready_child()
        self.adapter.reset_mock()
        self.dispatch(["validate", "8", "--", "true"])
        with self.assertRaisesRegex(AgentBoxError, "original work is unproven"):
            self.dispatch(["finish", "8"])
        self.assertNotIn("child_start", workflow.read_evidence(self.root, self.child))
        self.adapter.set_state.assert_not_called()

    def test_retry_rejects_edited_evidence_or_a_pass_revoked_by_a_new_round(self):
        """A pair that cannot reproduce its own scope, and a PASS a new round retired, both stop the retry."""
        self.interrupted_finish()
        saved = workflow.read_evidence(self.root, self.child)
        workflow.save_evidence(self.root, self.child, {**saved, "base_head": "f" * 40})
        with self.assertRaisesRegex(AgentBoxError, "No acceptance is recorded"):
            self.dispatch(["finish", "8"])
        self.config.workflow.review.policy = "always"
        workflow.save_evidence(self.root, self.child, {**saved, "review": {"verdict": "PASS"}})
        original_lock = workflow.lock
        revoked = []

        @contextmanager
        def interleave(root, purpose, **options):
            if not revoked:
                revoked.append(True)
                workflow.start_review(root, BINDING, self.child, 3, "new-round", saved["scope"], "managed")
            with original_lock(root, purpose, **options):
                yield

        with patch.object(workflow, "lock", interleave), \
             self.assertRaisesRegex(AgentBoxError, "PASS review"):
            self.dispatch(["finish", "8"])
        self.adapter.set_state.assert_not_called()

    def test_child_ref_change_after_acceptance_cannot_merge_unvalidated_work(self):
        """The branch may move outside our lock, so merge only the checked immutable head."""
        base_head = gw.local_branch_head(self.root, "ab/7-parent")

        def advance(*args, **kwargs):
            gw.git(self.root, "commit", "--allow-empty", "-m", "unvalidated")
            return []

        with patch.object(workflow, "review_blockers", side_effect=advance), \
             self.assertRaisesRegex(AgentBoxError, "head changed after acceptance"):
            self.dispatch(["finish", "8"])
        self.assertEqual(gw.local_branch_head(self.root, "ab/7-parent"), base_head)
        self.adapter.set_state.assert_not_called()

    def test_unmerged_child_finish_names_the_switch_from_parent_or_base(self):
        """The next command must use the child's accepted checkout and leave both refs alone."""
        for branch in ("main", "ab/7-parent"):
            gw.git(self.root, "switch", branch)
            with (self.subTest(branch=branch),
                  self.assertRaisesRegex(AgentBoxError, "git switch --no-overwrite-ignore ab/8-child")):
                self.dispatch(["finish", "8"])
            self.assertEqual(gw.current_branch(self.root), branch)
            self.assertEqual(gw.local_branch_head(self.root, "ab/8-child"), self.head)
        self.adapter.set_state.assert_not_called()

    def test_acceptance_names_the_child_head_before_git_integration(self):
        """A failure immediately after Git still leaves the accepted head recoverable."""
        saved = workflow.read_evidence(self.root, self.child)
        advance = gw.advance_local_base

        def observe(root, *args, **kwargs):
            recorded = workflow.read_evidence(root, self.child)
            self.assertEqual((recorded["head"], recorded["scope"]), (self.head, saved["scope"]))
            return advance(root, *args, **kwargs)

        with patch.object(gw, "advance_local_base", side_effect=observe) as integrate:
            self.dispatch(["finish", "8"])
        integrate.assert_called_once()
        self.assertEqual(workflow.read_evidence(self.root, self.child)["head"], self.head)


class ChildBranchReleaseTests(LandingCase):
    """A finished subtask keeps nothing: its work is in the parent branch, so its branch goes."""

    setUp = ChildFinishTests.setUp
    commit = ChildFinishTests.commit

    def branch_exists(self, root):
        return gw._run(["git", "show-ref", "--verify", "--quiet", "refs/heads/ab/8-child"], cwd=root).returncode == 0

    def test_finish_releases_the_child_branch_and_leaves_origin_alone_without_a_copy(self):
        """Integration into the parent branch is the whole proof a subtask branch needs."""
        self.config.workflow.cleanup_local_branches = True
        self.config.workflow.cleanup_remote_branches = True
        result = self.dispatch(["finish", "8"])
        self.assertEqual(result["state"], "Done")
        self.assertEqual(result["cleanup"]["local"], {"status": "deleted", "head": self.head})
        self.assertEqual(result["cleanup"]["remote"], {"status": "absent"})
        self.assertFalse(self.branch_exists(self.root))
        self.assertEqual(gw.local_branch_head(self.root, "ab/7-parent"), self.head)

    def test_finish_keeps_the_child_branch_while_branch_cleanup_is_off(self):
        """Deleting branches is the cleanup opt-in; finishing a subtask does not bypass it."""
        result = self.dispatch(["finish", "8"])
        self.assertEqual(result["cleanup"], {"local": {"status": "disabled"}, "remote": {"status": "disabled"}})
        self.assertTrue(self.branch_exists(self.root))

    def test_finish_releases_a_published_child_branch_only_where_it_exists(self):
        """A pushed subtask branch is released on origin once the published parent contains it."""
        self.config.workflow.merge_mode = "github"
        self.config.workflow.auto_push = True
        self.config.workflow.cleanup_local_branches = True
        self.config.workflow.cleanup_remote_branches = True
        gw.git(self.root, "push", "origin", "refs/heads/ab/8-child")
        result = self.dispatch(["finish", "8"])["cleanup"]
        self.assertEqual([result[kind]["status"] for kind in ("local", "remote")], ["deleted", "deleted"])
        self.assertFalse(self.branch_exists(Path(self.temporary.name) / "origin.git"))

    def test_finish_preserves_a_child_branch_that_moved_after_its_work_was_integrated(self):
        """New work on the branch is not what was merged, so the ref survives with its reason."""
        self.config.workflow.cleanup_local_branches = True
        moved = gw.local_branch_head(self.root, "ab/7-parent")
        self.adapter.set_state.side_effect = lambda task, state: gw.git(
            self.root, "update-ref", "refs/heads/ab/8-child", moved, self.head)
        result = self.dispatch(["finish", "8"])
        self.assertEqual(result["state"], "Done")
        self.assertIn("moved since merge", result["cleanup"]["local"]["reason"])
        self.assertEqual(gw.local_branch_head(self.root, "ab/8-child"), moved)

    def test_finishing_a_done_subtask_again_reports_done_without_touching_git(self):
        """The branch is gone by then, and a repeat must answer rather than fail."""
        self.config.workflow.cleanup_local_branches = True
        self.assertEqual(self.dispatch(["finish", "8"])["state"], "Done")
        self.child.state = "Done"
        self.adapter.reset_mock()
        with patch.object(gw, "git", wraps=gw.git) as git:
            result = self.dispatch(["finish", "8"])
        self.assertEqual((result["state"], result["parent_branch"]), ("Done", "ab/7-parent"))
        self.assertEqual(result["cleanup"]["local"], {"status": "absent"})
        self.assertFalse(any("update-ref" in call.args or "merge" in call.args for call in git.call_args_list))
        self.adapter.set_state.assert_not_called()


class NoCodeChildFinishTests(LandingCase):
    """A child begun without commits still needs current acceptance, not just ancestry."""

    commit = ChildFinishTests.commit
    interrupted_finish = ChildFinishTests.interrupted_finish
    begin_ready_child = ChildFinishTests.begin_ready_child

    def setUp(self):
        LandingCase.setUp(self)
        self.parent.state = "In progress"
        self.parent.children = ["8"]
        self.child = Task("8", "1", "Child", state="Ready", assignees=["1"],
                          parent="7", description="- [x] accepted")
        self.adapter.get.side_effect = lambda ident: {"7": self.parent, "8": self.child}[ident]
        self.begin_ready_child()
        self.head = gw.head_sha(self.root)
        self.adapter.reset_mock()

    def test_new_child_without_commits_finishes_only_after_current_validation(self):
        """Beginning at the parent tip identifies no-code work but does not accept it."""
        with self.assertRaisesRegex(AgentBoxError, "workflow validate"):
            self.dispatch(["finish", "8"])
        self.adapter.set_state.assert_not_called()
        self.dispatch(["validate", "8", "--", "true"])
        with patch.object(gw, "git", wraps=gw.git) as git:
            self.assertEqual(self.dispatch(["finish", "8"])["state"], "Done")
        self.assertFalse(any(call.args[1] == "merge" for call in git.call_args_list))
        self.adapter.set_state.assert_called_once_with(self.child, "Done")

    def test_begin_cannot_overwrite_a_concurrent_review_reservation(self):
        """Origin writes must preserve a new round and never resurrect retired acceptance."""
        self.dispatch(["validate", "8", "--", "true"])
        saved = workflow.read_evidence(self.root, self.child)
        saved["review"] = {"verdict": "PASS"}
        workflow.save_evidence(self.root, self.child, saved)
        self.interrupted_finish()
        gw.git(self.root, "switch", "ab/8-child")
        self.commit("later.py")

        for resume in (True, False):
            with self.subTest(resume=resume):
                if not resume:
                    self.child = replace(self.child, id="9", state="Ready")
                    self.parent.children = [self.child.id]
                original_read = workflow.read_evidence
                attempted, busy = [], []

                def reserve(fingerprint):
                    return workflow.start_review(self.root, BINDING, self.child, 3,
                                                   "new-round", fingerprint, "managed")

                def interleave(root, task):
                    value = original_read(root, task)
                    if task.id == self.child.id and not attempted:
                        fingerprint = workflow.scope(root, "ab/7-parent")
                        attempted.append(fingerprint)
                        try:
                            reserve(fingerprint)
                        except AgentBoxError as exc:
                            self.assertIn("Another local review-budget", str(exc))
                            busy.append(True)
                    return value

                with patch.object(workflow, "read_evidence", interleave):
                    self.begin_ready_child(resume=resume)
                self.assertEqual(len(attempted), 1)
                if busy:
                    reserve(attempted[0])
                current = workflow.read_evidence(self.root, self.child)
                self.assertNotIn("review", current)
                self.assertNotIn("human_acceptance", current)
                self.assertEqual(current.get("scope"), attempted[0])
                self.assertEqual(current["child_start"]["work_observed"], resume)
                budget = workflow.read_review_state(self.root, BINDING, self.child)
                self.assertEqual((budget["failures"], budget["pending"]), (0, "new-round"))

    def test_claimed_child_recovers_creation_and_switch_failures_at_original_parent(self):
        """The recovered Ready start supersedes a former root even after the selected parent moves."""
        for failure, ident in (("branch", "9"), ("switch", "10")):
            with self.subTest(failure=failure):
                self.child = replace(self.child, id=ident, state="Ready")
                self.parent.children = [ident]
                self.adapter.get.side_effect = lambda key: self.parent if key == "7" else self.child
                workflow.save_evidence(self.root, self.child, {"branch_root": ident})
                origin = gw.local_branch_head(self.root, "ab/7-parent")
                original_git = gw.git

                def fail(root, *args, **kwargs):
                    if args[0] == failure and f"ab/{ident}-child" in args[1:]:
                        self.assertEqual(self.child.state, "In progress")
                        raise AgentBoxError("injected child Git failure")
                    return original_git(root, *args, **kwargs)

                with patch.object(gw, "git", side_effect=fail), \
                     self.assertRaisesRegex(AgentBoxError, "injected child Git failure"):
                    self.begin_ready_child()
                self.assertEqual(self.child.state, "In progress")
                saved = workflow.read_evidence(self.root, self.child)
                self.assertEqual(saved.get("child_begin", saved.get("child_start"))["head"], origin)
                self.commit(f"parent-after-{ident}.py")
                preview = self.dispatch(["inspect", ident])
                result = self.begin_ready_child(resume=True)
                start = {"branch": f"ab/{ident}-child", "from_branch": "ab/7-parent", "commit": origin}
                self.assertEqual(result["branch_start"], start if failure == "branch" else None)
                self.assertEqual(preview["branch_start"], result["branch_start"])
                self.assertEqual(gw.head_sha(self.root), origin)
                self.assertEqual(workflow.read_evidence(self.root, self.child)["child_start"],
                                 {"head": origin, "parent": self.parent.id, "work_observed": False})
                self.assertIsNone(self.dispatch(["inspect", ident])["resume_blocker"])
                self.assertEqual(self.dispatch(["resume", ident])["task_branch_head"], origin)
                self.adapter.reset_mock()
                with self.assertRaisesRegex(AgentBoxError, "workflow validate"):
                    self.dispatch(["finish", ident])
                self.adapter.set_state.assert_not_called()
                self.dispatch(["validate", ident, "--", "true"])
                self.assertEqual(self.dispatch(["finish", ident])["state"], "Done")

    def test_interrupted_creation_does_not_adopt_an_arbitrary_existing_branch(self):
        """A branch appearing after failed creation does not prove the recorded origin."""
        self.child = replace(self.child, id="9", state="Ready")
        self.parent.children = ["9"]
        self.adapter.get.side_effect = lambda key: self.parent if key == "7" else self.child
        original_git = gw.git

        def fail(root, *args, **kwargs):
            if args[:2] == ("branch", "ab/9-child"):
                raise AgentBoxError("injected creation failure")
            return original_git(root, *args, **kwargs)

        with patch.object(gw, "git", side_effect=fail), \
             self.assertRaisesRegex(AgentBoxError, "injected creation failure"):
            self.begin_ready_child()
        for head in ("ab/7-parent", "main"):
            with self.subTest(head=head):
                gw.git(self.root, "branch", "ab/9-child", head)
                with self.assertRaisesRegex(AgentBoxError, "reconcile its origin"):
                    self.begin_ready_child(resume=True)
                self.assertNotIn("child_start", workflow.read_evidence(self.root, self.child))
                gw.git(self.root, "branch", "-D", "ab/9-child")

    def test_stale_doing_snapshot_cannot_suppress_a_genuine_ready_start(self):
        """The Ready claim read must prove no-code origin even if dispatch saw In progress."""
        for resume, ident in ((False, "9"), (True, "10")):
            with self.subTest(resume=resume):
                self.child = replace(self.child, id=ident, state="Ready")
                self.parent.children = [ident]
                self.adapter.get.side_effect = lambda key: self.parent if key == "7" else self.child
                ready = self.child
                self.begin_ready_child(snapshot_state="In progress", resume=resume)
                self.assertEqual(ready.state, "Ready")
                self.assertEqual(workflow.read_evidence(self.root, self.child)["child_start"],
                                 {"head": gw.head_sha(self.root), "parent": self.parent.id,
                                  "work_observed": False})
                self.adapter.reset_mock()
                self.dispatch(["validate", ident, "--", "true"])
                self.assertEqual(self.dispatch(["finish", ident])["state"], "Done")
                self.adapter.set_state.assert_called_once_with(self.child, "Done")

    def test_stale_ready_snapshot_with_prior_work_cannot_invent_origin(self):
        """Resuming earlier work must not record it as a new start; without its branch even begin needs --resume."""
        for state, ident in (("In progress", "9"), ("In review", "10")):
            with self.subTest(state=state):
                self.child = replace(self.child, id=ident, state=state)
                self.parent.children = [ident]
                self.adapter.get.side_effect = lambda key: self.parent if key == "7" else self.child
                current = self.child
                if state == "In progress":
                    workflow.save_evidence(self.root, self.child, {"branch_root": ident})
                with self.assertRaisesRegex(AgentBoxError, f"already {state}"):
                    self.begin_ready_child(snapshot_state="Ready")
                self.begin_ready_child(snapshot_state="Ready", resume=True)
                self.assertEqual(current.state, state)
                self.assertEqual(self.child.state, "In progress")
                self.assertNotIn("child_start", workflow.read_evidence(self.root, self.child))
                self.adapter.reset_mock()
                self.dispatch(["validate", ident, "--", "true"])
                with self.assertRaisesRegex(AgentBoxError, "original work is unproven"):
                    self.dispatch(["finish", ident])
                self.adapter.set_state.assert_not_called()

    def test_no_code_done_outage_retries_original_acceptance_from_parent(self):
        """An unchanged child needs the same reliable Done retry as one with code."""
        self.dispatch(["validate", "8", "--", "true"])
        self.interrupted_finish()
        self.assertIn("workflow finish 8", self.dispatch(["inspect", "8"])["next_step"])
        gw.git(self.root, "switch", "ab/8-child")
        self.assertIn("workflow finish 8", self.dispatch(["inspect", "8"])["next_step"])
        gw.git(self.root, "switch", "ab/7-parent")
        with patch.object(workflow, "scope", wraps=workflow.scope) as scope:
            self.assertEqual(self.dispatch(["finish", "8"])["state"], "Done")
        scope.assert_not_called()

    def test_no_code_card_edit_keeps_the_original_acceptance(self):
        """A clarified description after an interrupted finish is not new work to validate again."""
        self.dispatch(["validate", "8", "--", "true"])
        self.interrupted_finish()
        self.child.description += "\nClarified requirement"
        self.assertEqual(self.dispatch(["finish", "8"])["state"], "Done")

    def test_no_code_current_review_policy_and_retirement_apply(self):
        """An unchanged head cannot skip a required review or retain a retired PASS."""
        self.dispatch(["validate", "8", "--", "true"])
        self.interrupted_finish()
        self.config.workflow.review.policy = "always"
        with self.assertRaisesRegex(AgentBoxError, "PASS review"):
            self.dispatch(["finish", "8"])
        self.dispatch(["begin", "8", "--resume"])
        saved = workflow.read_evidence(self.root, self.child)
        workflow.start_review(self.root, BINDING, self.child, 3, "new-round", saved["scope"], "managed")
        with self.assertRaisesRegex(AgentBoxError, "PASS review"):
            self.dispatch(["finish", "8"])
        saved = workflow.read_evidence(self.root, self.child)
        saved["review"] = {"verdict": "PASS"}
        workflow.save_evidence(self.root, self.child, saved)
        self.assertEqual(self.dispatch(["finish", "8"])["state"], "Done")

    def test_no_code_acceptance_and_retry_allow_later_parent_work_locally(self):
        """The child's empty scope ends at its own head even when its parent advances."""
        gw.git(self.root, "switch", "ab/7-parent")
        self.commit("later-parent.py")
        parent_head = gw.head_sha(self.root)
        gw.git(self.root, "switch", "ab/8-child")
        self.dispatch(["validate", "8", "--", "true"])
        self.adapter.set_state.side_effect = AgentBoxError("tracker unavailable")
        with self.assertRaisesRegex(AgentBoxError, "tracker unavailable"):
            self.dispatch(["finish", "8"])
        self.adapter.set_state.side_effect = None
        self.assertEqual(self.dispatch(["finish", "8"])["state"], "Done")
        self.assertEqual(gw.local_branch_head(self.root, "ab/7-parent"), parent_head)

    def test_parent_head_seen_during_validation_is_not_child_work(self):
        """Validation invoked from another branch must not invent changes to an untouched child."""
        gw.git(self.root, "switch", "ab/7-parent")
        self.commit("later-parent.py")
        with self.assertRaisesRegex(AgentBoxError, "ab/8-child"):
            self.dispatch(["validate", "8", "--", "true"])
        self.dispatch(["begin", "8", "--resume"])
        self.dispatch(["validate", "8", "--", "true"])
        self.assertEqual(self.dispatch(["finish", "8"])["state"], "Done")

    def test_no_code_auto_push_allows_later_parent_work_and_retries_failure(self):
        """An empty child still publishes the current parent before Done, including retries."""
        gw.git(self.root, "switch", "ab/7-parent")
        self.commit("later-parent.py")
        parent_head = gw.head_sha(self.root)
        gw.git(self.root, "switch", "ab/8-child")
        self.dispatch(["validate", "8", "--", "true"])
        self.config.workflow.merge_mode = "github"
        self.config.workflow.auto_push = True
        self.config.credentials.github.token = True
        with patch.object(gw, "push_parent", side_effect=AgentBoxError("publication unavailable")):
            with self.assertRaisesRegex(AgentBoxError, "publication unavailable"):
                self.dispatch(["finish", "8"])
        self.adapter.set_state.assert_not_called()

        def publish(root, branch, base):
            self.adapter.set_state.assert_not_called()
            self.assertEqual(gw.local_branch_head(root, branch), parent_head)
            return {"pushed": True, "head": parent_head}

        with patch.object(gw, "push_parent", side_effect=publish) as push:
            self.assertEqual(self.dispatch(["finish", "8"])["state"], "Done")
        push.assert_called_once_with(self.root, "ab/7-parent", "main")
        self.adapter.set_state.assert_called_once_with(self.child, "Done")

    def test_resume_after_real_integration_keeps_original_acceptance(self):
        """Resuming the accepted branch must not turn finished work into an empty validation scope."""
        self.commit("child.py")
        self.head = gw.head_sha(self.root)
        self.dispatch(["validate", "8", "--", "true"])
        self.interrupted_finish()
        self.dispatch(["begin", "8", "--resume"])
        with self.assertRaisesRegex(AgentBoxError, "workflow finish 8"):
            self.dispatch(["validate", "8", "--", "true"])
        self.assertEqual(self.dispatch(["finish", "8"])["state"], "Done")

    def returned_origin(self, *, remote=False, retirement="scope", integrate=True):
        origin = self.head
        if remote:
            gw.git(self.root, "push", "origin", "ab/8-child")
        self.commit("child.py")
        self.head = gw.head_sha(self.root)
        self.dispatch(["validate", "8", "--", "true"])
        if integrate:
            self.interrupted_finish()
        else:
            gw.git(self.root, "switch", "ab/7-parent")
        if retirement == "scope":
            self.child.description += "\nNew requirement"
            self.dispatch(["begin", "8", "--resume"])
            if integrate:
                with self.assertRaisesRegex(AgentBoxError, "workflow finish 8"):
                    self.dispatch(["validate", "8", "--", "true"])
            else:
                self.dispatch(["validate", "8", "--", "true"])
            gw.git(self.root, "switch", "ab/7-parent")
        elif retirement == "review":
            saved = workflow.read_evidence(self.root, self.child)
            workflow.start_review(self.root, BINDING, self.child, 3, "new-round", saved["scope"], "managed")
        self.assertNotIn("review", workflow.read_evidence(self.root, self.child))
        if remote:
            gw.git(self.root, "branch", "-D", "ab/8-child")
        else:
            gw.git(self.root, "update-ref", "refs/heads/ab/8-child", origin)
        self.dispatch(["begin", "8", "--resume"])
        self.assertEqual(gw.head_sha(self.root), origin)
        self.assertEqual(gw.local_branch_head(self.root, "ab/7-parent"), self.head if integrate else origin)
        self.dispatch(["validate", "8", "--", "true"])
        self.assertEqual(gw.git(self.root, "diff", "ab/7-parent...HEAD", "--"), "")
        with self.assertRaisesRegex(AgentBoxError, "original work is unproven"):
            self.dispatch(["finish", "8"])
        self.adapter.set_state.assert_not_called()

    def test_stale_remote_origin_cannot_accept_work_lost_after_requirements_retirement(self):
        """Adopting published H0 cannot disguise integrated H1 after its acceptance is retired."""
        self.returned_origin(remote=True)

    def test_finish_records_non_origin_history_before_merge_and_retries_accepted_work(self):
        """Durable history precedes integration and does not revoke its valid retry evidence."""
        origin = self.head
        self.commit("child.py")
        self.head = gw.head_sha(self.root)
        saved = {**workflow.evidence(self.root, self.child, workflow.scope(self.root, "ab/7-parent"), "ab/7-parent"),
                 "validation": {"command": ["true"], "exit": 0}}
        workflow.save_evidence(self.root, self.child, saved)
        advance = gw.advance_local_base

        def observe(root, *args, **kwargs):
            before_merge = workflow.read_evidence(root, self.child)
            self.assertEqual(before_merge["child_start"],
                             {"head": origin, "parent": self.parent.id, "work_observed": True})
            self.assertEqual(before_merge["head"], self.head)
            return advance(root, *args, **kwargs)

        with patch.object(gw, "advance_local_base", side_effect=observe) as integrate:
            self.interrupted_finish()
        integrate.assert_called_once()
        with patch.object(gw, "git", wraps=gw.git) as git, \
             patch.object(workflow, "scope", wraps=workflow.scope) as scope:
            self.assertEqual(self.dispatch(["finish", "8"])["state"], "Done")
        scope.assert_not_called()
        self.assertFalse(any(call.args[1] == "merge" for call in git.call_args_list))
        self.adapter.set_state.assert_called_once_with(self.child, "Done")

    def test_direct_ref_return_cannot_erase_integration_after_review_retirement(self):
        """Starting another review cannot make a reset child look continuously unchanged."""
        self.returned_origin(retirement="review")

    def test_validated_non_origin_work_cannot_be_reset_into_no_code_acceptance(self):
        """Observed child work stays known even when a ref is reset before workflow integrates it."""
        self.returned_origin(integrate=False)

    def test_resumed_non_origin_ref_cannot_be_reset_into_no_code_acceptance(self):
        """Resuming an existing changed child must not forget that work on a later reset."""
        origin = self.head
        self.commit("child.py")
        self.dispatch(["begin", "8", "--resume"])
        gw.git(self.root, "reset", "--hard", origin)
        self.dispatch(["validate", "8", "--", "true"])
        with self.assertRaisesRegex(AgentBoxError, "original work is unproven"):
            self.dispatch(["finish", "8"])
        self.adapter.set_state.assert_not_called()

    def test_reopening_after_integration_preserves_original_start_and_refuses_empty_acceptance(self):
        """A genuine Ready reopen must not erase the origin of already integrated code."""
        original_start = workflow.read_evidence(self.root, self.child)["child_start"]
        self.commit("child.py")
        self.head = gw.head_sha(self.root)
        self.dispatch(["validate", "8", "--", "true"])
        self.interrupted_finish()
        gw.git(self.root, "branch", "-D", "ab/8-child")
        self.child = replace(self.child, state="Ready")
        self.begin_ready_child(snapshot_state="In progress", resume=True)
        self.adapter.reset_mock()
        self.dispatch(["validate", "8", "--", "true"])
        with self.assertRaisesRegex(AgentBoxError, "original work is unproven"):
            self.dispatch(["finish", "8"])
        self.assertEqual(workflow.read_evidence(self.root, self.child)["child_start"],
                         {**original_start, "work_observed": True})
        self.adapter.set_state.assert_not_called()

    def test_unrelated_scope_evidence_does_not_prevent_first_no_code_start(self):
        """Read-only investigation before begin is not prior implementation or acceptance."""
        self.child = replace(self.child, id="9", state="Ready")
        self.parent.children = ["9"]
        self.adapter.get.side_effect = lambda ident: {"7": self.parent, "9": self.child}[ident]
        workflow.save_evidence(self.root, self.child, {"scope": "prior-investigation"})
        self.begin_ready_child()
        self.adapter.reset_mock()
        self.dispatch(["validate", "9", "--", "true"])
        self.assertEqual(self.dispatch(["finish", "9"])["state"], "Done")
        self.adapter.set_state.assert_called_once_with(self.child, "Done")

    def test_missing_start_cannot_be_recreated_by_resume(self):
        """Existing equal tips cannot prove how a child began after its evidence is lost."""
        workflow.evidence_path(self.root, self.child).unlink(missing_ok=True)
        self.dispatch(["begin", "8", "--resume"])
        self.dispatch(["validate", "8", "--", "true"])
        with self.assertRaisesRegex(AgentBoxError, "original work is unproven"):
            self.dispatch(["finish", "8"])
        self.adapter.set_state.assert_not_called()

    def test_adopting_remote_equal_tip_does_not_invent_no_code_start(self):
        """A published branch can already contain integrated work, even at the parent tip."""
        gw.git(self.root, "push", "origin", "ab/8-child")
        gw.git(self.root, "switch", "ab/7-parent")
        gw.git(self.root, "branch", "-D", "ab/8-child")
        workflow.evidence_path(self.root, self.child).unlink(missing_ok=True)
        self.dispatch(["begin", "8", "--resume"])
        self.dispatch(["validate", "8", "--", "true"])
        with self.assertRaisesRegex(AgentBoxError, "original work is unproven"):
            self.dispatch(["finish", "8"])
        self.adapter.set_state.assert_not_called()

class TransitionReadTests(LandingCase):

    def locked_task(self, ident):
        for purpose in ("review-budget", "work"):
            with self.assertRaisesRegex(AgentBoxError, f"Another local {purpose}"):
                options = {"task": ident} if purpose == "review-budget" else {}
                with workflow.lock(self.root, purpose, **options):
                    pass
        return self.parent

    def test_a_repeated_local_merge_reads_the_root_once_under_both_locks(self):
        """Routing and acceptance must consume the same locked root snapshot."""
        workflow.save_evidence(self.root, self.parent, self.saved)
        self.adapter.set_state.side_effect = AgentBoxError("tracker unavailable")
        with self.assertRaisesRegex(AgentBoxError, "tracker unavailable"):
            self.dispatch(["land", "7", "merge"])
        self.adapter.set_state.side_effect = None
        self.adapter.get.reset_mock()
        self.adapter.get.side_effect = self.locked_task
        with patch.object(workflow, "tree", wraps=workflow.tree) as tree, \
             patch.object(workflow, "scope", wraps=workflow.scope) as scope, \
             patch.object(gw, "git", wraps=gw.git) as git:
            self.assertEqual(self.dispatch(["land", "7", "merge"])["state"], "Done")
        self.adapter.get.assert_called_once_with("7")
        tree.assert_called_once()
        scope.assert_not_called()
        self.assertFalse(any(call.args[1:2] == ("merge",) for call in git.call_args_list))

    def test_a_repeated_github_merge_keeps_the_locked_root_refresh_after_network(self):
        """The routing snapshot cannot replace the acceptance read after remote queries."""
        from agent_box import github_review, github_workflow as github

        self.config.workflow.merge_mode = "github"
        self.config.credentials.github.token = True
        self.config.workflow.sync.policy = "always"
        workflow.save_evidence(self.root, self.parent, {**self.saved, "review": {"verdict": "PASS"}})
        events = []

        def read(ident):
            events.append("task")
            return self.locked_task(ident)

        def remote(*args):
            events.append("remote")
            return None

        self.adapter.get.side_effect = read
        merged = {"number": 9, "url": "https://github.com/o/r/pull/9", "state": "MERGED",
                  "headRefOid": gw.head_sha(self.root), "headRefName": "ab/7-parent",
                  "baseRefName": "main", "mergedAt": "2026-01-01T00:00:00Z",
                  "mergeCommit": {"oid": "merged"}}
        with patch.object(gw, "github_origin", return_value="o/r"), \
             patch.object(github, "find_pr", return_value=9), \
             patch.object(github, "view", return_value=merged), \
             patch.object(github_review, "paginate", return_value=[]), \
             patch.object(gw, "remote_branch_head", side_effect=remote), \
             patch.object(workflow, "tree", wraps=workflow.tree) as tree, \
             patch.object(workflow, "scope", wraps=workflow.scope) as scope:
            result = self.dispatch(["land", "7", "merge"])
        self.assertEqual(result["state"], "Done")
        self.assertEqual((result["plan_sync"]["status"], result["plan_sync"]["head"]),
                         ("REQUIRED", merged["headRefOid"]))
        self.assertEqual(events, ["task", "remote", "task"])
        tree.assert_called_once()
        scope.assert_called_once()
        self.adapter.set_state.assert_called_once_with(self.parent, "Done")

    def test_done_merge_and_cleanup_read_the_root_under_the_action_locks(self):
        """Done routing must obtain fresh lifecycle before inspecting or deleting refs."""
        gw.git(self.root, "switch", "main")
        gw.git(self.root, "merge", "--ff-only", "ab/7-parent")
        self.parent.state = "Done"
        self.adapter.get.side_effect = self.locked_task
        for action in ("merge", "cleanup"):
            self.adapter.get.reset_mock()
            with self.subTest(action=action):
                self.assertEqual(self.dispatch(["land", "7", action])["state"], "Done")
            self.adapter.get.assert_called_once_with("7")
        self.adapter.set_state.assert_not_called()

    def test_done_github_merge_recovers_a_missing_request_with_cleanup_disabled(self):
        """The merged PR supplies its source head even after the local task ref is gone."""
        from agent_box import github_workflow as github

        self.config.workflow.merge_mode = "github"
        self.config.credentials.github.token = True
        self.config.workflow.sync.policy = "always"
        self.parent.state = "Done"
        head = gw.head_sha(self.root)
        merged = {"number": 9, "state": "MERGED", "headRefOid": head, "headRefName": "ab/7-parent",
                  "baseRefName": "main", "mergedAt": "2026-01-01T00:00:00Z", "mergeCommit": {"oid": "merged"}}
        page = {"data": {"repository": {"pullRequests": {"nodes": [merged], "pageInfo": {"hasNextPage": False}}}}}
        with patch.object(gw, "effective_push_url", return_value="https://github.com/o/r.git"), \
             patch.object(github, "gh", side_effect=[AgentBoxError("GitHub unavailable"), [page], merged]) as gh:
            skipped = self.dispatch(["land", "7", "merge"])
            self.assertEqual(skipped["plan_sync"]["status"], "SKIPPED")
            self.assertIn("integration target's head", skipped["plan_sync"]["reason"])

            gw.git(self.root, "switch", "main")
            gw.git(self.root, "branch", "-D", "ab/7-parent")
            self.adapter.get.reset_mock()
            result = self.dispatch(["land", "7", "merge"])
        self.assertEqual((result["plan_sync"]["status"], result["plan_sync"]["head"]), ("REQUIRED", head))
        self.assertEqual([result["cleanup"][kind]["status"] for kind in ("local", "remote")], ["disabled", "disabled"])
        self.assertEqual([call.args[1:3] for call in gh.call_args_list], [("pr", "list"), ("api", "graphql"), ("pr", "view")])
        self.adapter.get.assert_called_once_with("7")
        self.adapter.set_state.assert_not_called()

    def test_local_merge_refuses_a_default_target_changed_after_reservation(self):
        """Changing origin/HEAD during landing cannot redirect the accepted merge to another ref."""
        workflow.save_evidence(self.root, self.parent, self.saved)
        with patch.object(gw, "tracking_base", side_effect=["main", "another-base"]), \
                self.assertRaisesRegex(AgentBoxError, "integration target changed"):
            self.dispatch(["land", "7", "merge"])
        self.adapter.set_state.assert_not_called()

    def test_merge_selects_its_route_from_the_lifecycle_at_lock_acquisition(self):
        """A lifecycle change before locking must select the corresponding recovery path."""
        from agent_box import branch_cleanup, local_workflow

        workflow.save_evidence(self.root, self.parent, self.saved)
        self.adapter.set_state.side_effect = AgentBoxError("tracker unavailable")
        with self.assertRaisesRegex(AgentBoxError, "tracker unavailable"):
            self.dispatch(["land", "7", "merge"])
        self.adapter.set_state.side_effect = None
        original_lock = workflow.lock
        for initial, fresh in (("In review", "Done"), ("Done", "In review")):
            self.parent.state = initial
            self.adapter.set_state.reset_mock()
            self.adapter.get.side_effect = lambda ident: replace(self.parent)

            @contextmanager
            def interleave(root, purpose, **options):
                if purpose == "work":
                    self.parent.state = fresh
                with original_lock(root, purpose, **options):
                    yield

            with self.subTest(initial=initial, fresh=fresh), \
                 patch.object(workflow, "lock", interleave), \
                 patch.object(branch_cleanup, "retry", wraps=branch_cleanup.retry) as done, \
                 patch.object(local_workflow, "operate", wraps=local_workflow.operate) as active:
                self.assertEqual(self.dispatch(["land", "7", "merge"])["state"], "Done")
            (done if fresh == "Done" else active).assert_called_once()
            (active if fresh == "Done" else done).assert_not_called()
            if fresh == "Done":
                self.adapter.set_state.assert_not_called()
            else:
                self.adapter.set_state.assert_called_once_with(self.parent, "Done")

    def test_task_alias_cannot_bypass_the_lock_for_finish_or_land_merge(self):
        """A qualified issue number cannot bypass a sync holding the canonical task lock."""
        alias = "owner/repo#7"
        self.adapter.get.side_effect = {alias: self.parent, self.parent.id: self.parent}.__getitem__
        workflow.save_evidence(self.root, self.parent, self.saved)
        base_head = gw.local_branch_head(self.root, "main")
        with workflow.task_lock(self.root, self.parent.id, "plan sync"):
            for arguments in (["finish", alias], ["land", alias, "merge"]):
                with self.subTest(arguments=arguments):
                    self.adapter.get.reset_mock()
                    with self.assertRaisesRegex(AgentBoxError, r"task 7 is held by task 7 \(plan sync\)"):
                        self.dispatch(arguments)
                    self.adapter.get.assert_called_once_with(alias)
            self.adapter.get.reset_mock()
            result = self.dispatch(["land", alias, "inspect"])
            self.assertEqual((result["resolved_from"], result["task"]), (alias, self.parent.id))
        self.assertEqual(gw.local_branch_head(self.root, "main"), base_head)
        self.adapter.set_state.assert_not_called()

    def test_finish_and_land_resolve_aliases_before_mutating_the_managed_checkout(self):
        """A qualified issue must use the accepted task's branch, evidence and locks."""
        self.parent.state = "In progress"
        user_checkout = self.move_parent_to_managed_worktree()
        checkout, self.root = self.root, user_checkout
        alias = "owner/repo#7"
        self.adapter.get.side_effect = {alias: self.parent, self.parent.id: self.parent}.__getitem__
        with patch.object(workflow, "_land_in_checkout", return_value={"task": "7"}) as opened:
            self.assertEqual(self.dispatch(["pr", alias, "--title", "Work", "--body-file", "body"])["canonical_id"], "7")
        self.assertEqual(opened.call_args.args[4].id, "7")
        for args, state in ((["finish", alias], "In review"), (["land", alias, "merge"], "Done")):
            with self.subTest(args=args):
                result = self.dispatch(args)
                self.assertEqual((result["resolved_from"], result["canonical_id"]), (alias, "7"))
                self.assertEqual((result["checkout"], result["state"]), (str(checkout), state))
                self.adapter.set_state.assert_called_with(self.parent, state)
                self.parent.state = state

    def test_land_inspect_routes_a_read_alias_to_the_managed_checkout(self):
        """A qualified reference can inspect its task without moving the user's checkout."""
        user_checkout = self.move_parent_to_managed_worktree()
        checkout = self.root
        self.root = user_checkout
        alias = "owner/repo#7"
        self.adapter.get.side_effect = {alias: self.parent, self.parent.id: self.parent}.__getitem__
        result = self.dispatch(["land", alias, "inspect"])
        self.assertEqual((result["task"], result["checkout"]), (self.parent.id, str(checkout)))
        self.assertEqual(gw.current_branch(user_checkout), "main")
        self.adapter.set_state.assert_not_called()

    def test_finish_and_local_land_have_one_locked_task_tree_scope_read(self):
        """Unused dispatch reads add round trips without making locked acceptance fresher."""
        workflow.save_evidence(self.root, self.parent, self.saved)
        self.adapter.get.side_effect = self.locked_task
        for arguments in (["finish", "7"], ["land", "7", "inspect"]):
            self.adapter.get.reset_mock()
            with self.subTest(arguments=arguments), \
                 patch.object(workflow, "tree", wraps=workflow.tree) as tree, \
                 patch.object(workflow, "evidence", wraps=workflow.evidence) as evidence:
                self.dispatch(arguments)
            self.adapter.get.assert_called_once_with("7")
            tree.assert_called_once()
            evidence.assert_called_once()
            self.assertEqual(evidence.call_args.args[:3], (self.root, self.parent, self.saved["scope"]))

    def test_github_pr_reuses_locked_tree_and_land_refreshes_after_network(self):
        """PR reads once; landing defers its full root/tree/scope until after network reads."""
        from agent_box import github_workflow as github

        child = Task("8", "1", "Child", state="Done", parent="7")
        self.parent.children = ["8"]
        self.adapter.get.side_effect = lambda ident: {"7": self.parent, "8": child}[ident]
        self.config.workflow.merge_mode = "github"
        self.config.credentials.github.token = True
        self.config.workflow.sync.policy = "always"
        self.saved["scope"] = workflow.scope(self.root, "main")
        self.saved["review"] = {"verdict": "PASS"}
        workflow.save_evidence(self.root, self.parent, self.saved)
        pr = {"number": 9, "url": "https://github.com/o/r/pull/9", "state": "OPEN", "isDraft": False,
              "mergeable": "MERGEABLE", "mergeStateStatus": "CLEAN", "headRefOid": gw.head_sha(self.root),
              "headRefName": "ab/7-parent", "baseRefName": "main", "statusCheckRollup": []}
        for arguments in (["pr", "7", "--title", "Parent", "--body-file", "/unused"],
                          ["land", "7", "inspect"], ["land", "7", "merge"]):
            self.adapter.get.reset_mock()
            with self.subTest(arguments=arguments), \
                 patch.object(gw, "github_origin", return_value="o/r"), \
                 patch.object(gw, "push_parent"), \
                 patch.object(github, "find_pr", return_value=9), \
                 patch.object(github, "view", side_effect=[pr, {**pr, "state": "MERGED",
                                                               "mergedAt": "2026-01-01T00:00:00Z",
                                                               "mergeCommit": {"oid": "merged"}}]), \
                 patch.object(github, "threads", return_value=[]), \
                 patch.object(github, "gh", return_value=[]), \
                 patch.object(workflow, "tree", wraps=workflow.tree) as tree, \
                 patch.object(workflow, "scope", wraps=workflow.scope) as scope:
                result = self.dispatch(arguments)
            merging = arguments[-1] == "merge"
            if merging:
                self.assertEqual((result["plan_sync"]["status"], result["plan_sync"]["head"]),
                                 ("REQUIRED", pr["headRefOid"]))
            else:
                self.assertNotIn("plan_sync", result)
            self.assertEqual(self.adapter.get.call_count, 2 if arguments[0] == "pr" else 5 if merging else 3)
            self.assertEqual(tree.call_count, 2 if merging else 1)
            self.assertEqual(scope.call_count, 2 if merging else 1)

    def test_validation_records_success_and_bounds_untracked_output_warning(self):
        """Test artifacts stay visible to the coordinator without becoming acceptance evidence."""
        command = [sys.executable, "-c", "from pathlib import Path; [Path(f'out-{i:02}').touch() for i in range(12)]"]
        result = self.dispatch(["validate", "7", "--", *command])
        warning, = result["warnings"]
        self.assertIn("untracked", warning)
        self.assertIn("out-00", warning)
        self.assertIn("2 more", warning)
        self.assertNotIn("out-11", warning)
        self.assertTrue((self.root / "out-11").exists())
        saved = workflow.read_evidence(self.root, self.parent)
        self.assertEqual(saved["scope"], self.saved["scope"])
        self.assertEqual(saved["validation"], {"command": command, "exit": 0})
        self.assertNotIn("warnings", saved)

    def test_validation_warns_only_for_untracked_submodule_output(self):
        """Git reports a dirty submodule for test output, source edits and a different commit alike."""
        source = self.root.parent / "module.git"
        gw.git(self.root, "clone", "--bare", self.root, source)
        gw.git(self.root, "-c", "protocol.file.allow=always", "submodule", "add", source, "module")
        gw.git(self.root, "commit", "-am", "Record submodule")
        module = self.root / "module"
        validate = ["validate", "7", "--"]
        command = [sys.executable, "-c", "from pathlib import Path; Path('module/report').touch()"]
        result = self.dispatch([*validate, *command])
        warning, = result["warnings"]
        self.assertIn("untracked", warning)
        self.assertIn("module", warning)
        saved = workflow.read_evidence(self.root, self.parent)
        self.assertEqual(saved["validation"], {"command": command, "exit": 0})

        (module / "report").unlink()
        with self.assertRaisesRegex(AgentBoxError, "changed tracked files.*module"):
            self.dispatch([*validate, sys.executable, "-c",
                           "from pathlib import Path; Path('module/change.py').write_text('edit')"])
        gw.git(module, "restore", "change.py")
        with self.assertRaisesRegex(AgentBoxError, "changed tracked files.*module"):
            self.dispatch([*validate, "git", "-C", "module", "-c", "user.name=Test", "-c",
                           "user.email=test@example.invalid", "commit", "--allow-empty", "-m", "Advance module"])
        # A failed rerun withdraws the earlier success and nothing else.
        del saved["validation"]
        self.assertEqual(workflow.read_evidence(self.root, self.parent), saved)

    def test_validation_reports_nonzero_exit_separately_from_tracked_changes(self):
        """A failed test and a successful command that edits the source need different repairs."""
        with self.assertRaisesRegex(AgentBoxError, "exit code 17"):
            self.dispatch(["validate", "7", "--", sys.executable, "-c", "raise SystemExit(17)"])
        with self.assertRaisesRegex(AgentBoxError, "changed tracked files.*change.py"):
            self.dispatch(["validate", "7", "--", "git", "rm", "change.py"])
        self.assertNotIn("validation", workflow.read_evidence(self.root, self.parent))

    def test_validation_compares_committed_code_before_and_after_the_command(self):
        """A command that commits or moves the base cannot record success for the code it did not test."""
        with self.assertRaisesRegex(AgentBoxError, "changed the committed code"):
            self.dispatch(["validate", "7", "--", "git", "commit", "--allow-empty", "-m", "during validation"])
        self.assertNotIn("validation", workflow.read_evidence(self.root, self.parent))
