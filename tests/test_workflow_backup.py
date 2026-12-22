"""Task backups preserve committed heads without changing the workflow's acceptance gates."""
import subprocess
import sys
import tempfile
from contextlib import redirect_stderr
from unittest.mock import patch

from agent_box import git_workflow as gw, workflow
from agent_box.errors import AgentBoxError
from agent_box.tracker.core import Task
from workflow_fixtures import LandingCase, clone, origin_path


class TaskBackupTests(LandingCase):
    def setUp(self):
        super().setUp()
        self.origin = origin_path(self.temporary.name)
        self.config.workflow.auto_push = True
        self.config.workflow.sync.policy = "off"
        self.adapter.set_state.side_effect = self.set_state

    @staticmethod
    def set_state(task, state):
        task.state = state
        return task

    def add_child(self):
        self.parent.state = "In progress"
        self.parent.children = ["8"]
        child = Task("8", "1", "Child", state="In progress", assignees=["1"],
                     parent="7", description="- [x] accepted")
        self.adapter.get.side_effect = {"7": self.parent, "8": child}.__getitem__
        gw.git(self.root, "switch", "-c", "ab/8-child")
        gw.git(self.root, "commit", "--allow-empty", "-m", "child work")
        return child

    def validate_at_origin(self, task, *, exit_code=0):
        head = gw.head_sha(self.root)
        branch = gw.current_branch(self.root)
        command = (
            "import subprocess, sys\n"
            "live = subprocess.check_output(['git', '-C', sys.argv[1], 'rev-parse', sys.argv[2]], text=True).strip()\n"
            "assert live == sys.argv[3], live\n"
            "raise SystemExit(int(sys.argv[4]))"
        )
        return self.dispatch(["validate", task.id, "--", sys.executable, "-c", command,
                              str(self.origin), f"refs/heads/{branch}", head, str(exit_code)])

    def reject_task_pushes(self, *, reject_parent_only=False, message=""):
        hook = self.origin / "hooks/pre-receive"
        pattern = "refs/heads/ab/7-parent" if reject_parent_only else "refs/heads/ab/*"
        hook.write_text("#!/bin/sh\nwhile read -r old new ref; do\n"
                        f"  case \"$ref\" in {pattern}) echo '{message}' >&2; exit 1;; esac\ndone\n")
        hook.chmod(0o755)

    def test_validate_publishes_exact_parent_and_child_before_checks_in_both_modes(self):
        """The command itself can read the exact head, including when a check later fails."""
        for mode in ("local", "github"):
            with self.subTest(mode=mode):
                self.config.workflow.merge_mode = mode
                gw.git(self.root, "commit", "--allow-empty", "-m", f"work in {mode} mode")
                result = self.validate_at_origin(self.parent)
                self.assertEqual(result["backup"], {"status": "published", "head": gw.head_sha(self.root)})
        child = self.add_child()
        for mode in ("local", "github"):
            with self.subTest(mode=mode):
                self.config.workflow.merge_mode = mode
                gw.git(self.root, "commit", "--allow-empty", "-m", f"child work in {mode} mode")
                head = gw.head_sha(self.root)
                with self.assertRaisesRegex(AgentBoxError, rf"exit code 23.*backup.*published.*{head}"):
                    self.validate_at_origin(child, exit_code=23)
                self.assertEqual(gw.local_branch_head(self.origin, "ab/8-child"), head)

    def test_disabled_backups_leave_validation_and_finish_local(self):
        """Disabling auto-push keeps both unfinished branch refs off origin."""
        child = self.add_child()
        self.config.workflow.auto_push = False
        self.assertNotIn("backup", self.dispatch(["validate", child.id, "--", "true"]))
        self.assertNotIn("backup", self.dispatch(["finish", child.id]))
        self.assertEqual(gw.remote_branches(self.root, "ab/*"), {})

    def test_validation_on_a_retained_done_branch_does_not_restore_its_backup(self):
        """Remote-only cleanup leaves a local branch that can still be checked without republishing."""
        branch = self.info["branch"]
        self.config.workflow.cleanup_remote_branches = True
        self.validate_at_origin(self.parent)
        self.dispatch(["land", self.parent.id, "merge"])
        self.assertEqual(self.parent.state, "Done")
        gw.git(self.root, "switch", branch)
        result = self.dispatch(["validate", self.parent.id, "--", "true"])
        self.assertNotIn("backup", result)
        self.assertEqual(gw.remote_branches(self.root, branch), {})

    def test_unreachable_origin_warns_without_failing_validation(self):
        """An unreachable checkpoint destination does not invalidate a successful check."""
        gw.git(self.root, "remote", "set-url", "origin", str(self.origin.with_name("missing.git")))
        result = self.dispatch(["validate", self.parent.id, "--", "true"])
        self.assertEqual(result["validation"]["exit"], 0)
        self.assertEqual(result["backup"]["status"], "failed")
        self.assertIn("does not appear to be a git repository", result["backup"]["reason"])
        self.assertTrue(any("backup" in warning for warning in result["warnings"]))
        self.assertNotIn("backup", workflow.read_evidence(self.root, self.parent))

    def test_missing_origin_is_a_quiet_skip_when_the_base_is_known(self):
        """The retained local base is enough to validate in a repository with no origin configured."""
        gw.git(self.root, "config", "--remove-section", "remote.origin")
        result = self.dispatch(["validate", self.parent.id, "--", "true"])
        self.assertEqual(result["backup"]["status"], "skipped")
        self.assertNotIn("warnings", result)

    def test_failed_validation_prints_warning_when_backup_was_rejected(self):
        """The caller still sees a backup failure when validation produces only an error."""
        self.reject_task_pushes()
        with tempfile.TemporaryFile(mode="w+") as stderr, redirect_stderr(stderr):
            with self.assertRaisesRegex(AgentBoxError, "exit code 17.*backup.*failed.*pre-receive hook declined"):
                self.dispatch(["validate", self.parent.id, "--", sys.executable, "-c", "raise SystemExit(17)"])
            stderr.seek(0)
            self.assertIn("backup", stderr.read())
        self.assertEqual(gw.remote_branches(self.root, "ab/*"), {})

    def test_validation_timeout_reports_the_published_backup(self):
        """A timed-out check still reports the verified head it left on origin."""
        head = gw.head_sha(self.root)
        command = ["validation-fixture"]
        run = subprocess.run

        def time_out(args, *positional, **kwargs):
            if args == command:
                self.assertEqual(gw.local_branch_head(self.origin, self.info["branch"]), head)
                raise subprocess.TimeoutExpired(args, kwargs["timeout"])
            return run(args, *positional, **kwargs)

        with patch.object(subprocess, "run", side_effect=time_out):
            with self.assertRaisesRegex(AgentBoxError, rf"timed out.*backup.*published.*{head}"):
                self.dispatch(["validate", self.parent.id, "--", *command])

    def test_validation_refusals_report_the_published_backup(self):
        """A zero exit does not save acceptance for changed files or refs, but the backup remains visible."""
        branch = self.info["branch"]
        for command, refusal in (
            (["git", "rm", "change.py"], "changed tracked files"),
            (["git", "commit", "--allow-empty", "-m", "move task head"], "changed the committed code or base"),
            (["git", "branch", "-f", "main", "HEAD"], "changed the committed code or base"),
        ):
            with self.subTest(command=command):
                gw.git(self.root, "commit", "--allow-empty", "-m", "work before validation")
                head = gw.head_sha(self.root)
                with self.assertRaisesRegex(AgentBoxError, refusal) as caught:
                    self.dispatch(["validate", self.parent.id, "--", *command])
                gw.git(self.root, "restore", "--source=HEAD", "--staged", "--worktree", "change.py")
                error = caught.exception
                self.assertIs(type(error), AgentBoxError)
                message = "\n".join([str(error), *getattr(error, "__notes__", ())])
                self.assertEqual(message.count(f"Task branch backup for {branch} published: {head}"), 1)
                self.assertNotIn("validation", workflow.read_evidence(self.root, self.parent))
                self.assertEqual(gw.local_branch_head(self.origin, branch), head)

    def test_evidence_write_failure_reports_the_published_backup(self):
        """A full disk loses the validation record, not the fact that origin holds the work."""
        head = gw.head_sha(self.root)
        with patch.object(workflow, "save_evidence", side_effect=OSError(28, "No space left on device")):
            with self.assertRaises(OSError) as caught:
                self.dispatch(["validate", self.parent.id, "--", "git", "--version"])
        self.assertIn(f"published: {head}", "\n".join(caught.exception.__notes__))

    def test_backup_preserves_an_unfetched_branch_in_the_same_task_namespace(self):
        """A different title containing a Unicode separator still identifies a single competing ref."""
        task_branch = self.info["branch"]
        other_branch = "ab/7-original\u2028title"
        other = clone(self.temporary.name)
        gw.git(other, "switch", "-c", other_branch)
        gw.git(other, "commit", "--allow-empty", "-m", "independent task work")
        foreign = gw.head_sha(other)
        gw.git(other, "push", "origin", other_branch)
        self.assertEqual(gw.branch_refs(self.root, other_branch), [])

        result = self.dispatch(["validate", self.parent.id, "--", "true"])

        self.assertEqual(result["validation"]["exit"], 0)
        self.assertEqual(result["backup"]["status"], "failed")
        for branch in (task_branch, other_branch):
            self.assertIn(branch, result["backup"]["reason"])
        self.assertIn(result["backup"]["reason"], result["warnings"][0])
        self.assertEqual(gw.local_branch_head(self.origin, other_branch), foreign)
        self.assertIsNone(gw.local_branch_head(self.origin, task_branch, required=False))

    def test_malformed_remote_ref_row_is_a_workflow_error(self):
        """Corrupt ref output uses the error type that callers can handle as advice."""
        with patch.object(gw, "_remote_git", return_value="row without a tab\n"):
            with self.assertRaisesRegex(AgentBoxError, "Cannot read live origin refs: malformed ref record"):
                gw.remote_task_refs(self.root, str(self.origin), "ab/7-")

    def test_rejected_backup_reports_a_bounded_reason_without_url_credentials(self):
        """A bare origin can reject a push and echo a credential-bearing URL in its diagnostic."""
        self.reject_task_pushes(message="Branch policy rejected https://hook-user:hook-secret@example.invalid/"
                               "repo?token=query-secret " + "x" * 1000)
        result = self.dispatch(["validate", self.parent.id, "--", "true"])
        reason = result["backup"]["reason"]
        self.assertIn("pre-receive hook declined", reason)
        self.assertIn("Branch policy rejected", reason)
        self.assertLess(len(reason), 350)
        for credential in ("hook-user", "hook-secret", "query-secret"):
            self.assertNotIn(credential, reason)
            self.assertNotIn(credential, " ".join(result["warnings"]))

    def test_reset_cannot_roll_back_a_newer_origin_backup(self):
        """A newer origin tip remains protected even when it appears in this branch's reflog."""
        branch = self.info["branch"]
        gw.git(self.root, "commit", "--allow-empty", "-m", "backed-up work")
        newer = self.validate_at_origin(self.parent)["backup"]["head"]
        gw.git(self.root, "reset", "--hard", "HEAD^")
        result = self.dispatch(["validate", self.parent.id, "--", "true"])
        self.assertEqual(result["validation"]["exit"], 0)
        self.assertEqual(result["backup"]["status"], "failed")
        self.assertIn("ahead", result["backup"]["reason"])
        self.assertEqual(gw.local_branch_head(self.origin, branch), newer)

    def test_rebased_own_backup_is_replaced_and_foreign_head_is_preserved(self):
        """Only a former tip of this branch authorizes replacing a divergent backup."""
        branch = self.info["branch"]
        old = self.validate_at_origin(self.parent)["backup"]["head"]
        gw.git(self.root, "switch", "main")
        gw.git(self.root, "commit", "--allow-empty", "-m", "base advance")
        gw.git(self.root, "switch", branch)
        gw.git(self.root, "rebase", "main")
        rebased = self.validate_at_origin(self.parent)["backup"]["head"]
        self.assertNotEqual(rebased, old)
        self.assertFalse(gw._is_ancestor(self.root, old, rebased))

        other = clone(self.temporary.name)
        gw.git(other, "switch", "-c", branch)
        gw.git(other, "commit", "--allow-empty", "-m", "independent remote work")
        foreign = gw.head_sha(other)
        gw.git(other, "push", f"--force-with-lease=refs/heads/{branch}:{rebased}", "origin", branch)
        gw.git(self.root, "fetch", "origin")
        result = self.dispatch(["validate", self.parent.id, "--", "true"])
        self.assertEqual(result["backup"]["status"], "failed")
        self.assertIn("Preserving origin branch head", result["backup"]["reason"])
        self.assertEqual(gw.local_branch_head(self.origin, branch), foreign)

    def test_absence_lease_preserves_a_branch_created_after_live_read(self):
        """A newly created remote ref wins the race even when its head is an ancestor."""
        branch = self.info["branch"]
        base = gw.local_branch_head(self.origin, "main")
        push = gw.push_task_heads

        def create_then_push(root, url, branches):
            gw.git(self.origin, "update-ref", f"refs/heads/{branch}", base)
            return push(root, url, branches)

        with patch.object(gw, "push_task_heads", side_effect=create_then_push):
            result = self.dispatch(["validate", self.parent.id, "--", "true"])
        self.assertEqual(result["backup"]["status"], "failed")
        self.assertEqual(gw.local_branch_head(self.origin, branch), base)

    def test_finish_and_landing_clean_up_the_backups_with_live_proof(self):
        """A published parent proves child cleanup even before the origin base includes it."""
        child = self.add_child()
        self.config.workflow.cleanup_local_branches = True
        self.config.workflow.cleanup_remote_branches = True
        origin_base = gw.local_branch_head(self.origin, "main")
        self.validate_at_origin(child)
        head = gw.head_sha(self.root)
        finished = self.dispatch(["finish", child.id])
        self.assertEqual(finished["backup"], {"status": "published", "head": head})
        self.assertEqual(finished["cleanup"]["remote"]["status"], "deleted")
        self.assertEqual(gw.local_branch_head(self.origin, "main"), origin_base)
        self.assertEqual(gw.remote_branches(self.root, "ab/*"), {self.info["branch"]: head})

        self.assertEqual(self.validate_at_origin(self.parent)["backup"]["status"], "up-to-date")
        self.dispatch(["finish", self.parent.id])
        landed = self.dispatch(["land", self.parent.id, "merge"])
        self.assertEqual(landed["cleanup"]["remote"]["status"], "deleted")
        self.assertEqual(gw.local_branch_head(self.origin, "main"), head)
        self.assertEqual(gw.remote_branches(self.root, "ab/*"), {})

    def test_finish_keeps_remote_child_until_live_origin_proves_integration(self):
        """A rejected parent push and a misleading tracking ref cannot authorize child deletion."""
        child = self.add_child()
        child_branch = gw.current_branch(self.root)
        head = gw.head_sha(self.root)
        self.config.workflow.cleanup_remote_branches = True
        self.reject_task_pushes(reject_parent_only=True)
        self.validate_at_origin(child)
        gw.git(self.root, "update-ref", f"refs/remotes/origin/{self.info['branch']}", head)
        finished = self.dispatch(["finish", child.id])
        self.assertEqual(finished["state"], "Done")
        self.assertEqual(finished["backup"]["status"], "failed")
        self.assertEqual(finished["cleanup"]["remote"]["status"], "error")
        self.assertEqual(gw.local_branch_head(self.origin, child_branch), head)

        self.dispatch(["validate", self.parent.id, "--", "true"])
        self.dispatch(["finish", self.parent.id])
        landed = self.dispatch(["land", self.parent.id, "merge"])
        self.assertEqual(landed["cleanup"]["descendants"][0]["remote"]["status"], "deleted")
        self.assertEqual(gw.local_branch_head(self.origin, "main"), head)

    def test_github_finish_without_integration_backs_up_parent(self):
        """Git transport suffices for an advisory parent backup without GitHub integration."""
        child = self.add_child()
        self.config.workflow.merge_mode = "github"
        self.config.workflow.cleanup_remote_branches = True
        self.validate_at_origin(child)
        finished = self.dispatch(["finish", child.id])
        self.assertEqual(finished["backup"]["status"], "published")
        self.assertEqual(gw.local_branch_head(self.origin, self.info["branch"]), finished["integrated_head"])
        self.assertEqual(finished["cleanup"]["remote"]["status"], "deleted")

    def test_github_finish_preserves_remote_child_if_parent_backup_is_rejected(self):
        """With advisory publication, a local integration alone cannot release the child's remote copy."""
        child = self.add_child()
        branch = gw.current_branch(self.root)
        head = gw.head_sha(self.root)
        self.config.workflow.merge_mode = "github"
        self.config.workflow.cleanup_remote_branches = True
        self.reject_task_pushes(reject_parent_only=True)
        self.validate_at_origin(child)
        finished = self.dispatch(["finish", child.id])
        self.assertEqual(finished["state"], "Done")
        self.assertEqual(finished["backup"]["status"], "failed")
        self.assertEqual(finished["cleanup"]["remote"]["status"], "error")
        self.assertEqual(gw.local_branch_head(self.origin, branch), head)

    def test_child_inspect_begin_and_resume_report_conflicting_parent_drift(self):
        """Parent drift adds advice while acceptance and continuation remain against the parent."""
        child = self.add_child()
        gw.git(self.root, "switch", "main")
        (self.root / "change.py").write_text("value = 2\n")
        gw.git(self.root, "add", "change.py")
        gw.git(self.root, "commit", "-m", "conflicting base change")
        gw.git(self.root, "switch", "ab/8-child")
        with patch.object(gw, "_query_origin", side_effect=AssertionError("inspect queried origin")):
            inspected = self.dispatch(["inspect", child.id])
        self.assertTrue(inspected["acceptance"]["available"])
        with patch.object(workflow, "claim", return_value=(child, False)):
            begun = self.dispatch(["begin", child.id, "--resume"])
            resumed = self.dispatch(["resume", child.id])
        for result in (inspected, begun, resumed):
            self.assertEqual(result["integration_target"], self.info["branch"])
            change = result["parent_base_change"]
            self.assertEqual((change["status"], change["base"]), ("diverged", "main"))
            self.assertEqual(change["preview"]["paths"], ["'change.py'"])
            self.assertIn(change["message"], result["warnings"])

    def test_local_child_advice_uses_fetched_base_without_changing_local_acceptance(self):
        """The fetched default can reveal conflicts while the local default still governs landing."""
        child = self.add_child()
        local_base = gw.local_branch_head(self.root, "main")
        other = clone(self.temporary.name)
        (other / "change.py").write_text("value = 2\n")
        gw.git(other, "add", "change.py")
        gw.git(other, "commit", "-m", "conflicting origin change")
        fetched_base = gw.head_sha(other)
        gw.git(other, "push", "origin", "main")
        gw.git(self.root, "fetch", "origin")

        with patch.object(workflow, "claim", return_value=(child, False)):
            with patch.object(gw, "_remote_git", side_effect=AssertionError("queried origin for advice")):
                inspected = self.dispatch(["inspect", child.id])
                begun = self.dispatch(["begin", child.id, "--resume"])
            resumed = self.dispatch(["resume", child.id])
        self.assertTrue(inspected["acceptance"]["available"])
        for result in (inspected, begun, resumed):
            self.assertEqual(result["integration_target"], self.info["branch"])
            change = result["parent_base_change"]
            self.assertEqual((change["status"], change["base_head"]), ("diverged", fetched_base))
            self.assertEqual(change["preview"]["paths"], ["'change.py'"])
            self.assertIn("Fetched origin/main", change["message"])
            self.assertIn(change["message"], result["warnings"])
        parent = self.dispatch(["inspect", self.parent.id])
        self.assertIsNone(parent["base_change"])
        self.assertEqual(parent["integration_target_head"], local_base)

    def test_local_child_advice_falls_back_when_parent_contains_fetched_base(self):
        """A fetched tip already in the parent must not hide conflicts with the local landing base."""
        other = clone(self.temporary.name)
        gw.git(other, "commit", "--allow-empty", "-m", "advance origin")
        gw.git(other, "push", "origin", "main")
        gw.git(self.root, "fetch", "origin")
        gw.git(self.root, "merge", "--no-edit", "origin/main")
        gw.git(self.root, "switch", "main")
        (self.root / "change.py").write_text("value = 2\n")
        gw.git(self.root, "add", "change.py")
        gw.git(self.root, "commit", "-m", "conflicting local base change")
        local_base = gw.head_sha(self.root)
        gw.git(self.root, "switch", self.info["branch"])
        child = self.add_child()

        with patch.object(workflow, "claim", return_value=(child, False)):
            for command in (["inspect", child.id], ["begin", child.id, "--resume"], ["resume", child.id]):
                with self.subTest(command=command):
                    result = self.dispatch(command)
                    self.assertEqual(result["integration_target"], self.info["branch"])
                    change = result["parent_base_change"]
                    self.assertEqual((change["status"], change["base_head"]), ("diverged", local_base))
                    self.assertEqual(change["preview"]["paths"], ["'change.py'"])
                    self.assertIn(change["message"], result["warnings"])

    def test_local_conflicts_outrank_fetched_advice(self):
        """An origin advance, even a conflicting one, must not hide the paths that will block the local landing."""
        (self.root / "shared.py").write_text("value = 1\n")
        gw.git(self.root, "add", "shared.py")
        gw.git(self.root, "commit", "-m", "parent work")
        other = clone(self.temporary.name)
        (other / "shared.py").write_text("value = 2\n")
        gw.git(other, "add", "shared.py")
        gw.git(other, "commit", "-m", "conflicting origin change")
        gw.git(other, "push", "origin", "main")
        gw.git(self.root, "fetch", "origin")
        gw.git(self.root, "switch", "main")
        (self.root / "change.py").write_text("value = 2\n")
        gw.git(self.root, "add", "change.py")
        gw.git(self.root, "commit", "-m", "conflicting local base change")
        local_base = gw.head_sha(self.root)
        gw.git(self.root, "switch", self.info["branch"])
        child = self.add_child()

        change = self.dispatch(["inspect", child.id])["parent_base_change"]
        self.assertEqual(change["base_head"], local_base)
        self.assertEqual(change["preview"]["paths"], ["'change.py'"])
