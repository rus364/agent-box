"""A prior PASS cannot authorize landing work that has since been reopened."""
import unittest
from agent_box import workflow
from agent_box.tracker.core import Task
from workflow_fixtures import LandingCase


def approval(commit, *, login="maintainer", kind="User"):
    """One entry of the reviews endpoint: a person's APPROVED review of that commit."""
    return {"user": {"login": login, "type": kind}, "state": "APPROVED", "commit_id": commit}


class MergeAcceptanceTests(unittest.TestCase):
    def setUp(self):
        # These unit tests isolate PR/ref identity; scope acceptance, which reads
        # the real diff, is exercised below against temporary Git repositories.
        from unittest.mock import patch
        for name, value in (("scope", "current"),
                            ("evidence", {"scope": "current", "validation": {"exit": 0},
                                          "review": {"verdict": "PASS"}}),
                            ("integrated_parent", False), ("diff_stats", ([], 0))):
            patcher = patch.object(workflow, name, return_value=value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_the_pull_request_is_looked_up_on_github_not_read_from_a_comment(self):
        """A stored number let tracker text decide which PR the workflow lands."""
        from unittest.mock import patch
        from pathlib import Path
        from agent_box import github_workflow as github
        from agent_box.errors import AgentBoxError
        rows = [{"number": 9, "state": "OPEN"}, {"number": 4, "state": "CLOSED"}]
        with patch.object(github, "gh", return_value=rows) as command:
            self.assertEqual(github.find_pr(Path("/tmp"), "o/r", "ab/task", "main"), 9)
        arguments = command.call_args.args
        self.assertIn("--head", arguments)
        self.assertEqual(arguments[arguments.index("--head") + 1], "ab/task")
        with patch.object(github, "gh", return_value=[{"number": 12, "state": "MERGED"}]):
            self.assertEqual(github.find_pr(Path("/tmp"), "o/r", "ab/task", "main"), 12)
        with patch.object(github, "gh", return_value=[{"number": 4, "state": "CLOSED"}]):
            self.assertIsNone(github.find_pr(Path("/tmp"), "o/r", "ab/task", "main"))
        with patch.object(github, "gh", return_value=[{"number": 9, "state": "OPEN"},
                                                      {"number": 10, "state": "OPEN"}]):
            with self.assertRaisesRegex(AgentBoxError, "Several pull requests"):
                github.find_pr(Path("/tmp"), "o/r", "ab/task", "main")

    def test_an_old_merged_pr_cannot_complete_work_added_after_it(self):
        """A reused branch keeps matching by head and base long after its merge."""
        from unittest.mock import Mock, patch
        from types import SimpleNamespace
        from pathlib import Path
        from agent_box import github_workflow as github
        from agent_box.config import Config
        from agent_box.errors import AgentBoxError
        parent = Task("1", "1", "Parent", state="In review", assignees=["1"], description="- [x] Accepted")
        adapter = Mock()
        adapter.identity.return_value = {"id": 1}
        adapter.get.side_effect = lambda ident: {"1": parent}[ident]
        config = Config()
        config.credentials.github.token = True
        merged = {"number": 9, "url": "https://github.com/o/r/pull/9", "state": "MERGED",
                  "isDraft": False, "headRefOid": "oldhead", "headRefName": "ab/task",
                  "baseRefName": "main", "mergedAt": "2026-01-01T00:00:00Z",
                  "mergeCommit": {"oid": "mergecommit"}, "statusCheckRollup": []}
        info = {"branch": "ab/task", "base": "main"}
        args = SimpleNamespace(command="land", action="merge", merged=True, method="squash")
        with patch.object(github.gw, "github_origin", return_value="o/r"), \
             patch.object(github.gw, "current_branch", return_value="ab/task"), \
             patch.object(github.gw, "require_clean"), \
             patch.object(github, "view", return_value=merged), \
             patch.object(github, "find_pr", return_value=9), \
             patch.object(github, "gh") as command:
            with patch.object(github.gw, "head_sha", return_value="newhead"):
                with self.assertRaisesRegex(AgentBoxError, "not merged"):
                    github._operate(args, Path("/tmp"), config, adapter, parent, parent, info, {}, [parent])
                adapter.set_state.assert_not_called()
                command.assert_not_called()
            # The normal reconcile after a real merge still completes the task.
            with patch.object(github.gw, "head_sha", return_value="oldhead"), \
                 patch.object(github.gw, "remote_branch_head", return_value="oldhead"):
                result = github._operate(args, Path("/tmp"), config, adapter, parent, parent, info, {}, [parent])
        self.assertEqual((result["state"], result["merge"]), ("Done", {"oid": "mergecommit"}))
        adapter.set_state.assert_called_once_with(parent, "Done")

    def test_an_old_merged_pr_cannot_complete_work_another_machine_pushed(self):
        """This checkout may simply not have fetched what someone else published.

        Head equality against the local branch is not enough once a task branch
        can be continued from a second clone: the branch that origin holds now,
        asked live, is what decides whether the merged commit is still the work.
        """
        from unittest.mock import Mock, patch
        from types import SimpleNamespace
        from pathlib import Path
        from agent_box import github_workflow as github
        from agent_box.config import Config
        from agent_box.errors import AgentBoxError
        parent = Task("1", "1", "Parent", state="In review", assignees=["1"], description="- [x] Accepted")
        adapter = Mock()
        adapter.identity.return_value = {"id": 1}
        adapter.get.side_effect = lambda ident: {"1": parent}[ident]
        config = Config()
        config.credentials.github.token = True
        merged = {"number": 9, "url": "https://github.com/o/r/pull/9", "state": "MERGED",
                  "isDraft": False, "headRefOid": "A", "headRefName": "ab/task",
                  "baseRefName": "main", "mergedAt": "2026-01-01T00:00:00Z",
                  "mergeCommit": {"oid": "mergecommit"}, "statusCheckRollup": []}
        info = {"branch": "ab/task", "base": "main"}
        args = SimpleNamespace(command="land", action="merge", merged=True, method="squash")
        with patch.object(github.gw, "github_origin", return_value="o/r"), \
             patch.object(github.gw, "current_branch", return_value="ab/task"), \
             patch.object(github.gw, "require_clean"), \
             patch.object(github.gw, "head_sha", return_value="A"), \
             patch.object(github, "view", return_value=merged), \
             patch.object(github, "find_pr", return_value=9), \
             patch.object(github, "gh") as command:
            with patch.object(github.gw, "remote_branch_head", return_value="B") as remote:
                with self.assertRaisesRegex(AgentBoxError, "another checkout advanced the branch"):
                    github._operate(args, Path("/tmp"), config, adapter, parent, parent, info, {}, [parent])
                remote.assert_called_once_with(Path("/tmp"), "ab/task")
                adapter.set_state.assert_not_called()
                command.assert_not_called()
            with patch.object(github.gw, "remote_branch_head", return_value="A"):
                result = github._operate(args, Path("/tmp"), config, adapter, parent, parent, info, {}, [parent])
        self.assertEqual(result["state"], "Done")
        adapter.set_state.assert_called_once_with(parent, "Done")

    def test_reconcile_completes_a_merge_whose_head_branch_github_deleted(self):
        """Auto-deleting the head branch on merge is normal, not a reason to refuse.

        Reconcile exists for the run that merged and then failed to record Done,
        by which time GitHub may already have removed the branch. Only a branch
        that still exists and has moved past the merged commit contradicts the
        merge; a branch that cannot be read at all still refuses, because then
        nothing rules that out.
        """
        from unittest.mock import Mock, patch
        from types import SimpleNamespace
        from pathlib import Path
        from agent_box import github_workflow as github
        from agent_box.config import Config
        from agent_box.errors import AgentBoxError
        parent = Task("1", "1", "Parent", state="In review", assignees=["1"], description="- [x] Accepted")
        adapter = Mock()
        adapter.identity.return_value = {"id": 1}
        adapter.get.side_effect = lambda ident: {"1": parent}[ident]
        config = Config()
        config.credentials.github.token = True
        merged = {"number": 9, "url": "https://github.com/o/r/pull/9", "state": "MERGED",
                  "isDraft": False, "headRefOid": "A", "headRefName": "ab/task",
                  "baseRefName": "main", "mergedAt": "2026-01-01T00:00:00Z",
                  "mergeCommit": {"oid": "mergecommit"}, "statusCheckRollup": []}
        info = {"branch": "ab/task", "base": "main"}
        args = SimpleNamespace(command="land", action="merge", merged=True, method="squash")
        with patch.object(github.gw, "github_origin", return_value="o/r"), \
             patch.object(github.gw, "current_branch", return_value="ab/task"), \
             patch.object(github.gw, "require_clean"), \
             patch.object(github.gw, "head_sha", return_value="A"), \
             patch.object(github, "view", return_value=merged), \
             patch.object(github, "find_pr", return_value=9), patch.object(github, "gh"):
            with patch.object(github.gw, "remote_branch_head", return_value=None):
                result = github._operate(args, Path("/tmp"), config, adapter, parent, parent, info, {}, [parent])
            self.assertEqual((result["state"], result["merge"]), ("Done", {"oid": "mergecommit"}))
            adapter.set_state.assert_called_once_with(parent, "Done")
            # Origin that cannot be read at all is still a refusal.
            adapter.set_state.reset_mock()
            with patch.object(github.gw, "remote_branch_head",
                              side_effect=AgentBoxError("Cannot read origin's copy of ab/task")):
                with self.assertRaisesRegex(AgentBoxError, "Cannot read origin"):
                    github._operate(args, Path("/tmp"), config, adapter, parent, parent, info, {}, [parent])
            adapter.set_state.assert_not_called()

    def test_full_head_listing_checks_older_history_before_deciding_no_pr_exists(self):
        """Closed attempts must not hide a merged PR and cause a deleted branch to be pushed again."""
        from pathlib import Path
        from unittest.mock import patch
        from agent_box import github_workflow as github
        closed = [{"number": n, "state": "CLOSED"} for n in range(100)]
        merged = {"number": 101, "state": "MERGED", "headRefName": "ab/task"}
        page = {"data": {"repository": {"pullRequests": {"nodes": [merged], "pageInfo": {"hasNextPage": False}}}}}
        with patch.object(github, "gh", side_effect=[closed, [page]]) as gh:
            self.assertEqual(github.find_pr(Path("/tmp"), "o/r", "ab/task", "main"), 101)
        self.assertIn("head=ab/task", gh.call_args.args)
        self.assertIn("--paginate", gh.call_args.args)

    def test_a_new_open_pr_wins_over_the_branch_history_and_several_do_not(self):
        from unittest.mock import patch
        from pathlib import Path
        from agent_box import github_workflow as github
        from agent_box.errors import AgentBoxError
        history = [{"number": 4, "state": "MERGED"}, {"number": 9, "state": "OPEN"},
                   {"number": 5, "state": "CLOSED"}]
        with patch.object(github, "gh", return_value=history):
            self.assertEqual(github.find_pr(Path("/tmp"), "o/r", "ab/task", "main"), 9)
        merged = [{"number": 4, "state": "MERGED", "headRefOid": "a"}, {"number": 6, "state": "MERGED", "headRefOid": "b"}]
        # Each landing of a reused branch is told apart by its head; the latest one explains unmerged work.
        for head, expected in (("a", 4), ("b", 6), ("c", 6)):
            with (self.subTest(head=head), patch.object(github, "gh", return_value=merged),
                  patch.object(github.gw, "local_branch_head", return_value=head)):
                self.assertEqual(github.find_pr(Path("/tmp"), "o/r", "ab/task", "main"), expected)
        for head, rows in ((None, merged), ("a", [*merged, {**merged[1], "headRefOid": "a"}])):
            with (self.subTest(head=head), patch.object(github, "gh", return_value=rows),
                  patch.object(github.gw, "local_branch_head", return_value=head),
                  self.assertRaisesRegex(AgentBoxError, "Several pull requests")):
                github.find_pr(Path("/tmp"), "o/r", "ab/task", "main")

    def test_pending_checks_block_merge_and_an_unapproved_head_is_not_acceptance(self):
        """GitHub readiness and acceptance of this head are separate answers."""
        from pathlib import Path
        from agent_box.config import Config
        from agent_box.github_workflow import acceptance_blockers, blockers
        pr = {"state": "OPEN", "isDraft": False, "mergeable": "MERGEABLE", "mergeStateStatus": "CLEAN", "headRefOid": "new",
              "statusCheckRollup": [{"status": "IN_PROGRESS", "name": "tests"}]}
        self.assertTrue(any("CI" in reason for reason in blockers(pr, [])))
        config = Config()
        config.workflow.review.policy = "always"
        saved = {"scope": "current", "validation": {"exit": 0}}
        reasons = acceptance_blockers(Path("/tmp"), config, [], pr, saved, "main", approved=False)
        self.assertTrue(any("fresh independent PASS" in reason for reason in reasons))

    def test_only_a_person_approving_this_exact_head_counts_as_an_approval(self):
        """An app's approval would let the cloud reviewer accept the work it was asked to judge,
        and a pull request's own latestReviews reports neither the account type nor the commit."""
        from pathlib import Path
        from unittest.mock import patch
        from agent_box import github_review, github_workflow
        person = {"login": "maintainer", "type": "User"}
        cases = (([], False),
                 ([approval("new", login="claude", kind="Bot")], False),
                 ([approval("old")], False),
                 ([{"user": person, "state": "COMMENTED", "commit_id": "new"}], False),
                 ([approval("new")], True),
                 ([approval("new"),
                   {"user": person, "state": "CHANGES_REQUESTED", "commit_id": "new"}], False))
        for reviews, approved in cases:
            with self.subTest(reviews=reviews):
                with patch.object(github_review, "paginate", return_value=reviews) as read:
                    self.assertIs(github_workflow.human_approval(
                        Path("/tmp"), "o/r", {"number": 9, "headRefOid": "new"}), approved)
                self.assertIn("pulls/9/reviews", read.call_args.args[-1])

    def test_a_delta_below_the_triggers_accepts_a_pull_request_like_a_local_pass(self):
        """GitHub mode gets the same economy; a delta that still triggers review does not."""
        from pathlib import Path
        from agent_box.config import Config
        from agent_box.github_workflow import acceptance_blockers
        config = Config()
        config.workflow.review.policy = "always"
        pr = {"state": "OPEN", "headRefOid": "new"}
        saved = {"validation": {"exit": 0}, "delta_review": {"round": "r", "reasons": []}}
        self.assertEqual(acceptance_blockers(Path("/tmp"), config, [], pr, saved, "main", approved=False), [])
        saved["delta_review"]["reasons"] = ["sensitive path auth/x matches **/auth/**"]
        self.assertTrue(any("fresh independent PASS" in reason
                            for reason in acceptance_blockers(Path("/tmp"), config, [], pr, saved, "main",
                                                              approved=False)))


class LandingFreshnessTests(LandingCase):
    """Provider responses are immutable snapshots, not shared live task objects."""

    def setUp(self):
        from copy import deepcopy
        from agent_box import git_workflow as gw, workflow
        super().setUp()
        self.config.credentials.github.token = True
        self.config.workflow.merge_mode = "github"
        self.saved["review"] = {"verdict": "PASS"}
        workflow.save_evidence(self.root, self.parent, self.saved)
        self.child = Task("8", "1", "Child", state="Done", parent="7")
        self.adapter.get.side_effect = lambda ident: deepcopy({"7": self.parent, "8": self.child}[ident])
        self.pr = {"number": 9, "url": "https://github.com/o/r/pull/9", "state": "OPEN", "isDraft": False,
                   "mergeable": "MERGEABLE", "mergeStateStatus": "CLEAN", "headRefOid": gw.head_sha(self.root),
                   "headRefName": "ab/7-parent", "baseRefName": "main", "statusCheckRollup": []}
        self.live_pr_fork = self.saved["base_head"]
        self.merged_pr_parent = self.merged_pr_fork = self.saved["base_head"]
        #: What the reviews endpoint returns; approvals are read from there, not from the PR view.
        self.reviews = []
        self.merged = {**self.pr, "state": "MERGED", "mergedAt": "2026-01-01T00:00:00Z",
                       "mergeCommit": {"oid": "merged"}}

    def test_pr_retry_recognizes_a_merged_head_before_restoring_its_remote_branch(self):
        """GitHub may delete the merged head, so even an idempotent-looking push can undo cleanup."""
        from unittest.mock import patch
        from agent_box import github_workflow as github

        args = ["pr", "7", "--title", "Parent", "--body-file", "/unused"]
        with (patch.object(github.gw, "github_origin", return_value="o/r"),
              patch.object(github.gw, "push_parent") as push,
              patch.object(github, "gh", return_value=[self.merged]) as gh,
              patch.object(github, "view", return_value=self.merged)):
            result = self.dispatch(args)
            self.assertEqual(result["state"], "MERGED")
            self.assertIn("workflow land 7 merge", result["next_step"])
            self.assertIn("all", gh.call_args.args)
            push.assert_not_called()
            self.adapter.set_state.assert_not_called()

    def test_reused_branch_opens_a_new_pr_despite_its_old_merge(self):
        """The old merge says nothing about a later validated head, so it must not block its PR."""
        from pathlib import Path
        from unittest.mock import patch
        from agent_box import github_workflow as github

        body = Path(self.temporary.name) / "body.md"
        body.write_text("Accepted parent work.")
        self.merged["headRefOid"] = "f" * 40
        commands = []

        def gh(root, *command, **options):
            commands.append(command[:2])
            return [self.merged] if command[:2] == ("pr", "list") else None

        with (patch.object(github.gw, "github_origin", return_value="o/r"),
              patch.object(github.gw, "push_parent") as push,
              patch.object(github, "gh", side_effect=gh),
              patch.object(github, "view", side_effect=[self.merged, self.pr])):
            result = self.dispatch(["pr", "7", "--title", "Parent", "--body-file", str(body)])
        self.assertEqual(result["state"], "OPEN")
        push.assert_called_once()
        self.assertEqual(commands, [("pr", "list"), ("pr", "create")])

    def test_linked_worktree_cannot_open_a_second_pr_during_the_first_lookup(self):
        """Publishing a task reserves its PR lookup and create as one operation across worktrees."""
        from pathlib import Path
        from unittest.mock import patch
        from agent_box import github_workflow, git_workflow as gw
        from agent_box.errors import AgentBoxError

        linked = Path(self.temporary.name) / "linked"
        gw.git(self.root, "worktree", "add", "--detach", str(linked), "main")
        body = Path(self.temporary.name) / "body.md"
        body.write_text("Accepted parent work.")
        args = workflow.parser().parse_args(["pr", "7", "--title", "Parent", "--body-file", str(body)])
        commands = []

        def gh(root, *command, **options):
            commands.append(command[:2])
            if command[:2] == ("pr", "list"):
                with self.assertRaisesRegex(AgentBoxError, r"task 7 is held by task 7 \(open PR\).*Wait"):
                    workflow.landing(args, linked, self.config, self.adapter)
                return []
            self.assertEqual(command[:2], ("pr", "create"))

        with patch.object(gw, "github_origin", return_value="owner/repo"), \
                patch.object(gw, "push_parent") as push, \
                patch.object(github_workflow, "gh", side_effect=gh), \
                patch.object(github_workflow, "view", return_value=self.pr):
            self.assertEqual(workflow.landing(args, self.root, self.config, self.adapter), self.pr)
        push.assert_called_once()
        self.assertEqual(commands, [("pr", "list"), ("pr", "create")])

    def test_managed_parent_pr_retries_publication_and_reuses_the_open_pr(self):
        """A lookup outage before publication must leave the remote untouched for a clean retry."""
        from pathlib import Path
        from unittest.mock import patch
        from agent_box import github_workflow, git_workflow as gw
        from agent_box.errors import AgentBoxError

        user_checkout = self.move_parent_to_managed_worktree()
        body = Path(self.temporary.name) / "body.md"
        body.write_text("Accepted parent work.")
        args = ["pr", "7", "--title", "Parent", "--body-file", str(body)]
        open_prs = []
        commands = []

        def gh(root, *command, **options):
            self.assertEqual(root, self.root)
            commands.append(command[:2])
            if command[:2] == ("pr", "list"):
                if len(commands) == 1:
                    raise AgentBoxError("GitHub unavailable before push")
                return open_prs
            self.assertEqual(command[:2], ("pr", "create"))
            open_prs.append(self.pr)

        with patch.object(gw, "github_origin", return_value="o/r"), \
                patch.object(gw, "git", wraps=gw.git) as git, \
                patch.object(github_workflow, "gh", side_effect=gh), \
                patch.object(github_workflow, "view", return_value=self.pr):
            with self.assertRaisesRegex(AgentBoxError, "GitHub unavailable before push"):
                self.dispatch(args)
            self.assertIsNone(gw.remote_branch_head(self.root, self.info["branch"]))
            self.assertEqual(self.dispatch(args), self.pr)
            self.assertEqual(self.dispatch(args), self.pr)

        self.assertEqual(commands, [("pr", "list"), ("pr", "list"), ("pr", "create"), ("pr", "list")])
        self.assertEqual(sum("push" in call.args[1:] for call in git.call_args_list), 1)
        self.assertEqual(gw.remote_branch_head(self.root, self.info["branch"]), self.saved["head"])
        self.assertEqual(gw.current_branch(self.root), self.info["branch"])
        self.assertEqual(gw.current_branch(user_checkout), "main")
        self.assertEqual(gw.head_sha(user_checkout), self.saved["base_head"])

    def test_managed_parent_land_reconciles_a_github_merge_without_repeating_it(self):
        """The managed checkout supplies the accepted head on both sides of a tracker outage."""
        from agent_box import git_workflow as gw
        from agent_box.errors import AgentBoxError

        user_checkout = self.move_parent_to_managed_worktree()
        self.adapter.set_state.side_effect = AgentBoxError("tracker unavailable")
        with self.assertRaisesRegex(AgentBoxError, "tracker unavailable"):
            self.run_land()
        self.assertIn(("pr", "merge"), [call.args[1:3] for call in self.command.call_args_list])

        self.adapter.set_state.side_effect = None
        self.adapter.set_state.reset_mock()
        result = self.run_land(merged=True)

        self.assertEqual((result["state"], result["integrated_head"]), ("Done", self.saved["head"]))
        self.assertNotIn(("pr", "merge"), [call.args[1:3] for call in self.command.call_args_list])
        self.adapter.set_state.assert_called_once()
        self.assertEqual(result["cleanup"]["worktree"]["status"], "removed")
        self.assertFalse(self.root.exists())
        self.assertEqual(gw.current_branch(user_checkout), "main")
        self.assertEqual(gw.head_sha(user_checkout), self.saved["base_head"])

    def test_github_pr_and_land_from_main_use_the_managed_parent_checkout(self):
        """A dirty caller can open and land a PR, with sync due only on the landed task head."""
        from pathlib import Path
        from unittest.mock import patch
        from agent_box import github_workflow, git_workflow as gw
        from workflow_fixtures import BINDING

        user_checkout = self.move_parent_to_managed_worktree()
        self.config.workflow.worktrees = False
        self.config.workflow.sync.policy = "always"
        (user_checkout / "note.txt").write_text("user edit\n")
        body = Path(self.temporary.name) / "body.md"
        body.write_text("Accepted parent work.")
        args = workflow.parser().parse_args(["pr", "7", "--title", "Parent", "--body-file", str(body)])
        with (
            patch.object(gw, "github_origin", return_value="o/r"),
            patch.object(github_workflow, "gh", side_effect=[[], None]) as gh,
            patch.object(github_workflow, "view", return_value=self.pr),
        ):
            opened = workflow.landing(args, user_checkout, self.config, self.adapter, binding=BINDING)

        self.assertEqual(opened, {**self.pr, "checkout": str(self.root)})
        self.assertTrue(all(call.args[0] == self.root for call in gh.call_args_list))
        inspected = self.run_land(action="inspect", cwd=user_checkout, binding=BINDING)
        self.assertNotIn("plan_sync", inspected)
        self.assertEqual(inspected["checkout"], str(self.root))
        landed = self.run_land(cwd=user_checkout, binding=BINDING)
        self.assertEqual((landed["plan_sync"]["status"], landed["plan_sync"]["head"]), ("REQUIRED", self.saved["head"]))
        self.assertEqual((landed["checkout"], landed["integrated_head"]), (str(self.root), self.saved["head"]))
        self.assertIn(("pr", "merge"), [call.args[1:3] for call in self.command.call_args_list])
        self.assertTrue(all(call.args[0] == self.root for call in self.command.call_args_list))
        self.assertEqual(landed["cleanup"]["worktree"]["status"], "removed")
        self.assertFalse(self.root.exists())
        self.assertEqual((user_checkout / "note.txt").read_text(), "user edit\n")
        self.assertEqual(gw.current_branch(user_checkout), "main")

    def squash_landing(self):
        """Land the parent through GitHub's squash path and advance the local base."""
        from agent_box import git_workflow as gw
        from workflow_fixtures import BINDING, candidate, install_profiles

        main = self.move_parent_to_managed_worktree()
        head = self.saved["head"]
        squash = gw.git(main, "commit-tree", f"{head}^{{tree}}", "-p", self.saved["base_head"],
                        "-m", "Squash accepted parent work")
        self.merged["mergeCommit"]["oid"] = squash
        self.config.workflow.cleanup_local_branches = True
        self.config.workflow.sync.policy = "always"
        self.config.workflow.sync.models = [candidate("codex", "sync-model", "high")]
        install_profiles(self.config)

        landed = self.run_land(cwd=main, binding=BINDING)

        self.assertEqual(landed["plan_sync"]["head"], head)
        self.assertEqual(landed["cleanup"]["worktree"]["status"], "removed")
        self.assertEqual(landed["cleanup"]["local"]["status"], "deleted")
        self.parent.state = "Done"
        gw.git(main, "merge", "--ff-only", squash)
        self.assertFalse(gw._is_ancestor(main, head, squash))
        return main, head, squash

    def test_squash_after_sync_pins_the_source_after_managed_cleanup(self):
        """After landing and releasing the task ref, native sync receives the original source."""
        from contextlib import chdir
        from unittest.mock import patch

        from agent_box import git_workflow as gw
        from agent_box.repo_binding import Binding
        from workflow_fixtures import BINDING, routing_session

        main, head, squash = self.squash_landing()
        args = workflow.parser().parse_args(["sync", "7", "--event", "after", "--native"])
        with (chdir(main), routing_session("codex"),
              patch.object(workflow, "effective_config", return_value=self.config),
              patch.object(Binding, "load", return_value=BINDING),
              patch.object(workflow, "make_adapter", return_value=self.adapter)):
            result = workflow.dispatch(args)

        self.assertEqual((result["launch"], result["head"]), ("native", head))
        self.assertEqual(gw.head_sha(main), squash)

    def test_managed_squash_after_sync_reads_the_pinned_history_only(self):
        """After squash cleanup the managed role can read its source patch but cannot query unrelated dangling commits."""
        import json
        import shutil
        import subprocess
        import sys
        from contextlib import chdir
        from pathlib import Path
        from unittest.mock import patch

        from agent_box import config, git_workflow as gw, plan_sync, provider_runner, runtime
        from agent_box.errors import AgentBoxError
        from agent_box.repo_binding import Binding
        from workflow_fixtures import BINDING, candidate, install_profiles, routing_session

        main, head, squash = self.squash_landing()
        base = self.saved["base_head"]
        unrelated = gw.git(main, "commit-tree", f"{squash}^{{tree}}", "-p", base, "-m", "Unrelated work")
        for commit in (head, unrelated):
            self.assertEqual(gw.git(main, "rev-list", "-1", commit, "--not", *gw.PROJECT_REFS, "--"), commit)
        self.config.workflow.sync.models = [candidate("claude", "haiku", "default")]
        install_profiles(self.config)
        scope = plan_sync.tracker_scope(main, BINDING, self.adapter)
        required = plan_sync.last_result(main, self.parent, scope)
        directory = Path(self.temporary.name)
        tracker = directory / "tracker.py"
        tracker.write_text(
            "import json, sys\n"
            "assert sys.argv[1:] == ['tracker', 'get', '--no-comments', '--', '7']\n"
            "print(json.dumps({'id': '7', 'description': '', 'revision': 'r1'}))\n")
        replies = directory / "history-replies.json"
        queries = [{"commit": head}, {"base": base, "head": head}]
        claude = """
import json, subprocess, sys
from pathlib import Path

sys.stdin.read()
server = json.loads(sys.argv[1])["mcpServers"]["scope"]
calls = [("tracker", dict(action="get", task="7"))]
calls.extend(("history", args) for args in json.loads(sys.argv[2]))
requests = [dict(id=i, method="tools/call", params=dict(name=name, arguments=args))
            for i, (name, args) in enumerate(calls)]
replies = subprocess.check_output([server["command"], *server["args"]],
                                  input="".join(json.dumps(request) + "\\n" for request in requests),
                                  text=True, timeout=10)
tracker_reply, *history_replies = (json.loads(line)["result"] for line in replies.splitlines())
assert json.loads(tracker_reply["content"][0]["text"])["id"] == "7", tracker_reply
Path(sys.argv[3]).write_text(json.dumps(history_replies))
print(json.dumps({"result": "Sync: UNCHANGED"}))
"""
        real_popen = subprocess.Popen
        real_which = shutil.which

        def launch(argv, **kwargs):
            if Path(argv[0]).name == "claude":
                argv = [sys.executable, "-c", claude, argv[argv.index("--mcp-config") + 1],
                        json.dumps(queries), str(replies)]
            return real_popen(argv, **kwargs)

        args = workflow.parser().parse_args(["sync", "7", "--event", "after", "--managed"])
        with (chdir(main), routing_session("claude"),
              patch.object(workflow, "effective_config", return_value=self.config),
              patch.object(config, "effective_config", return_value=self.config),
              patch.object(Binding, "load", return_value=BINDING),
              patch.object(workflow, "make_adapter", return_value=self.adapter),
              patch.object(provider_runner, "WORKFLOW_STATE", workflow.WORKFLOW_STATE),
              patch.object(provider_runner, "SESSION_TEMP_ROOT", directory),
              patch.object(runtime, "helper", return_value=[sys.executable, "-I", "-S", str(tracker)]),
              patch.object(provider_runner.shutil, "which",
                           side_effect=lambda name, **kwargs: name if name == "claude" else real_which(name, **kwargs)),
              patch.object(provider_runner.subprocess, "Popen", side_effect=launch)):
            result = workflow.dispatch(args)
            self.assertEqual((result["backend"], result["head"], result["status"]), ("managed", head, "UNCHANGED"))
            commit, span = json.loads(replies.read_text())
            self.assertNotIn("isError", commit)
            self.assertIn("+value = 1", commit["content"][0]["text"])
            self.assertNotIn("isError", span)
            self.assertIn(head, span["content"][0]["text"])

            # Replay the same assignment separately because a denied tool call fails the whole turn.
            plan_sync.save(main, self.parent, scope, required)
            queries[:] = [{"commit": unrelated}, {"base": unrelated, "head": head}]
            with self.assertRaisesRegex(AgentBoxError, "Plan sync failed"):
                workflow.dispatch(args)
            self.assertEqual([reply["isError"] for reply in json.loads(replies.read_text())], [True, True])

    def run_land(self, phase=None, change=lambda: None, *, action="merge", merged=False, queued=False, cwd=None,
                 binding=None):
        from contextlib import ExitStack
        from unittest.mock import patch
        from agent_box import github_review, github_workflow as github, workflow

        def event(name, value):
            if phase == name:
                change()
            return value

        # `merged` is the repeat of a merge GitHub already completed: the only view is the merged PR.
        views = iter((self.merged,) if merged else (self.pr, self.pr if queued else self.merged))

        def view(*args):
            value = next(views)
            return event("result" if value["state"] == "MERGED" else "view", value)

        def gh_command(root, *args, **kwargs):
            if args[:1] == ("api",) and "/git/commits/" in args[1]:
                return self.merged_pr_parent
            if args[:1] == ("api",) and "/compare/" in args[1]:
                return self.merged_pr_fork if f"/compare/{self.merged_pr_parent}..." in args[1] else self.live_pr_fork
            if args[:3] == ("api", "--paginate", "--slurp"):
                return []

        with ExitStack() as stack:
            stack.enter_context(patch.object(github.gw, "github_origin", return_value="o/r"))
            stack.enter_context(patch.object(github, "find_pr", side_effect=lambda *a: event("find", 9)))
            stack.enter_context(patch.object(github, "view", side_effect=view))
            stack.enter_context(patch.object(github, "threads", side_effect=lambda *a: event("threads", [])))
            stack.enter_context(patch.object(github.gw, "remote_branch_head",
                                            side_effect=lambda *a: event("remote", self.pr["headRefOid"])))
            stack.enter_context(patch.object(github_review, "paginate", side_effect=lambda *a: list(self.reviews)))
            self.command = stack.enter_context(patch.object(github, "gh", side_effect=gh_command))
            args = workflow.parser().parse_args(["land", self.parent.id, action])
            return workflow.landing(args, cwd or self.root, self.config, self.adapter, binding=binding)

    def dispatch_with_pr(self, arguments, pr):
        from unittest.mock import patch
        from agent_box import github_workflow as github

        def command(root, _, endpoint, *__):
            return self.merged_pr_parent if "/git/commits/" in endpoint else self.merged_pr_fork

        with patch.object(github.gw, "github_origin", return_value="o/r"), \
             patch.object(github, "find_pr", return_value=pr["number"]), \
             patch.object(github, "view", return_value=pr), \
             patch.object(github, "gh", side_effect=command):
            return self.dispatch(arguments)

    def advance(self):
        from agent_box import git_workflow as gw
        (self.root / "later.py").write_text("value = 2\n")
        gw.git(self.root, "add", "later.py")
        gw.git(self.root, "commit", "-m", "later work")

    def recover_review(self, *, native=False, integrated=True):
        import json
        from pathlib import Path
        from unittest.mock import patch
        from workflow_fixtures import answer, candidate, install_profiles, selected_route
        # A configured reviewer list routes the round; without one it would inherit the session.
        self.config.workflow.review.models = [candidate("claude", "m", "high")]
        install_profiles(self.config)
        brief = Path(self.temporary.name) / "recovery-brief.md"
        brief.write_text("Changes: original implementation. Risks: lost acceptance. Validation: true passed; no live proof.")
        report = answer("Verdict: PASS\n\nReviewed current implementation and requirements.\n")
        with patch.object(workflow, "candidates", side_effect=selected_route):
            if native:
                opened = self.dispatch(["review", "7", "--native", "--provider", "claude", "--brief", str(brief)])
                prompt = (workflow.review_evidence_path(self.root, "7", opened["round"]) / "handoff.txt").read_text()
                handoff = json.JSONDecoder().raw_decode(prompt.split("Delegation handoff:\n", 1)[1])[0]
                self.assertIn("review the complete implementation", handoff["scope_note"])
                self.assertEqual(handoff["change_summary"], "")
                output = Path(self.temporary.name) / "review.md"
                output.write_text(report["text"])
                self.dispatch(["review", "7", "--result", str(output), "--provider", "claude", "--model", "m"])
            else:
                with patch.object(workflow, "preflight", return_value=None), \
                     patch.object(workflow, "execute", return_value={"report": report, "route": {"provider": "claude", "model": "m", "effort": "high", "tier": 1}}) as reviewer:
                    self.dispatch(["review", "7", "--brief", str(brief)])
                reviewer.assert_called_once()
                if integrated:
                    self.assertIn("review the complete implementation", reviewer.call_args.args[-1])

    def test_github_checks_carried_review_before_and_after_merge_and_on_retry(self):
        """A new PR head with a mechanically integrated base needs fresh validation on every landing path."""
        from unittest.mock import patch
        from agent_box import git_workflow as gw
        from workflow_fixtures import BINDING
        self.config.workflow.review.policy = "always"
        self.recover_review(integrated=False)
        source = workflow.read_evidence(self.root, self.parent)["review"]["round"]
        gw.git(self.root, "switch", "main")
        self.advance()
        gw.git(self.root, "switch", "ab/7-parent")
        gw.git(self.root, "merge", "--no-edit", "main")
        self.pr["headRefOid"] = self.merged["headRefOid"] = gw.head_sha(self.root)
        with patch.object(workflow.Binding, "load", return_value=BINDING):
            inspected = self.run_land(action="inspect")
            self.assertEqual(inspected["review"]["carried"]["round"], source)
            self.assertEqual(inspected["blockers"], ["Local validation for the current scope is missing"])
            self.dispatch(["validate", "7", "--", "true"])
            self.assertEqual(self.run_land()["state"], "Done")
            self.assertEqual(self.run_land(merged=True)["state"], "Done")

    def test_github_landing_checks_live_pr_fork_before_using_a_final_pass(self):
        """A target that absorbed part of the task changes the reviewed scope without moving its head."""
        from agent_box import git_workflow as gw
        from agent_box.errors import AgentBoxError
        from workflow_fixtures import candidate
        self.live_pr_fork = self.pr["headRefOid"]
        self.advance()
        head = gw.head_sha(self.root)
        self.pr["headRefOid"] = self.merged["headRefOid"] = head
        final = candidate("codex", "custom-final", "high")
        settings = self.config.workflow.review
        settings.policy = "always"
        settings.models = [final]
        settings.final_review = True
        settings.final_reviewer = final.copy()
        saved = workflow.evidence(self.root, self.parent, workflow.scope(self.root, "main"), "main")
        saved.update(validation={"exit": 0}, review={"verdict": "PASS", "route": final})
        workflow.save_evidence(self.root, self.parent, saved)
        inspected = self.run_land(action="inspect")
        self.assertTrue(any("current PR merge base differs" in item for item in inspected["blockers"]))
        with self.assertRaisesRegex(AgentBoxError, "current PR merge base differs"):
            self.run_land()
        self.command.assert_called_once_with(self.root, "api", f"repos/o/r/compare/main...{head}?per_page=1",
                                             "--jq", ".merge_base_commit.sha")
        self.adapter.set_state.assert_not_called()
        self.live_pr_fork = saved["base_head"]
        self.assertEqual(self.run_land()["state"], "Done")

    def test_github_landing_inspection_names_the_local_final_route_after_bot_pass(self):
        """The land command points at the reviewer that can provide the missing verdict."""
        from workflow_fixtures import candidate
        final = candidate("codex", "custom-final", "high")
        settings = self.config.workflow.review
        settings.policy = "always"
        settings.github_provider = "claude"
        settings.models = [final]
        settings.final_review = True
        settings.final_reviewer = final.copy()
        workflow.save_evidence(self.root, self.parent, {**self.saved, "review": {
            "verdict": "PASS", "route": {"provider": "claude", "model": "cloud", "backend": "cloud"}}})
        inspected = self.run_land(action="inspect")
        self.assertEqual(inspected["review"]["route"], "local final reviewer")
        self.assertIn("This head requires a PASS from the configured final reviewer", inspected["blockers"])

    def test_staged_auto_cannot_exempt_a_pr_with_a_larger_diff_than_the_local_scope(self):
        """An unpushed target commit could hide an extra file that triggers final review remotely."""
        from agent_box import git_workflow as gw
        from agent_box.errors import AgentBoxError
        from workflow_fixtures import candidate
        gw.git(self.root, "branch", "-f", "main", "HEAD")
        self.advance()
        head = gw.head_sha(self.root)
        self.pr["headRefOid"] = self.merged["headRefOid"] = head
        final = candidate("codex", "custom-final", "high")
        settings = self.config.workflow.review
        settings.policy, settings.max_files, settings.final_review = "auto", 2, True
        settings.models, settings.final_reviewer = [final], final.copy()
        self.dispatch_with_pr(["validate", "7", "--", "true"], self.pr)
        self.assertEqual(len(workflow.diff_stats(self.root, "main", settings)[0]), 1)
        self.assertEqual(len(workflow.diff_stats(self.root, None, settings, span=f"{self.live_pr_fork}..{head}")[0]), 2)
        with self.assertRaisesRegex(AgentBoxError, "current PR merge base differs"):
            self.run_land()
        self.command.assert_called_once_with(self.root, "api", f"repos/o/r/compare/main...{head}?per_page=1",
                                             "--jq", ".merge_base_commit.sha")
        self.adapter.set_state.assert_not_called()

    def test_merge_queue_cannot_finish_after_the_actual_merged_fork_changes(self):
        """A checked fork at enqueue time cannot prove the fork GitHub eventually merged."""
        from agent_box import git_workflow as gw
        from agent_box.errors import AgentBoxError
        from workflow_fixtures import candidate
        absorbed = self.pr["headRefOid"]
        self.advance()
        head = gw.head_sha(self.root)
        self.pr["headRefOid"] = self.merged["headRefOid"] = head
        final = candidate("codex", "custom-final", "high")
        settings = self.config.workflow.review
        settings.policy, settings.final_review = "always", True
        settings.models, settings.final_reviewer = [final], final.copy()
        saved = workflow.evidence(self.root, self.parent, workflow.scope(self.root, "main"), "main")
        saved.update(validation={"exit": 0}, review={"verdict": "PASS", "route": final})
        workflow.save_evidence(self.root, self.parent, saved)
        self.assertEqual(self.run_land(queued=True)["state"], "OPEN")
        self.merged_pr_parent = self.merged_pr_fork = absorbed
        for already_merged in (True, False):
            with self.subTest(already_merged=already_merged):
                with self.assertRaisesRegex(AgentBoxError, "merged PR merge base differs"):
                    self.run_land(merged=already_merged)
                self.adapter.set_state.assert_not_called()

    def test_staged_human_approvals_only_apply_to_their_checked_fork(self):
        """A human approval changes the verdict requirement for one scope, including after a queued merge."""
        from agent_box import git_workflow as gw
        from agent_box.errors import AgentBoxError
        from workflow_fixtures import candidate
        middle = self.pr["headRefOid"]
        self.advance()
        head = gw.head_sha(self.root)
        self.pr["headRefOid"] = self.merged["headRefOid"] = head
        review = self.config.workflow.review
        final = candidate("codex", "custom-final", "high")
        review.policy, review.final_review = "always", True
        review.models, review.final_reviewer = [final], final.copy()
        self.dispatch_with_pr(["validate", "7", "--", "true"], self.pr)
        self.dispatch_with_pr(["approve", "7", "--reason", "Accepted this exact scope."], self.pr)
        self.assertEqual(self.run_land(queued=True)["state"], "OPEN")
        self.merged_pr_parent = self.merged_pr_fork = middle
        with self.assertRaisesRegex(AgentBoxError, "merged PR merge base differs"):
            self.run_land(merged=True)
        self.adapter.set_state.assert_not_called()

    def test_merged_final_pass_remains_usable_after_fetching_the_integrated_base(self):
        """The merged result can prove an original valid scope that the local diff no longer shows."""
        from agent_box import git_workflow as gw
        from workflow_fixtures import candidate
        final = candidate("codex", "custom-final", "high")
        settings = self.config.workflow.review
        settings.policy, settings.final_review = "always", True
        settings.models, settings.final_reviewer = [final], final.copy()
        saved = {**self.saved, "review": {"verdict": "PASS", "route": final}}
        workflow.save_evidence(self.root, self.parent, saved)
        gw.git(self.root, "branch", "-f", "main", "HEAD")
        inspected = self.dispatch_with_pr(["inspect", "7"], self.merged)
        self.assertFalse(inspected["review"]["required"])
        self.assertEqual(inspected["scope"], saved["scope"])
        self.assertIn("workflow land 7 inspect", inspected["next_step"])
        self.assertEqual(workflow.read_evidence(self.root, self.parent)["scope"], saved["scope"])
        self.assertEqual(self.run_land(merged=True)["state"], "Done")
        self.command.assert_any_call(self.root, "api", "repos/o/r/git/commits/merged", "--jq", ".parents[0].sha")
        self.adapter.set_state.assert_called_once_with(self.parent, "Done")

    def test_merged_recovery_validates_and_reviews_the_actual_nonempty_fork(self):
        """The fetched base may contain the PR, but the original merged diff is recoverable."""
        from unittest.mock import patch
        from agent_box import git_workflow as gw
        from agent_box.errors import AgentBoxError
        from workflow_fixtures import answer, candidate, selected_route

        fork = self.pr["headRefOid"]
        self.advance()
        head = gw.head_sha(self.root)
        self.pr["headRefOid"] = self.merged["headRefOid"] = head
        self.merged_pr_parent = self.merged_pr_fork = fork
        settings = self.config.workflow.review
        final = candidate("codex", "custom-final", "high")
        settings.policy, settings.final_review = "always", True
        settings.models, settings.final_reviewer = [final], final.copy()
        gw.git(self.root, "branch", "-f", "main", head)
        workflow.save_evidence(self.root, self.parent, {
            "head": head, "base_head": head, "scope": workflow.scope_fingerprint(head, head),
            "validation": {"exit": 0}, "review": {"verdict": "PASS", "route": final}})
        with self.assertRaisesRegex(AgentBoxError, "merged PR merge base differs"):
            self.run_land(merged=True)

        saved = self.dispatch_with_pr(["validate", "7", "--", "true"], self.merged)
        self.assertEqual(saved["scope"], workflow.scope_fingerprint(head, fork))
        with patch.object(workflow, "candidates", side_effect=selected_route), \
             patch.object(workflow, "preflight"), \
             patch.object(workflow, "execute", return_value={"report": answer(), "route": final}) as run:
            reviewed = self.dispatch_with_pr(["review", "7", "--managed"], self.merged)
        self.assertIn(f"{fork}...{head}", run.call_args.args[-1])
        self.assertEqual(reviewed["final_review"]["stage"], "complete")
        self.assertEqual(self.run_land(merged=True)["state"], "Done")

    def test_fresh_squash_merge_recovery_uses_local_review_with_no_previous_receipt(self):
        """The checkout's original merge base cannot tell an open PR from a completed squash."""
        from unittest.mock import patch
        from workflow_fixtures import answer, candidate, selected_route

        settings = self.config.workflow.review
        final = candidate("codex", "custom-final", "high")
        settings.policy, settings.final_review = "always", True
        settings.models, settings.final_reviewer = [final], final.copy()
        settings.github_provider = "claude"
        workflow.evidence_path(self.root, self.parent).unlink()
        inspected = self.dispatch_with_pr(["inspect", "7"], self.merged)
        self.assertEqual(inspected["review"]["route"], "local reviewer")
        self.assertTrue(inspected["review"]["required"])
        self.assertNotEqual(inspected["execution"]["reviewer"]["mode"], "cloud")
        self.assertEqual(self.run_land(action="inspect", merged=True)["review"]["route"], "local reviewer")
        with patch.object(workflow, "candidates", side_effect=selected_route), \
             patch.object(workflow, "preflight"), patch.object(workflow, "launch_native_route", return_value=None), \
             patch.object(workflow, "execute", return_value={"report": answer(), "route": final}) as run:
            result = self.dispatch_with_pr(["review", "7"], self.merged)
        run.assert_called_once()
        self.assertEqual(result["final_review"]["stage"], "complete")

    def test_a_github_head_approval_cannot_accept_an_unseen_staged_fork(self):
        """A current GitHub approval can still refer to a fork before the checkout saw it."""
        from agent_box import git_workflow as gw
        from agent_box.errors import AgentBoxError
        from workflow_fixtures import candidate
        middle = self.pr["headRefOid"]
        self.advance()
        head = gw.head_sha(self.root)
        self.pr["headRefOid"] = self.merged["headRefOid"] = head
        settings = self.config.workflow.review
        final = candidate("codex", "custom-final", "high")
        settings.policy, settings.final_review = "always", True
        settings.models, settings.final_reviewer = [final], final.copy()
        self.reviews = [{"id": 1, **approval(head)}]
        self.dispatch_with_pr(["validate", "7", "--", "true"], self.pr)

        gw.git(self.root, "branch", "-f", "main", middle)
        self.live_pr_fork = self.merged_pr_parent = self.merged_pr_fork = middle
        inspected = self.dispatch_with_pr(["inspect", "7"], self.pr)
        self.assertTrue(inspected["review"]["required"])
        self.assertEqual(inspected["scope"], workflow.scope_fingerprint(head, middle))
        self.dispatch_with_pr(["validate", "7", "--", "true"], self.pr)
        with self.assertRaisesRegex(AgentBoxError, "PASS from the configured final reviewer"):
            self.run_land()
        self.adapter.set_state.assert_not_called()
        self.assertFalse(any(call.args[1:3] == ("pr", "merge") for call in self.command.call_args_list))
        with self.assertRaisesRegex(AgentBoxError, "PASS from the configured final reviewer"):
            self.run_land(merged=True)
        self.dispatch_with_pr(["approve", "7", "--reason", "Accepted the new exact scope."], self.pr)
        self.assertEqual(self.run_land()["state"], "Done")

    def test_merged_auto_exemption_can_be_recovered_if_the_original_fork_matches(self):
        """A PR that legitimately needed no review keeps that outcome after fetching the merged branch."""
        from agent_box import git_workflow as gw
        from agent_box.errors import AgentBoxError
        from workflow_fixtures import candidate
        final = candidate("codex", "custom-final", "high")
        settings = self.config.workflow.review
        settings.policy, settings.max_files, settings.final_review = "auto", 100, True
        settings.models, settings.final_reviewer = [final], final.copy()
        workflow.save_evidence(self.root, self.parent, {**self.saved, "review": {"verdict": "SKIPPED"}})
        gw.git(self.root, "branch", "-f", "main", "HEAD")
        self.merged_pr_fork = self.pr["headRefOid"]
        with self.assertRaisesRegex(AgentBoxError, "merged PR merge base differs"):
            self.run_land(merged=True)
        self.adapter.set_state.assert_not_called()
        self.merged_pr_fork = self.saved["base_head"]
        self.assertEqual(self.run_land(merged=True)["state"], "Done")
        self.adapter.set_state.assert_called_once_with(self.parent, "Done")

    def test_inspecting_a_merged_pull_request_reports_instead_of_completing_it(self):
        """The step ab-land prescribes first must not write the tracker or release branches."""
        self.config.workflow.cleanup_local_branches = True
        self.config.workflow.cleanup_remote_branches = True
        inspected = self.run_land(action="inspect", merged=True)
        self.assertEqual(inspected["state"], "In review")
        self.assertEqual(inspected["blockers"], [])
        self.assertNotIn("cleanup", inspected)
        self.adapter.set_state.assert_not_called()
        self.assertEqual(self.run_land(merged=True)["state"], "Done")
        self.adapter.set_state.assert_called_once_with(self.parent, "Done")

    def test_github_landing_accepts_user_chosen_final_pass_for_the_exact_scope(self):
        """A PASS from a final round the user chose unblocks GitHub landing without mutating final_reviewer."""
        from agent_box.errors import AgentBoxError
        from workflow_fixtures import candidate

        settings = self.config.workflow.review
        final = candidate("codex", "custom-final", "high")
        other = candidate("claude", "chosen-model", "high")
        settings.policy, settings.final_review = "always", True
        settings.models, settings.final_reviewer = [other, final], final.copy()
        workflow.save_evidence(self.root, self.parent, {
            **self.saved,
            "validation": {"command": ["true"], "exit": 0},
            "review": {"verdict": "PASS", "route": other, "chosen_by_user": True, "final_choice": True},
        })
        self.assertEqual(self.run_land()["state"], "Done")
        self.assertEqual(settings.final_reviewer, final)

        # A moved head retires the chosen verdict and blocks landing again.
        self.advance()
        self.pr["headRefOid"] = self.merged["headRefOid"] = workflow.gw.head_sha(self.root)
        self.dispatch_with_pr(["validate", "7", "--", "true"], self.pr)
        with self.assertRaisesRegex(AgentBoxError, "PASS from the configured final reviewer"):
            self.run_land()

    def test_lost_evidence_with_integrated_remote_only_base_requires_real_review(self):
        """A new clone must review current requirements even when the merged SHA was approved."""
        from agent_box import git_workflow as gw
        from agent_box.errors import AgentBoxError
        gw.git(self.root, "update-ref", "refs/remotes/origin/main", self.pr["headRefOid"])
        gw.git(self.root, "branch", "-D", "main")
        self.parent.labels = ["ab:tier:1"]
        self.reviews = [approval(self.pr["headRefOid"])]
        for native, policy in ((False, "auto"), (True, "always")):
            with self.subTest(native=native, policy=policy):
                self.config.workflow.review.policy = policy
                workflow.evidence_path(self.root, self.parent).unlink(missing_ok=True)
                with self.assertRaisesRegex(AgentBoxError, "validation"):
                    self.run_land(merged=True)
                self.dispatch(["validate", "7", "--", "true"])
                inspected = self.dispatch(["inspect", "7"])
                self.assertTrue(inspected["review"]["required"])
                self.assertEqual(inspected["review"]["files"], 0)
                with self.assertRaisesRegex(AgentBoxError, "PASS review"):
                    self.dispatch(["finish", "7"])
                with self.assertRaisesRegex(AgentBoxError, "fresh independent PASS"):
                    self.run_land(merged=True)
                self.adapter.set_state.assert_not_called()
                self.recover_review(native=native)
                self.assertEqual(self.run_land(merged=True)["state"], "Done")
                self.command.assert_not_called()
                self.adapter.set_state.assert_called_once_with(self.parent, "Done")
                self.adapter.set_state.reset_mock()

    def test_integrated_recovery_with_review_off_requires_validation_and_acceptance(self):
        """Skipping local review cannot substitute merge proof for GitHub acceptance."""
        from agent_box import git_workflow as gw
        from agent_box.errors import AgentBoxError
        gw.git(self.root, "update-ref", "refs/heads/main", self.pr["headRefOid"])
        self.parent.labels = ["ab:tier:1"]
        workflow.evidence_path(self.root, self.parent).unlink()
        with self.assertRaisesRegex(AgentBoxError, "validation"):
            self.run_land(merged=True)
        self.dispatch(["validate", "7", "--", "true"])
        self.assertEqual(self.dispatch(["review", "7"])["review"]["verdict"], "SKIPPED")
        with self.assertRaisesRegex(AgentBoxError, "already integrated scope"):
            self.run_land(merged=True)
        self.adapter.set_state.assert_not_called()
        self.reviews = [approval(self.pr["headRefOid"])]
        with self.assertRaisesRegex(AgentBoxError, "pre-merge scope snapshot"):
            self.run_land(merged=True)
        self.config.workflow.review.policy = "always"
        self.recover_review()
        self.assertEqual(self.run_land(merged=True)["state"], "Done")
        self.command.assert_not_called()

    def test_an_unbound_github_approval_leaves_acceptance_to_the_same_policy_as_local_mode(self):
        """A merged approval GitHub cannot tie to this scope is not acceptance; the policy decides.

        The rule that GitHub mode always demanded a fresh PASS is gone: one review
        policy answers both modes, and a cloud verdict is recorded like any other.
        """
        from agent_box.errors import AgentBoxError
        for policy, accepted in (("off", True), ("auto", True), ("always", False)):
            for reviewed, verdict in ((None, None), (None, "SKIPPED"), ("old-head", "SKIPPED"),
                                      (self.pr["headRefOid"], "SKIPPED")):
                with self.subTest(policy=policy, approval=reviewed, verdict=verdict):
                    self.config.workflow.review.policy = policy
                    self.reviews = [approval(reviewed)] if reviewed else []
                    workflow.save_evidence(self.root, self.parent, {**self.saved, "review": {"verdict": verdict}})
                    if accepted:
                        self.assertEqual(self.run_land(merged=True)["state"], "Done")
                        self.adapter.set_state.assert_called_once_with(self.parent, "Done")
                    else:
                        with self.assertRaisesRegex(AgentBoxError, "fresh independent PASS"):
                            self.run_land(merged=True)
                        self.adapter.set_state.assert_not_called()
                    self.command.assert_not_called()
                    self.adapter.set_state.reset_mock()
        # The same head with a recorded PASS completes under the strictest policy.
        workflow.save_evidence(self.root, self.parent, {**self.saved, "review": {"verdict": "PASS"}})
        self.assertEqual(self.run_land(merged=True)["state"], "Done")

    def test_reconcile_approval_cannot_replace_current_successful_validation(self):
        """Current-head cloud approval still needs a successful check of today's scope."""
        from agent_box.errors import AgentBoxError
        self.reviews = [approval(self.pr["headRefOid"])]
        for validation in ({}, {"exit": 1}, {"command": ["true"]}):
            with self.subTest(validation=validation):
                workflow.save_evidence(self.root, self.parent, {**self.saved, "validation": validation})
                with self.assertRaisesRegex(AgentBoxError, "validation"):
                    self.run_land(merged=True)
                self.adapter.set_state.assert_not_called()
                self.command.assert_not_called()

    def test_reconcile_rechecks_head_after_acceptance_reads(self):
        """Acceptance work must not open a window for completing a newer local commit."""
        from unittest.mock import patch
        from agent_box.errors import AgentBoxError
        evidence = workflow.evidence
        def moving_evidence(*args):
            value = evidence(*args)
            self.advance()
            return value
        with patch.object(workflow, "evidence", side_effect=moving_evidence):
            with self.assertRaisesRegex(AgentBoxError, "heads differ"):
                self.run_land(merged=True)
        self.adapter.set_state.assert_not_called()

    def test_merged_parent_inspection_preserves_validation_after_done_outage(self):
        """Fetching a merged PR before retrying Done must not turn its accepted diff into an empty one."""
        from agent_box import git_workflow as gw
        from agent_box.errors import AgentBoxError
        self.config.workflow.review.policy = "always"
        self.adapter.set_state.side_effect = AgentBoxError("tracker unavailable")
        with self.assertRaisesRegex(AgentBoxError, "tracker unavailable"):
            self.run_land()
        self.adapter.set_state.side_effect = None
        gw.git(self.root, "branch", "-f", "main", "HEAD")
        inspected = self.dispatch_with_pr(["inspect", "7"], self.merged)
        self.assertEqual(inspected["scope"], self.saved["scope"])
        self.assertIn("workflow land 7 merge", inspected["next_step"])
        for args in (["validate", "7", "--", "false"], ["review", "7"], ["approve", "7", "--reason", "New"]):
            with self.subTest(args=args), self.assertRaisesRegex(AgentBoxError, "workflow land 7 merge"):
                self.dispatch_with_pr(args, self.merged)
        self.assertEqual(workflow.read_evidence(self.root, self.parent), self.saved)
        self.assertEqual(self.run_land(merged=True)["state"], "Done")

    def test_same_scope_done_outage_retry_uses_current_acceptance_without_remerge(self):
        """A failed lifecycle write does not invalidate surviving exact-scope acceptance."""
        from agent_box.errors import AgentBoxError
        self.config.workflow.review.policy = "always"
        self.adapter.set_state.side_effect = AgentBoxError("tracker unavailable")
        with self.assertRaisesRegex(AgentBoxError, "tracker unavailable"):
            self.run_land()
        self.command.assert_called_once()
        self.adapter.set_state.side_effect = None
        self.adapter.set_state.reset_mock()
        self.assertEqual(self.run_land(merged=True)["state"], "Done")
        self.command.assert_not_called()
        self.adapter.set_state.assert_called_once_with(self.parent, "Done")

    def approve_github(self):
        self.reviews = [approval(self.pr["headRefOid"])]
        workflow.save_evidence(self.root, self.parent, {**self.saved, "review": {"verdict": "SKIPPED"}})

    def test_interrupted_merge_preserves_a_live_premerge_github_approval(self):
        """A matching human approval can complete the retry without a new local round."""
        from unittest.mock import patch
        from agent_box import github_review
        from agent_box.errors import AgentBoxError

        self.config.workflow.review.policy = "always"
        self.approve_github()
        self.adapter.set_state.side_effect = AgentBoxError("tracker unavailable")
        with self.assertRaisesRegex(AgentBoxError, "tracker unavailable"):
            self.run_land()
        self.adapter.set_state.side_effect = None
        with patch.object(github_review, "paginate", return_value=self.reviews):
            self.assertIn("workflow land 7 merge", self.dispatch_with_pr(["inspect", "7"], self.merged)["next_step"])
            with self.assertRaisesRegex(AgentBoxError, "workflow land 7 merge"):
                self.dispatch_with_pr(["validate", "7", "--", "false"], self.merged)
        with patch.object(github_review, "paginate", return_value=[]):
            self.assertIn("workflow review 7", self.dispatch_with_pr(["inspect", "7"], self.merged)["next_step"])
        self.assertEqual(self.run_land(merged=True)["state"], "Done")

    def test_github_approval_is_saved_before_merge_and_recovers_same_scope_tracker_failure(self):
        """The observed cloud approval must survive a failed Done write without remerging."""
        from unittest.mock import patch
        from agent_box.errors import AgentBoxError
        self.approve_github()
        save = workflow.save_evidence

        def save_before_merge(*args):
            self.command.assert_not_called()
            return save(*args)

        self.adapter.set_state.side_effect = AgentBoxError("tracker unavailable")
        with patch.object(workflow, "save_evidence", side_effect=save_before_merge):
            with self.assertRaisesRegex(AgentBoxError, "tracker unavailable"):
                self.run_land()
        self.command.assert_called_once()
        saved = workflow.read_evidence(self.root, self.parent)
        self.assertEqual(saved["github_approval"], {
            "scope": self.saved["scope"], "head": self.pr["headRefOid"], "url": self.pr["url"],
            "branch": self.pr["headRefName"], "base": "main"})
        self.adapter.set_state.side_effect = None
        self.adapter.set_state.reset_mock()
        self.assertEqual(self.run_land(merged=True)["state"], "Done")
        self.command.assert_not_called()
        self.adapter.set_state.assert_called_once_with(self.parent, "Done")

    def test_approved_merge_survives_card_edits_after_merge(self):
        """The approval bound to the merged head stays acceptance when only the card changes afterwards."""
        from dataclasses import replace
        from agent_box.errors import AgentBoxError
        self.approve_github()
        self.adapter.set_state.side_effect = AgentBoxError("tracker unavailable")
        with self.assertRaisesRegex(AgentBoxError, "tracker unavailable"):
            self.run_land()
        self.adapter.set_state.side_effect = None
        self.adapter.set_state.reset_mock()
        self.parent = replace(self.parent, description="## Acceptance\n- [x] Clarified requirements",
                              labels=["ab:tier:3"])
        self.assertEqual(self.run_land(merged=True)["state"], "Done")
        self.command.assert_not_called()

    def test_inspecting_open_approval_does_not_authorize_a_later_external_merge(self):
        """Read-only inspection must not bind approval to requirements on another merge path."""
        # Under always the approval is the only acceptance on offer, so binding it
        # during inspection would be the difference between refusing and merging.
        self.config.workflow.review.policy = "always"
        self.approve_github()
        self.assertEqual(self.run_land(action="inspect")["blockers"], [])
        self.assertNotIn("github_approval", workflow.read_evidence(self.root, self.parent))
        from agent_box.errors import AgentBoxError
        with self.assertRaisesRegex(AgentBoxError, "pre-merge scope snapshot"):
            self.run_land(merged=True)
        self.adapter.set_state.assert_not_called()

    def test_card_edits_during_network_keep_acceptance(self):
        """A reworded title or checked item while GitHub answers is not new work to validate again."""
        from dataclasses import replace
        original = self.parent
        for phase in ("find", "view", "threads"):
            for change in ({"title": "New goal"}, {"description": "- [x] Different acceptance"}):
                self.parent = original
                self.adapter.set_state.reset_mock()
                with self.subTest(phase=phase, change=change):
                    result = self.run_land(phase, lambda: setattr(self, "parent", replace(original, **change)))
                    self.assertEqual(result["state"], "Done")
                    self.command.assert_called_once()

    def test_reopened_children_and_unchecked_root_after_feedback_block_merge(self):
        """Completion checks use new tracker snapshots even when normalized scope is unchanged."""
        from dataclasses import replace
        from agent_box import workflow
        from agent_box.errors import AgentBoxError
        self.parent = replace(self.parent, children=["8"])
        self.saved["scope"] = workflow.scope(self.root, "main")
        workflow.save_evidence(self.root, self.parent, self.saved)
        with self.assertRaisesRegex(AgentBoxError, "subtasks"):
            self.run_land("threads", lambda: setattr(self, "child", replace(self.child, state="In progress")))
        self.command.assert_not_called()
        self.child = replace(self.child, state="Done")
        with self.assertRaisesRegex(AgentBoxError, "checklist"):
            self.run_land("threads", lambda: setattr(self, "parent", replace(self.parent, description="## Acceptance\n- [ ] accepted")))
        self.command.assert_not_called()
        self.adapter.set_state.assert_not_called()

    def test_local_head_advanced_during_feedback_cannot_merge_old_pr(self):
        """The local head check must follow the last feedback network request."""
        from agent_box.errors import AgentBoxError
        with self.assertRaisesRegex(AgentBoxError, "heads differ"):
            self.run_land("threads", self.advance)
        self.command.assert_not_called()
        self.adapter.set_state.assert_not_called()

    def test_local_head_advanced_during_merge_result_cannot_complete_old_work(self):
        """An actual merge of the accepted PR cannot finish a newer local head."""
        from agent_box.errors import AgentBoxError
        with self.assertRaisesRegex(AgentBoxError, "heads differ|not merged"):
            self.run_land("result", self.advance)
        self.command.assert_called_once()
        self.adapter.set_state.assert_not_called()

    def test_completion_changed_during_merge_result_prevents_done(self):
        """A successful GitHub merge does not waive another owner or an unchecked item."""
        from dataclasses import replace
        from agent_box.errors import AgentBoxError
        original = self.parent
        for change in ({"assignees": ["2"]}, {"description": "## Acceptance\n- [ ] accepted"}):
            self.parent = original
            with self.subTest(change=change):
                with self.assertRaises(AgentBoxError):
                    self.run_land("result", lambda: setattr(self, "parent", replace(original, **change)))
                self.command.assert_called_once()
                self.adapter.set_state.assert_not_called()

    def test_fetched_base_divergence_is_advisory_for_a_github_parent(self):
        """An independent origin advance should be visible while the same reviewed fork can still land."""
        from pathlib import Path
        from unittest.mock import patch
        from agent_box import git_workflow as gw

        self.parent.state = self.child.state = "In progress"
        self.parent.children = ["8"]
        self.child.assignees = ["1"]
        gw.git(self.root, "switch", "-c", "independent", "main")
        gw.git(self.root, "commit", "--allow-empty", "-m", "independent default branch work")
        base_head = gw.head_sha(self.root)
        gw.git(self.root, "update-ref", "refs/remotes/origin/main", base_head)
        gw.git(self.root, "switch", "-c", "ab/8-child", "ab/7-parent")
        self.advance()
        self.dispatch(["validate", "8", "--", "true"])
        finished = self.dispatch(["finish", "8"])
        self.assertEqual(finished["parent_base_change"]["base_head"], base_head)
        self.child.state = "Done"
        head = gw.head_sha(self.root)
        self.pr["headRefOid"] = self.merged["headRefOid"] = head

        with patch.object(workflow, "claim", return_value=(self.parent, False)):
            resumed = self.dispatch(["begin", "7", "--resume"])
        inspected = self.dispatch(["inspect", "7"])
        change = inspected["base_change"]
        self.assertEqual((change["base"], change["base_head"], change["status"]), ("main", base_head, "diverged"))
        self.assertIn(change["message"], resumed["warnings"])
        self.assertIn(change["message"], inspected["warnings"])
        self.assertIn("Check the pull request", change["message"])
        self.assertTrue(inspected["acceptance"]["available"])
        validated = self.dispatch(["validate", "7", "--", "true"])
        self.assertEqual(validated["scope"], workflow.scope_fingerprint(head, self.saved["base_head"]))

        self.config.workflow.review.policy = "always"
        self.config.workflow.review.github_provider = "local"
        report = Path(self.temporary.name) / "divergence-review.md"
        report.write_text("Verdict: PASS\n\nReviewed the unchanged fork.\n")
        with patch.object(workflow, "session_provider", return_value="claude"):
            opened = self.dispatch(["review", "7", "--native", "--provider", "claude"])
            self.dispatch(["review", "7", "--result", str(report), "--provider", "claude", "--model", "m",
                           f"--round={opened['round']}"])
        inspected = self.dispatch(["inspect", "7"])
        self.assertEqual(inspected["review"]["independent_verdict"], "PASS")
        self.assertEqual(inspected["scope"], validated["scope"])
        self.dispatch(["approve", "7", "--reason", "Accepted the reviewed scope."])
        self.assertEqual(self.dispatch(["finish", "7"])["state"], "In review")
        self.parent.state = "In review"
        self.assertEqual(self.run_land()["state"], "Done")

    def test_changed_base_scope_during_feedback_or_result_invalidates_acceptance(self):
        """If the base absorbs reviewed work, old diff acceptance cannot authorize the new scope."""
        from agent_box import git_workflow as gw
        from agent_box.errors import AgentBoxError
        original = gw.local_branch_head(self.root, "main")
        for phase in ("threads", "result"):
            gw.git(self.root, "update-ref", "refs/heads/main", original)
            with self.subTest(phase=phase):
                with self.assertRaisesRegex(AgentBoxError, "validation|scope"):
                    self.run_land(phase, lambda: gw.git(self.root, "update-ref", "refs/heads/main", self.pr["headRefOid"]))
                self.assertEqual(self.command.call_count, 0 if phase == "threads" else 1)
                self.adapter.set_state.assert_not_called()

    def test_reconcile_rechecks_head_and_checklist_after_remote_lookup(self):
        """The remote branch lookup is itself a network window before Done."""
        from dataclasses import replace
        from agent_box.errors import AgentBoxError
        with self.assertRaisesRegex(AgentBoxError, "checklist"):
            self.run_land("remote", lambda: setattr(self, "parent", replace(self.parent, description="- [ ] accepted")),
                          merged=True)
        self.adapter.set_state.assert_not_called()
        self.parent = replace(self.parent, description="- [x] accepted")
        with self.assertRaisesRegex(AgentBoxError, "not merged"):
            self.run_land("remote", self.advance, merged=True)
        self.adapter.set_state.assert_not_called()

    def test_reconcile_rechecks_current_requirements_and_constraints_after_remote_lookup(self):
        """A merged PR cannot mask an unfinished child, another owner or a blocker."""
        from dataclasses import replace
        from agent_box.errors import AgentBoxError
        original = self.parent
        self.child = replace(self.child, state="In progress")
        for change in ({"children": ["8"]}, {"assignees": ["2"]}, {"blockers": ["8"]}):
            self.parent = original
            with self.subTest(change=change):
                with self.assertRaises(AgentBoxError):
                    self.run_land("remote", lambda: setattr(self, "parent", replace(original, **change)),
                                  merged=True)
                self.command.assert_not_called()
                self.adapter.set_state.assert_not_called()

    def test_already_done_after_remote_lookup_needs_no_acceptance_or_lifecycle_write(self):
        """A concurrent successful completion retains ref checks without rewriting Done."""
        from dataclasses import replace
        from unittest.mock import patch
        workflow.evidence_path(self.root, self.parent).unlink()
        with patch.object(workflow, "evidence") as evidence:
            result = self.run_land("remote", lambda: setattr(self, "parent", replace(self.parent, state="Done")),
                                   merged=True)
        self.assertEqual(result["state"], "Done")
        evidence.assert_not_called()
        self.adapter.set_state.assert_not_called()
        self.command.assert_not_called()

    def test_landing_an_open_or_an_already_merged_pull_request_refuses_dirty_work(self):
        """Dropping unused scope reads must retain their clean-worktree prerequisite."""
        from agent_box.errors import AgentBoxError
        (self.root / "change.py").write_text("uncommitted work\n")
        for merged in (False, True):
            with self.subTest(merged=merged):
                with self.assertRaisesRegex(AgentBoxError, "clean"):
                    self.run_land(merged=merged)
                self.command.assert_not_called()
                self.adapter.set_state.assert_not_called()

    def test_current_merge_and_merge_queue_preserve_completion_boundary(self):
        """Confirmed current work completes; a queued PR remains In review."""
        merged = self.merged
        self.merged = self.pr
        self.assertEqual(self.run_land()["state"], "OPEN")
        self.adapter.set_state.assert_not_called()
        self.merged = merged
        self.assertEqual(self.run_land()["state"], "Done")
        merge, = (call for call in self.command.call_args_list if call.args[1:3] == ("pr", "merge"))
        self.assertIn("--squash", merge.args)
        self.adapter.set_state.assert_called_once_with(self.parent, "Done")
