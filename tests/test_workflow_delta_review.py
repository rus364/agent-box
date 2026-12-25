"""Economical review: after an applied round, new commits are judged by their delta from its head."""
import json
import shlex
import subprocess
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from agent_box import git_workflow as gw
from agent_box import role_tools, workflow
from agent_box.config import Config
from agent_box.errors import AgentBoxError
from agent_box.tracker.core import TrackerError
from workflow_fixtures import BINDING, WorkflowCase, answer, candidate, install_profiles, managed_runner, routing_session


class DeltaReviewTests(WorkflowCase):

    def setUp(self):
        super().setUp()
        self.config.workflow.review.incremental = "LOW"
        self.commit("change.py", 300)

    def commit(self, path, lines, message="work"):
        target = self.root / path
        target.parent.mkdir(parents=True, exist_ok=True)
        previous = target.read_text() if target.exists() else ""
        target.write_text(previous + "".join(f"line {len(previous)} {n}\n" for n in range(lines)))
        gw.git(self.root, "add", path)
        gw.git(self.root, "commit", "-m", message)

    def reviewed(self, text):
        self.native_round()
        result = self.native_result(text)
        self.assertEqual(result["reconciliation"]["status"], "applied")
        return result["round"]

    def budget_used(self):
        return workflow.read_review_budget(self.root, BINDING, self.task, 3)["used"]

    def move_base(self, path="base-only", *, rebase=False):
        branch = gw.current_branch(self.root)
        gw.git(self.root, "switch", "main")
        self.commit(path, 1, "base movement")
        gw.git(self.root, "switch", branch)
        if rebase:
            gw.git(self.root, "rebase", "main")
        else:
            gw.git(self.root, "merge", "--no-edit", "main")

    def test_clean_merge_and_later_rebase_carry_original_pass_through_local_landing(self):
        """The accepted tree follows successive base advances, but each integration needs its own validation."""
        self.config.workflow.merge_mode, self.config.workflow.auto_push = "local", False
        self.task.description = "## Acceptance\n- [x] requirement"
        self.config.workflow.review.max_rounds = 1
        self.run_workflow("validate", "1", "--", "true")
        original = gw.head_sha(self.root)
        source = self.reviewed("Verdict: PASS")
        for rebase in (False, True):
            self.move_base(rebase=rebase)
            inspected = self.run_workflow("inspect", "1")
            review = inspected["review"]
            self.assertFalse(review["required"])
            self.assertIsNone(review["delta"])
            self.assertIsNone(review["independent_verdict"])
            self.assertEqual((review["carried"]["round"], review["carried"]["head"]), (source, original))
            self.assertIn(source, review["outcome"])
            self.assertIsNone(inspected["validation"])
            self.assertIn("workflow validate 1", inspected["next_step"])
            self.assertNotIn("review", inspected["next_step"])
            self.assertEqual(self.run_workflow("review", "1")["carried"], review["carried"])
            self.assertEqual(self.budget_used(), 1)
            with self.assertRaisesRegex(AgentBoxError, "validate"):
                self.run_workflow("finish", "1")
            self.run_workflow("validate", "1", "--", "true")
        self.assertEqual(self.run_workflow("finish", "1")["state"], "In review")
        self.task.state = "In review"
        self.assertEqual(self.run_workflow("land", "1", "inspect")["review"]["carried"]["round"], source)
        self.assertEqual(self.run_workflow("land", "1", "merge")["state"], "Done")

    def test_threshold_carries_only_the_accepted_fix_and_rechecks_policy(self):
        """The old review covers the small fix only while it still qualifies for the threshold."""
        source = self.reviewed("Verdict: NEEDS_WORK\n- [LOW] change.py:1 — typo")
        self.commit("change.py", 1)
        self.run_workflow("review", "1")
        accepted = gw.head_sha(self.root)
        self.move_base(rebase=True)
        carried = self.run_workflow("inspect", "1")["review"]["carried"]
        self.assertEqual((carried["round"], carried["head"], carried["threshold"]), (source, accepted, True))
        self.config.workflow.review.incremental = "off"
        self.assertTrue(self.run_workflow("inspect", "1")["review"]["required"])

    def test_a_delta_counts_lines_and_sensitive_paths_but_not_files(self):
        """A fix with its test is two files; only its size or a sensitive path makes it worth a round."""
        review = self.config.workflow.review
        review.max_files = 2
        self.config.workflow.review.sensitive_paths = ["guarded/*"]
        for path in ("second.py", "third.py"):
            self.commit(path, 1)
        self.assertIn("changed files 3 >= max_files 2", self.run_workflow("inspect", "1")["review"]["reasons"])
        self.reviewed("Verdict: NEEDS_WORK\n- [LOW] change.py:1 — typo")
        for path in ("change.py", "second.py", "third.py"):
            self.commit(path, 1)
        accepted = gw.head_sha(self.root)
        self.assertFalse(self.run_workflow("inspect", "1")["review"]["required"])
        for path, lines, reason in ("guarded/rule", 1, "sensitive path"), ("change.py", review.max_lines, "changed lines"):
            with self.subTest(path=path):
                self.commit(path, lines)
                found = self.run_workflow("inspect", "1")["review"]
                self.assertTrue(found["required"])
                self.assertIn(reason, " ".join(found["reasons"]))
                gw.git(self.root, "reset", "--hard", accepted)

    def test_extra_edit_and_retiring_round_both_prevent_carry(self):
        """Resetting to a mechanical merge after another round opens must not revive the old PASS."""
        self.reviewed("Verdict: PASS")
        self.move_base()
        merged = gw.head_sha(self.root)
        self.commit("change.py", 1)
        self.assertIn("Extra edits", " ".join(self.run_workflow("inspect", "1")["review"]["reasons"]))
        self.assertNotIn("focused", self.native_round())
        gw.git(self.root, "reset", "--hard", merged)
        review = self.run_workflow("inspect", "1")["review"]
        self.assertTrue(review["required"])
        self.assertIn("retired", " ".join(review["reasons"]))
        self.assertEqual(self.budget_used(), 1)

    def test_resolved_conflict_never_counts_as_a_mechanical_merge(self):
        """Even keeping the reviewed file verbatim required a human conflict decision."""
        self.reviewed("Verdict: PASS")
        gw.git(self.root, "switch", "main")
        self.commit("change.py", 1)
        gw.git(self.root, "switch", "ab/1-task")
        gw.git(self.root, "merge", "--no-edit", "-Xours", "main")
        review = self.run_workflow("inspect", "1")["review"]
        self.assertTrue(review["required"])
        self.assertIn("conflicts", " ".join(review["reasons"]))
        self.assertNotIn("focused", self.native_round())

    def test_reverted_base_is_compared_by_net_trees_but_a_rewind_is_not_a_new_base(self):
        """A revert commit keeps ancestry, while a target reset behind the fork changes the original scope."""
        self.move_base()
        self.reviewed("Verdict: PASS")
        gw.git(self.root, "switch", "main")
        self.commit("change.py", 1)
        gw.git(self.root, "revert", "--no-edit", "HEAD")
        gw.git(self.root, "switch", "ab/1-task")
        gw.git(self.root, "merge", "--no-edit", "main")
        self.assertIn("carried", self.run_workflow("inspect", "1")["review"])
        gw.git(self.root, "branch", "-f", "main", "main~3")
        review = self.run_workflow("inspect", "1")["review"]
        self.assertTrue(review["required"])
        self.assertIn("backwards", " ".join(review["reasons"]))

    def test_overlap_respects_ignores_unless_the_path_is_sensitive(self):
        """Identical additions still touch the same path even when the new task diff is empty."""
        self.reviewed("Verdict: PASS")
        gw.git(self.root, "switch", "main")
        gw.git(self.root, "restore", "--source=ab/1-task", "--staged", "--worktree", "change.py")
        gw.git(self.root, "commit", "-m", "sibling adds the same file")
        gw.git(self.root, "switch", "ab/1-task")
        gw.git(self.root, "merge", "--no-edit", "main")
        self.assertTrue(self.run_workflow("inspect", "1")["review"]["required"])
        self.config.workflow.review.ignored_paths = ["change.py"]
        self.assertIn("carried", self.run_workflow("inspect", "1")["review"])
        self.config.workflow.review.sensitive_paths = ["change.py"]
        self.assertEqual(self.native_round()["focused"]["overlap"], ["change.py"])

    def test_overlap_patch_follows_a_base_rename_of_the_file_edited_by_the_task(self):
        """Filtering to the old name alone would show a deletion and hide where the edit now lives."""
        self.move_base("old.py")
        self.commit("old.py", 1)
        self.reviewed("Verdict: PASS")
        gw.git(self.root, "switch", "main")
        gw.git(self.root, "mv", "old.py", "new.py")
        self.commit("unrelated", 2, "rename and unrelated work")
        gw.git(self.root, "switch", "ab/1-task")
        gw.git(self.root, "merge", "--no-edit", "main")

        opened = self.native_round()
        self.assertEqual(opened["focused"]["overlap"], ["old.py"])
        directory = self.delegation_input(opened).parent
        delta = (directory / "delta.diff").read_text()
        self.assertIn("rename from old.py\nrename to new.py", delta)
        self.assertNotIn("unrelated", delta)
        self.assertIn("old.py\tnew.py", (directory / "delta-paths.txt").read_text())

    def test_git_without_write_tree_requires_a_whole_review(self):
        """An unsupported plumbing command proves neither conflict freedom nor tree equality."""
        self.reviewed("Verdict: PASS")
        self.move_base()
        run = gw._run

        def old_git(args, *positional, **options):
            if "merge-tree" in args:
                return subprocess.CompletedProcess(args, 129, b"", b"unknown option")
            return run(args, *positional, **options)

        with patch.object(gw, "_run", side_effect=old_git):
            review = self.run_workflow("inspect", "1")["review"]
            self.assertTrue(review["required"])
            self.assertIn("--write-tree", " ".join(review["reasons"]))
            self.assertNotIn("focused", self.native_round())

    def test_unsafe_merge_configuration_and_expired_or_foreign_results_cannot_carry(self):
        """No local driver, expired receipt or changed binding may vouch for a new commit."""
        self.reviewed("Verdict: PASS")
        self.move_base()
        gw.git(self.root, "config", "merge.custom.driver", "false")
        self.assertIn("merge settings", " ".join(self.run_workflow("inspect", "1")["review"]["reasons"]))
        gw.git(self.root, "config", "--unset", "merge.custom.driver")
        with patch.object(workflow.review_results, "MAX_AGE", -1):
            self.assertIn("expired", " ".join(self.run_workflow("inspect", "1")["review"]["reasons"]))
        with patch.object(workflow.Binding, "load", return_value=workflow.Binding(
                BINDING.provider, BINDING.server, BINDING.project, recursive=True)):
            self.assertTrue(self.run_workflow("inspect", "1")["review"]["required"])

    def test_expired_voluntary_pass_does_not_block_finish_after_a_small_edit(self):
        """Receipt expiry cannot add a review requirement to a below-threshold edit on the same base."""
        self.config.workflow.merge_mode, self.config.workflow.auto_push = "local", False
        self.config.workflow.review.max_lines = 1000
        self.task.description = "## Acceptance\n- [x] requirement"
        self.native_round("--whole-diff")
        passed = self.native_result()
        self.assertEqual(passed["reconciliation"]["status"], "applied")
        self.commit("change.py", 1)

        with patch.object(workflow.review_results, "MAX_AGE", -1):
            validation = self.run_workflow("validate", "1", "--", "true")
            self.assertEqual(validation["validation"]["exit"], 0)
            review = self.run_workflow("inspect", "1")["review"]
            self.assertIn("expired", review["receipt_loss"])
            self.assertFalse(review["required"])
            self.assertEqual(self.run_workflow("finish", "1")["state"], "In review")

    def test_fix_after_base_move_uses_the_mechanical_baseline_and_carries_findings_in_required_reading(self):
        """A sibling's work must not hide or inflate a fix, and a focused PASS accepts the whole head."""
        source = self.reviewed("Verdict: NEEDS_WORK\n- [HIGH] change.py:1 — Missing bounds check")
        self.move_base(rebase=True)
        self.commit("change.py", 2)
        self.commit("tests/test_new.py", 150)
        self.config.workflow.review.max_lines = 1000
        self.config.workflow.review.max_files = 10
        self.assertTrue(self.run_workflow("inspect", "1")["review"]["required"])
        self.review_brief.write_text("Added a bounds check and a regression test.")
        opened = self.native_round("--brief", str(self.review_brief))
        directory = self.delegation_input(opened).parent
        prompt = (directory / "handoff.txt").read_text()
        manifest = json.loads((directory / "manifest.json").read_text())
        self.assertEqual(opened["focused"]["source"]["round"], source)
        self.assertIn("previous-findings.md", [item["name"] for item in manifest["required_reading"]["sources"]])
        self.assertIn("Missing bounds check", (directory / "previous-findings.md").read_text())
        self.assertIn("Added a bounds check", prompt)
        self.assertIn("whether the delta introduces defects", prompt)
        delta = (directory / "delta.diff").read_text()
        self.assertIn("test_new.py", delta)
        self.assertNotIn("base-only", delta)
        self.assertNotIn("+line 0 299", delta)
        self.assertIn("+line 0 299", (directory / "full.diff").read_text())
        self.assertEqual(manifest["navigation"]["files"], 2)
        result = self.native_result()
        self.assertEqual(result["focused"], opened["focused"])
        self.assertEqual(self.run_workflow("review-result", "1")["focused"], opened["focused"])
        self.assertFalse(directory.exists())
        self.run_workflow("validate", "1", "--", "true")
        self.assertEqual(self.run_workflow("finish", "1")["state"], "In review")

    def test_empty_fix_delta_still_requires_the_incoming_base_rename(self):
        """The new name alone can trigger overlap, and an empty delta has no inventory rows to deliver."""
        self.move_base("old.py")
        self.config.workflow.review.ignored_paths = ["old.py"]
        gw.git(self.root, "mv", "old.py", "new.py")
        gw.git(self.root, "commit", "-m", "task rename")
        self.reviewed("Verdict: NEEDS_WORK\n- [HIGH] change.py:1 — Check limits")
        gw.git(self.root, "switch", "main")
        gw.git(self.root, "mv", "old.py", "new.py")
        gw.git(self.root, "commit", "-m", "sibling rename")
        gw.git(self.root, "switch", "ab/1-task")
        gw.git(self.root, "merge", "--no-edit", "main")

        opened = self.native_round()
        self.assertEqual(opened["focused"]["overlap"], ["new.py"])
        directory = self.delegation_input(opened).parent
        self.assertEqual((directory / "delta.diff").read_bytes(), b"")
        overlap = (directory / "base-overlap.diff").read_text()
        self.assertIn("rename from old.py\nrename to new.py", overlap)
        reading = {}
        descriptor = json.loads((directory / "descriptor.json").read_bytes())
        workflow.read_delegation_input(self.root, descriptor, required_reads=reading)
        self.check_overlap_required(directory, reading)

    def check_overlap_required(self, directory, reading):
        private = self.report.parent
        for entry in [*sorted(directory.glob("page-*.txt")), directory / "delta-paths.txt", directory / "delta.diff"]:
            if content := entry.read_text():
                role_tools.record_delivery(private, reading, entry.name, content)
        self.assertFalse(role_tools.reading_delivered(private, reading))
        overlap = directory / "base-overlap.diff"
        role_tools.record_delivery(private, reading, overlap.name, overlap.read_text())
        self.assertTrue(role_tools.reading_delivered(private, reading))

    def test_managed_fallback_reuses_the_pending_native_fix_scope_and_findings(self):
        """Reserving the native attempt retired the source ID, but the fallback still owes the same review."""
        findings = "Verdict: NEEDS_WORK\n- [HIGH] change.py:1 — Check limits\n- [MEDIUM] change.py:2 — Missing cleanup"
        self.config.workflow.review.dismiss = "MEDIUM"
        self.commit("shared.py", 1)
        source = self.reviewed(findings)
        reason = "The context manager releases the resource."
        self.dismiss(2, reason)
        self.move_base("shared.py")
        self.commit("change.py", 1)
        self.config.workflow.review.models.append(candidate("codex", "fallback", "high"))
        install_profiles(self.config)

        def reviewer(route, role, root, prompt, **kwargs):
            package, = kwargs["read_paths"]
            self.assertIn("whether the delta introduces defects", prompt)
            self.assertEqual((package / "previous-findings.md").read_text(), findings)
            self.assertIn(reason, (package / "previous-dismissals.md").read_text())
            self.assertEqual((package / "delta.diff").read_bytes(), delta)
            self.check_overlap_required(package, route["assignment"]["required_reads"])
            return answer()

        with routing_session("claude"), patch.object(workflow, "run", side_effect=managed_runner(reviewer)):
            opened = self.native_round()
            self.assertEqual(opened["focused"]["source"]["round"], source)
            delta = (self.delegation_input(opened).parent / "delta.diff").read_bytes()
            result = self.run_workflow(*shlex.split(opened["fallback_command"])[2:])
        self.assertEqual(result["focused"], opened["focused"])
        self.assertEqual(result["reconciliation"]["status"], "applied")
        self.assertEqual(self.budget_used(), 2)

    def test_managed_fallback_keeps_a_whole_round_and_refuses_a_moved_scope(self):
        """A retry below the policy threshold still owes the whole review requested for that exact head."""
        self.config.workflow.review.models.append(candidate("codex", "fallback", "high"))
        install_profiles(self.config)
        self.config.workflow.review.max_lines = 1000
        self.config.workflow.review.max_files = 10
        with routing_session("claude"), patch.object(workflow, "run", return_value=answer()) as run:
            opened = self.native_round("--whole-diff")
            result = self.run_workflow("review", "1", "--managed", f"--round={opened['round']}")
            self.assertEqual(result["verdict"], "PASS")
            self.assertNotIn("focused", result)
            opened = self.native_round("--whole-diff")
            self.commit("change.py", 1)
            with self.assertRaisesRegex(AgentBoxError, "No native fallback"):
                self.run_workflow(*shlex.split(opened["fallback_command"])[2:])
            run.assert_called_once()

    def test_unreadable_prior_findings_restore_whole_review_without_truncation(self):
        """An oversized prior report must not block opening a round or silently lose part of a finding."""
        self.reviewed("Verdict: NEEDS_WORK\n- [HIGH] change.py:1 — Check limits\n" + "details " * 1024)
        self.commit("change.py", 1)
        with patch.object(workflow, "REVIEW_READING_MAX_BYTES", 4096):
            opened = self.native_round()
        self.assertNotIn("focused", opened)
        self.assertFalse((self.delegation_input(opened).parent / "previous-findings.md").exists())

    def test_accumulated_fixes_restore_whole_review_after_one_third(self):
        """Each fix alone fits, but measuring from the previous focused round would miss drift."""
        findings = "Verdict: NEEDS_WORK\n- [HIGH] change.py:1 — Check limits"
        source = self.reviewed(findings)
        self.commit("change.py", 60)
        self.assertEqual(self.native_round()["focused"]["whole_round"], source)
        self.native_result(findings)
        self.commit("change.py", 41)
        self.assertNotIn("focused", self.native_round())

    def test_many_rounds_of_another_task_preserve_readable_findings_and_focused_reuse(self):
        """A busy task cannot evict a quiet task's findings and force a full review of its fix."""
        findings = "Verdict: NEEDS_WORK\n- [HIGH] change.py:1 — Check limits"
        source = self.reviewed(findings)
        other = SimpleNamespace(id="2")
        identity = {"binding": workflow.review_binding(BINDING), "task": other.id,
                    "repository": workflow.repository_family_key(self.root)}
        for number in range(workflow.review_results.MAX_FILES + 1):
            descriptor = {**identity, "delegation": f"busy-{number}"}
            workflow.store_review_result(self.root, BINDING, other, descriptor, {}, "native")

        saved = self.run_workflow("review-result", "1")
        self.assertEqual(saved["round"], source)
        self.assertIn("Check limits", Path(saved["result_path"]).read_text())
        self.commit("change.py", 1)
        self.assertEqual(self.native_round()["focused"]["whole_round"], source)

    def test_many_focused_rounds_preserve_the_whole_diff_round_on_disk_and_in_the_index(self):
        """Each fix still uses the original comparison after intermediate rounds fill the task history."""
        findings = "Verdict: NEEDS_WORK\n- [HIGH] change.py:1 — Check limits"
        self.config.workflow.review.max_rounds = 5
        with patch.object(workflow.review_results, "MAX_FILES", 3):
            whole = self.reviewed(findings)
            for _ in range(3):
                self.commit("change.py", 1)
                self.assertEqual(self.native_round()["focused"]["whole_round"], whole)
                self.native_result(findings)
            records = workflow.read_review_state(self.root, BINDING, self.task)["results"]
            self.assertEqual((len(records), records[0]["round"]), (3, whole))
            self.assertEqual(self.run_workflow("review-result", "1", "--round=" + whole)["round"], whole)
            self.commit("change.py", 1)
            self.assertEqual(self.native_round()["focused"]["whole_round"], whole)

    def test_missing_indexed_receipt_explains_lookup_and_whole_diff_fallback(self):
        """Missing findings name the reason and a recovery command before the next full review."""
        findings = "Verdict: NEEDS_WORK\n- [HIGH] change.py:1 — Check limits"
        whole = self.reviewed(findings)
        self.commit("change.py", 1)
        self.assertEqual(self.native_round()["focused"]["whole_round"], whole)
        focused = self.native_result(findings)
        path = self.run_workflow("review-result", "1", "--round=" + whole)["result_path"]
        Path(path).unlink()

        error = r"Review result is missing .*workflow review 1 --whole-diff"
        with self.assertRaisesRegex(AgentBoxError, error):
            self.run_workflow("review-result", "1", "--round=" + whole)
        self.assertEqual(self.run_workflow("review-result", "1")["round"], focused["round"])
        self.commit("change.py", 1)
        opened = self.native_round()
        self.assertNotIn("focused", opened)
        self.assertRegex(opened["receipt_loss"], error)
        self.assertIn(whole, opened["receipt_loss"])

    def test_missing_anchor_index_entry_does_not_trigger_review_on_the_same_base(self):
        """A lost whole-diff index entry explains why focus is unavailable even when review is optional."""
        findings = "Verdict: NEEDS_WORK\n- [HIGH] change.py:1 — Check limits"
        whole = self.reviewed(findings)
        self.commit("change.py", 1)
        self.assertEqual(self.native_round()["focused"]["whole_round"], whole)
        self.native_result(findings)
        state = workflow.read_review_state(self.root, BINDING, self.task)
        state["results"] = [record for record in state["results"] if record["round"] != whole]
        workflow.save_review_state(self.root, BINDING, self.task, state)
        self.config.workflow.review.max_lines = 1000
        self.commit("change.py", 1)

        result = self.native_round()
        self.assertNotIn("launch", result)
        self.assertEqual(result["review"]["verdict"], "SKIPPED")
        self.assertIn("missing from the index", result["receipt_loss"])
        self.assertIn(whole, result["receipt_loss"])

    def test_new_production_path_or_inconclusive_result_restores_whole_review(self):
        """A patch outside the original task or without actionable findings needs a fresh assessment."""
        self.reviewed("Verdict: NEEDS_WORK\n- [HIGH] change.py:1 — Check limits")
        self.commit("new.py", 1)
        self.assertNotIn("focused", self.native_round())
        self.native_result("Verdict: INCONCLUSIVE")
        self.commit("change.py", 2)
        self.assertNotIn("focused", self.native_round())

    def test_explicit_whole_diff_overrides_both_focus_and_the_incremental_exemption(self):
        """An explicit review should launch even if the two-line fix could finish without it."""
        self.reviewed("Verdict: NEEDS_WORK\n- [LOW] change.py:1 — Typo")
        self.commit("change.py", 2)
        opened = self.native_round("--whole-diff")
        self.assertNotIn("focused", opened)
        self.assertNotIn("previous-findings.md", self.delegation_input(opened).read_text())

    def test_a_two_line_fix_of_low_findings_is_accepted_by_the_delta_threshold(self):
        """Task 408's case: fixing a LOW finding must not cost a paid round because the whole diff is large."""
        round_id = self.reviewed("Verdict: NEEDS_WORK\n\n- [LOW] change.py:1 — typo\n")
        self.commit("change.py", 2, "fix typo")
        result = self.run_workflow("review", "1")
        self.assertIn(f"delta threshold of round {round_id}", result["outcome"])
        self.assertEqual((result["delta"]["files"], result["delta"]["lines"], result["delta"]["reasons"]), (1, 2, []))
        self.assertEqual(self.budget_used(), 1)
        self.assertNotIn("review", workflow.evidence(self.root, self.task, workflow.scope(self.root, "main")))
        inspected = self.run_workflow("inspect", "1")["review"]
        self.assertFalse(inspected["required"])
        self.assertTrue(inspected["reasons"], "the whole diff still exceeds the thresholds")
        self.assertEqual(inspected["delta"]["round"], round_id)
        self.assertIsNone(inspected["independent_verdict"], "the outcome is not a PASS")
        self.assertEqual(workflow.review_blockers(self.config.workflow.review, [self.task], ["change.py"], 302,
                                                  {"delta_review": inspected["delta"]}), [])

    def test_finish_and_local_landing_accept_the_delta_and_show_its_round(self):
        """The outcome gates completion like a PASS would, and landing reports which round it rests on."""
        self.config.workflow.merge_mode, self.config.workflow.auto_push = "local", False
        self.task.description = "## Acceptance\n- [x] requirement"
        round_id = self.reviewed("Verdict: NEEDS_WORK\n\n- [LOW] change.py:1 — typo\n")
        self.commit("change.py", 2, "fix typo")
        self.run_workflow("validate", "1", "--", "true")
        self.assertEqual(self.run_workflow("finish", "1")["state"], "In review")
        self.task.state = "In review"
        inspected = self.run_workflow("land", "1", "inspect")
        self.assertEqual((inspected["blockers"], inspected["review"]["delta"]["round"]), ([], round_id))
        self.assertIsNone(inspected["review"]["verdict"])
        self.assertEqual(self.run_workflow("land", "1", "merge")["state"], "Done")

    def dismiss(self, number, reason="The caller already validates this value.", *flags):
        return self.run_workflow("review-dismiss", "1", "--finding", str(number), "--reason", reason, *flags)

    def test_dismissing_a_medium_accepts_the_same_head_and_carries_through_landing(self):
        """A recorded reason releases an empty delta without changing the sealed NEEDS_WORK result."""
        self.config.workflow.merge_mode, self.config.workflow.auto_push = "local", False
        self.task.description = "## Acceptance\n- [x] requirement"
        self.run_workflow("validate", "1", "--", "true")
        source = self.reviewed("Verdict: NEEDS_WORK\n- [MEDIUM] change.py:1 — Missing validation")
        report = self.run_workflow("review-result", "1")
        self.assertEqual(report["numbered_findings"], [
            {"number": 1, "severity": "MEDIUM", "location": "change.py:1", "text": "Missing validation"}])
        receipt = Path(report["result_path"]).read_bytes()
        settings = self.config.workflow.review
        settings.dismiss = "MEDIUM"
        result = self.dismiss(1, "Existing caller validates.", f"--round={source}")
        self.assertFalse(result["review_required"])
        self.assertEqual(result["remaining_findings"], [])
        self.assertIn("workflow finish 1", result["next_step"])
        self.dismiss(1, "The caller checks bounds before opening the file.")
        inspected = self.run_workflow("inspect", "1")
        self.assertEqual(inspected["configuration"]["dismiss"], "MEDIUM")
        self.assertEqual(inspected["review"]["dismiss"], "MEDIUM")
        self.assertEqual(inspected["review"]["independent_verdict"], "NEEDS_WORK")
        self.assertEqual(inspected["review"]["delta"]["lines"], 0)
        self.assertIn("workflow finish 1", inspected["next_step"])
        [entry] = inspected["review"]["dismissals"]
        self.assertEqual((entry["round"], entry["number"], entry["severity"], entry["reason"]),
                         (source, 1, "MEDIUM", "The caller checks bounds before opening the file."))
        journal = self.adapter.comment.call_args.args[1]
        for part in (source, "[MEDIUM]", "change.py:1", entry["reason"]):
            self.assertIn(part, journal)
        self.assertEqual(Path(report["result_path"]).read_bytes(), receipt)
        self.assertEqual(self.budget_used(), 1)
        for policy, labels, dismiss in (("always", [], "MEDIUM"), ("auto", [settings.label], "MEDIUM"),
                                         ("auto", [], "LOW"), ("auto", [], "off")):
            with self.subTest(policy=policy, labels=labels, dismiss=dismiss):
                settings.policy, self.task.labels, settings.dismiss = policy, labels, dismiss
                self.assertTrue(self.run_workflow("inspect", "1")["review"]["required"])
        settings.dismiss = "MEDIUM"
        self.move_base(rebase=True)
        carried = self.run_workflow("inspect", "1")["review"]["carried"]
        self.assertEqual((carried["round"], carried["threshold"]), (source, True))
        settings.dismiss = "off"
        self.assertTrue(self.run_workflow("inspect", "1")["review"]["required"])
        settings.dismiss = "MEDIUM"
        self.run_workflow("validate", "1", "--", "true")
        self.assertEqual(self.run_workflow("finish", "1")["state"], "In review")
        self.task.state = "In review"
        self.assertEqual(self.run_workflow("land", "1", "merge")["state"], "Done")

    def test_dismissal_and_incremental_thresholds_independently_gate_followup_commits(self):
        """A permitted dismissal can release a small fix, and larger severities still count."""
        self.reviewed("Verdict: NEEDS_WORK\n- [LOW] change.py:1 — Typo\n- [MEDIUM] change.py:2 — Limits")
        self.commit("change.py", 2)
        with self.assertRaisesRegex(AgentBoxError, "dismiss is off"):
            self.dismiss(1)
        settings = self.config.workflow.review
        settings.dismiss = "LOW"
        result = self.dismiss(1)
        self.assertTrue(result["review_required"])
        self.assertEqual([item["number"] for item in result["remaining_findings"]], [2])
        with self.assertRaisesRegex(AgentBoxError, "MEDIUM.*reviewer.*workflow approve"):
            self.dismiss(2)
        settings.dismiss = "MEDIUM"
        self.assertFalse(self.dismiss(2)["review_required"])
        delta = self.run_workflow("review", "1")["delta"]
        self.assertEqual((delta["lines"], delta["dismissed"]), (2, [1, 2]))
        self.native_round("--whole-diff")
        self.native_result("Verdict: NEEDS_WORK\n- [HIGH] change.py:3 — Data loss\n- [CRITICAL] change.py:4 — Corruption")
        for number, severity in ((1, "HIGH"), (2, "CRITICAL")):
            with self.subTest(severity=severity), self.assertRaisesRegex(AgentBoxError, f"{severity}.*reviewer.*workflow approve"):
                self.dismiss(number)

    def test_next_focused_and_whole_assignments_carry_reasons_and_each_result_starts_fresh(self):
        """Two rounds can number the same finding independently while the handoff retains the prior decision."""
        self.config.workflow.review.dismiss = "MEDIUM"
        report = "Verdict: NEEDS_WORK\n- [MEDIUM] change.py:1 — Limits\n- [MEDIUM] change.py:2 — Validation"
        source = self.reviewed(report)
        reason = "The limit is applied in the caller."
        self.dismiss(1, reason)
        self.commit("change.py", 1)
        opened = self.native_round()
        directory = self.delegation_input(opened).parent
        self.assertEqual(opened["focused"]["source"]["round"], source)
        self.assertIn(reason, (directory / "previous-dismissals.md").read_text())
        self.assertIn("previous-dismissals.md", (directory / "handoff.txt").read_text())
        with self.assertRaisesRegex(AgentBoxError, "latest applied NEEDS_WORK"):
            self.dismiss(1)
        self.assertNotIn("dismissals", self.native_result(report))
        # The owner still sees the earlier decision, although it no longer counts.
        self.assertEqual([(item["round"], item["reason"]) for item in self.run_workflow("inspect", "1")["review"]["dismissals"]],
                         [(source, reason)])
        with self.assertRaisesRegex(AgentBoxError, "matching latest applied"):
            self.dismiss(1, reason, f"--round={source}")
        self.dismiss(2, "Validation runs at the public entry point.")
        whole = self.native_round("--whole-diff")
        self.assertNotIn("focused", whole)
        note = self.delegation_input(whole).with_name("previous-dismissals.md").read_text()
        self.assertIn("Validation runs at the public entry point.", note)
        self.assertNotIn(reason, note)

    def test_dismissal_refuses_unusable_rounds_settings_and_number_or_reason(self):
        """Only a valid decision on a live finding can change review state or its journal."""
        settings = self.config.workflow.review
        settings.dismiss = "LOW"
        with self.assertRaisesRegex(AgentBoxError, "latest applied NEEDS_WORK"):
            self.dismiss(1)
        self.reviewed("Verdict: PASS")
        with self.assertRaisesRegex(AgentBoxError, "latest applied NEEDS_WORK"):
            self.dismiss(1)
        self.reviewed("Verdict: NEEDS_WORK\n- [LOW] change.py:1 — Typo")
        with self.assertRaisesRegex(AgentBoxError, "non-empty --reason"):
            self.dismiss(1, "  ")
        with self.assertRaisesRegex(AgentBoxError, r"Unknown finding 2.*1 \[LOW\]"):
            self.dismiss(2)
        settings.incremental = "off"
        with self.assertRaisesRegex(AgentBoxError, "incremental enabled"):
            self.dismiss(1)
        settings.incremental, settings.final_review = "LOW", True
        settings.final_reviewer = settings.models[0].copy()
        with self.assertRaisesRegex(AgentBoxError, "Final review off"):
            self.dismiss(1)
        settings.final_review = False
        self.move_base(rebase=True)
        with self.assertRaisesRegex(AgentBoxError, "stale or superseded"):
            self.dismiss(1)
        self.adapter.comment.assert_not_called()

    def test_a_failed_journal_write_cannot_grant_acceptance(self):
        """A dismissal must have a visible reason before it can release the current head."""
        self.config.workflow.review.dismiss = "LOW"
        source = self.reviewed("Verdict: NEEDS_WORK\n- [LOW] change.py:1 — Typo")
        with patch.object(self.adapter, "comment", side_effect=TrackerError("service unavailable")):
            with self.assertRaisesRegex(AgentBoxError, "Journal write.*could not be confirmed"):
                self.dismiss(1)
        review = self.run_workflow("inspect", "1")["review"]
        self.assertTrue(review["required"])
        self.assertNotIn("dismissals", review)
        self.assertFalse(self.dismiss(1, "The spelling follows the public API.", f"--round={source}")["review_required"])

    def test_numbered_high_finding_cannot_be_cleared_by_a_small_followup_commit(self):
        """A LOW bullet cannot conceal a HIGH numbered finding from the incremental ceiling."""
        self.reviewed("Verdict: NEEDS_WORK\n- [LOW] change.py:1 — typo\n1. [HIGH] change.py:2 — wrong result")
        self.commit("change.py", 1, "fix typo")
        inspected = self.run_workflow("inspect", "1")["review"]
        self.assertEqual((inspected["required"], inspected["delta"]), (True, None))

    def test_a_hidden_high_finding_cannot_authorize_a_small_followup(self):
        """A malformed native answer must leave no receipt for the incremental gate."""
        self.check_hidden_finding("- <strong>[HIGH]</strong> change.py:2 — wrong result")

    def test_trailing_location_cannot_hide_a_high_finding_from_the_delta_gate(self):
        """A small fix to the LOW issue says nothing about the remaining concurrent write."""
        self.check_hidden_finding("- High: concurrent updates overwrite saved work (change.py:51)")

    def test_explicit_severity_cannot_be_dropped_from_the_delta_gate(self):
        """A severity field in a malformed bullet still prevents accepting just the typo fix."""
        self.check_hidden_finding("- [Severity: HIGH] change.py:51 — concurrent updates overwrite saved work")

    def test_standalone_severity_cannot_authorize_the_reviewed_head(self):
        """A contradictory PASS leaves acceptance outstanding even before any follow-up commit."""
        self.native_round()
        self.check_refused("Verdict: PASS\n- **Severity:** HIGH\n  change.py:51 — wrong account selected")
        inspected = self.run_workflow("inspect", "1")["review"]
        self.assertEqual((inspected["required"], inspected["independent_verdict"], self.budget_used()), (True, None, 0))

    def test_joined_findings_cannot_lower_the_incremental_ceiling(self):
        """A lost newline cannot turn a mixed report into approval after only the LOW fix."""
        self.check_hidden_finding("- [HIGH] change.py:31 — missing authorization check", separator=". ")

    def test_colon_after_a_joined_source_cannot_lower_the_incremental_ceiling(self):
        """A malformed separator cannot turn a numbered HIGH finding into LOW evidence."""
        self.check_hidden_finding("2. [HIGH] auth.py:31: Missing check", separator=" ")

    def test_missing_joined_location_cannot_lower_the_incremental_ceiling(self):
        """An explicit HIGH bullet must not disappear when the reviewer omits its source."""
        self.check_hidden_finding("2. [HIGH] Deployment overwrites live settings.", separator=" ")

    def test_missing_first_location_cannot_borrow_the_high_findings_line_number(self):
        """The next bullet's path cannot turn a malformed LOW into an eligible receipt."""
        self.check_hidden_finding("- [LOW] ui.py — typo. 2. [HIGH] auth.py:31 — wrong account selected")

    def test_linked_caption_cannot_hide_a_joined_finding_from_the_incremental_gate(self):
        """The caption alone can carry the line number of the second defect."""
        self.check_hidden_finding("- [HIGH] [change.py:31](https://example.com/change.py) — wrong account", separator=". ")

    def test_joined_bold_field_cannot_hide_an_outstanding_high_finding(self):
        """Emphasis around the entire field must not make a small unrelated edit eligible."""
        self.check_hidden_finding("- **Severity: HIGH** change.py:23 — missing check", separator=". ")

    def test_wrapped_second_finding_cannot_lower_the_incremental_ceiling(self):
        """Folding a line between a label and its location does not erase a reported problem."""
        self.check_hidden_finding("- [HIGH]\n  change.py:31 — wrong account selected", separator=". ")

    def test_duplicate_severity_field_cannot_be_recorded_as_a_location(self):
        """An apparent LOW followed by a HIGH field cannot qualify for incremental acceptance."""
        self.check_hidden_finding("- [LOW] **Severity: HIGH** change.py:12 — wrong account selected")

    def check_refused(self, text):
        """The reviewer may restate the answer once; repeating it ends the round, and neither records a verdict."""
        self.assertIn("malformed finding", self.native_result(text)["repair"])
        self.assertIsNone(self.run_workflow("inspect", "1")["review"]["independent_verdict"])
        with self.assertRaisesRegex(AgentBoxError, "malformed finding"):
            self.native_result(text)

    def check_hidden_finding(self, finding, separator="\n"):
        self.native_round()
        self.check_refused("Verdict: NEEDS_WORK\n- [LOW] change.py:1 — typo" + separator + finding)
        self.commit("change.py", 1, "fix typo")
        inspected = self.run_workflow("inspect", "1")["review"]
        self.assertEqual((inspected["required"], inspected["delta"], self.budget_used()), (True, None, 0))

    def test_a_finding_above_the_level_requires_a_round_whatever_the_delta(self):
        """The setting bounds what may stay unreviewed; a HIGH finding's fix is exactly what review must see."""
        self.reviewed("Verdict: NEEDS_WORK\n\n- [HIGH] change.py:1 — unbounded\n- [LOW] change.py:2 — typo\n")
        self.commit("change.py", 2, "fix")
        self.assertIsNone(self.run_workflow("inspect", "1")["review"]["delta"])
        self.assertIn("round", self.run_workflow("review", "1", "--native"))
        self.config.workflow.review.incremental = "CRITICAL"
        self.native_result("Verdict: NEEDS_WORK\n\n- [CRITICAL] change.py:1 — still unbounded\n")
        self.commit("change.py", 2, "fix again")
        self.assertFalse(self.run_workflow("inspect", "1")["review"]["required"], "CRITICAL sets no restriction")

    def test_a_delta_that_touches_a_sensitive_path_or_exceeds_a_threshold_requires_a_round(self):
        """The delta passes the same triggers as a whole diff, so small steps cannot hide risky ones."""
        self.reviewed("Verdict: PASS\n\nReviewed.\n")
        self.commit("auth/token.py", 1, "sensitive")
        inspected = self.run_workflow("inspect", "1")["review"]
        self.assertTrue(inspected["required"])
        self.assertIn("sensitive path auth/token.py", " ".join(inspected["delta"]["reasons"]))
        blockers = workflow.review_blockers(self.config.workflow.review, [self.task], ["change.py"], 301,
                                            {"delta_review": inspected["delta"]})
        self.assertIn("still triggers review", blockers[0])
        self.assertIn("round", self.run_workflow("review", "1", "--native"))

    def test_local_submodule_ignores_cannot_waive_review_of_a_sensitive_pointer(self):
        """The checkout, incremental gate, recorded landing scope and sync all need the same gitlink."""
        from agent_box import plan_sync
        from workflow_fixtures import repository
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            child = repository(tmp, remote=False)
            gw.git(self.root, "-c", "protocol.file.allow=always", "submodule", "add", child, "auth/adapter")
            gw.git(self.root, "commit", "-am", "Add adapter")
            self.reviewed("Verdict: PASS")
            base = gw.head_sha(self.root)
            gw.git(self.root, "config", "diff.ignoreSubmodules", "all")
            gw.git(self.root, "config", "submodule.auth/adapter.ignore", "all")
            gw.git(self.root / "auth/adapter", "-c", "user.name=Test", "-c", "user.email=test@example.invalid",
                   "commit", "--allow-empty", "-m", "New adapter")
            self.assertFalse(gw._worktree_clean(self.root))
            with self.assertRaisesRegex(AgentBoxError, "clean working tree"):
                gw.require_clean(self.root)
            gw.git(self.root, "add", "auth/adapter")
            gw.git(self.root, "commit", "-m", "Advance adapter")
            inspected = self.run_workflow("inspect", "1")["review"]
            self.assertTrue(inspected["required"])
            self.assertIn("sensitive path auth/adapter", " ".join(inspected["delta"]["reasons"]))
            head = gw.head_sha(self.root)
            saved = workflow.evidence(self.root, self.task, workflow.scope_fingerprint(head, base))
            saved.update(head=head, base_head=base, validation={"exit": 0})
            workflow.save_evidence(self.root, self.task, saved)
            self.assertTrue(workflow.acceptance_reasons(self.root, self.config.workflow.review, [self.task],
                                                        saved, head, task_id=self.task.id))
            sync = self.config.workflow.sync
            sync.policy, sync.paths = "auto", ["auth/*"]
            self.assertTrue(plan_sync.decision(self.root, self.task, sync, "after")[0])

    def test_the_delta_adds_up_from_the_reviewed_head_not_from_the_last_accepted_one(self):
        """Accepting one small step must not reset the baseline for the next."""
        self.config.workflow.review.max_lines = 10
        self.reviewed("Verdict: PASS\n\nReviewed.\n")
        self.commit("change.py", 6, "first step")
        self.assertFalse(self.run_workflow("inspect", "1")["review"]["required"])
        self.commit("change.py", 6, "second step")
        inspected = self.run_workflow("inspect", "1")["review"]
        self.assertEqual((inspected["required"], inspected["delta"]["lines"]), (True, 12))

    def test_off_and_a_task_without_its_own_rounds_judge_the_whole_diff(self):
        """Off keeps the previous behaviour, and a parent's first review is of its whole diff."""
        self.assertIsNone(self.run_workflow("inspect", "1")["review"]["delta"])
        self.assertIn("round", self.run_workflow("review", "1", "--native"))
        self.native_result()
        self.commit("change.py", 2, "small")
        self.config.workflow.review.incremental = "off"
        inspected = self.run_workflow("inspect", "1")["review"]
        self.assertEqual((inspected["required"], inspected["delta"]), (True, None))
        self.assertIn("round", self.run_workflow("review", "1", "--native"))

    def test_a_round_that_was_not_applied_or_inconclusive_gives_no_baseline(self):
        """A stale verdict describes other code, and INCONCLUSIVE established nothing."""
        self.native_round()
        self.commit("change.py", 1, "during review")
        self.assertEqual(self.native_result()["reconciliation"]["status"], "stale")
        self.commit("change.py", 1, "after")
        self.assertIsNone(self.run_workflow("inspect", "1")["review"]["delta"])
        self.reviewed("Verdict: INCONCLUSIVE\n\nCould not run it.\n")
        self.commit("change.py", 1, "after inconclusive")
        self.assertIsNone(self.run_workflow("inspect", "1")["review"]["delta"])

    def test_a_result_of_another_round_or_task_gives_no_baseline(self):
        """The index names a receipt; the receipt must describe this task's own round, as review-result also checks."""
        self.reviewed("Verdict: PASS\n\nReviewed.\n")
        self.commit("change.py", 2, "small")
        state = workflow.read_review_state(self.root, BINDING, self.task)
        self.assertIsNotNone(self.run_workflow("inspect", "1")["review"]["delta"])
        state["results"][-1]["round"] = "another-round"
        workflow.save_review_state(self.root, BINDING, self.task, state)
        self.assertIsNone(self.run_workflow("inspect", "1")["review"]["delta"])

    def test_the_setting_is_validated_and_kept_across_save(self):
        """Severity names are exact, so a lowercase level cannot silently turn the mode off."""
        config = Config.from_dict({"workflow": {"review": {"incremental": "MEDIUM"}}})
        self.assertEqual((config.workflow.review.incremental, config.workflow.validate()), ("MEDIUM", []))
        self.assertEqual(Config().workflow.review.incremental, "off")
        invalid = Config.from_dict({"workflow": {"review": {"incremental": "low"}}})
        self.assertTrue(any("incremental" in error for error in invalid.workflow.validate()))


if __name__ == "__main__":
    unittest.main()
