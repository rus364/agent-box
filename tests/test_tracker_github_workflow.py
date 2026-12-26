"""GitHub-specific workflow edges: PR bodies that would close tasks, and draft cards."""
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from unittest.mock import patch

from agent_box import github_workflow, provider_runner, workflow, workflow_state
from agent_box import git_workflow as gw
from agent_box.config import Config
from agent_box.errors import AgentBoxError
from agent_box.repo_binding import Binding
from agent_box.tracker.core import TrackerError
from agent_box.tracker.github_extensions import run
from github_fixtures import REPO, issue, writable
from workflow_fixtures import repository


class ClosingKeywordTests(unittest.TestCase):
    def body(self, text):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        path = Path(directory.name) / "body.md"
        path.write_text(text, encoding="utf-8")
        return path

    def open_pr(self, path, existing):
        tracker, _ = writable([issue(1, status="In review")])
        task = tracker.get("1")
        config = Config()
        config.credentials.github.token = True
        args = SimpleNamespace(command="pr", body_file=path, title="T", draft=True)
        with patch.object(github_workflow, "gh", side_effect=[existing, "created"]) as command, \
                patch.object(github_workflow, "view", return_value={"number": 5}), \
                patch.object(gw, "github_origin", return_value="octo/app"), \
                patch.object(gw, "current_branch", return_value="ab/1-x"), \
                patch.object(gw, "push_parent"):
            self.command = command
            return github_workflow._operate(args, Path("/repo"), config, tracker, task, task,
                                            {"branch": "ab/1-x", "base": "main"}, {"validation": {"exit": 0}}, [task])

    def test_new_pr_keeps_issue_targets_and_the_callers_file(self):
        """Only the submitted copy should lose the actions that close tracker issues on merge."""
        body = "Closes #12. Fixes: octo/app#3. resolved https://github.com/octo/app/issues/9. Refs #4.\n"
        path = self.body(body)
        result = self.open_pr(path, [])
        created = self.command.call_args
        self.assertEqual(created.args[1:3], ("pr", "create"))
        self.assertEqual(created.args[-3:], ("--body-file", "-", "--draft"))
        self.assertEqual(created.kwargs["stdin"],
                         "Refs #12. Refs octo/app#3. Refs https://github.com/octo/app/issues/9. Refs #4.\n")
        self.assertEqual(result["body_rewrites"][0], {"from": "Closes #12", "to": "Refs #12"})
        self.assertEqual(len(result["body_rewrites"]), 3)
        self.assertEqual(path.read_text(), body)
        self.assertEqual(github_workflow.prepare_body(SimpleNamespace(), lambda: self.fail("read for another tracker")),
                         (None, []))

    def test_a_reused_pull_request_is_checked_by_its_own_body(self):
        """Existing text belongs to the author, who needs the exact command to correct it."""
        existing = [{"number": 5, "state": "OPEN", "url": "https://github.com/octo/app/pull/5", "body": "Closes #1"}]
        path = self.body("Fixes #2.")
        with self.assertRaisesRegex(AgentBoxError, "pull/5 would close issues.*gh pr edit 5 --repo octo/app --body-file -"):
            self.open_pr(path, existing)
        self.command.assert_called_once()
        existing[0]["body"] = "Implements task #1 and closes the gap."
        self.assertEqual(self.open_pr(path, existing), {"number": 5})
        self.command.assert_called_once()


class DraftTests(unittest.TestCase):
    def test_drafts_are_listed_and_converted_into_issues_on_the_same_card(self):
        tracker, client = writable([issue(1, status="Ready")],
                                   draft_items=[{"item": "D1", "title": "Idea", "status": "Ready"}])
        self.assertEqual(run(tracker, ["drafts", "list"]), [{"item": "D1", "title": "Idea", "body": ""}])
        converted = run(tracker, ["drafts", "convert", "D1"])
        self.assertEqual((converted["id"], converted["title"], converted["state"]), ("2", "Idea", "Ready"))
        self.assertEqual(client.draft_items, [])

    def test_converting_something_that_is_not_a_draft_writes_nothing(self):
        tracker, client = writable([issue(1, status="Ready")])
        with self.assertRaisesRegex(TrackerError, "not a draft item"):
            run(tracker, ["drafts", "convert", "I-2-1"])
        self.assertEqual(client.writes, [])


class FinishTests(unittest.TestCase):
    def test_finished_subtask_is_a_completed_issue_in_done(self):
        """workflow finish needs nothing GitHub-specific: Done reaches both the issue and its card."""
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        root = repository(directory.name)
        tracker, client = writable([issue(1, status="Ready", title="Parent", children=[2]),
                                    issue(2, status="Ready", title="Child", parent=1)], login="octocat")
        config = Config()
        config.workflow.enabled = True
        config.workflow.review.policy = "off"
        config.workflow.sync.policy = "off"
        state = Path(directory.name) / "state"
        binding = Binding("github", "https://api.github.com", "octo/2")
        for item in (patch.object(workflow, "effective_config", return_value=config),
                     patch.object(workflow, "repository_root", return_value=root),
                     patch.object(Binding, "session", return_value=binding),
                     patch.object(workflow, "make_adapter", return_value=tracker),
                     patch.object(workflow, "WORKFLOW_STATE", state),
                     patch.object(workflow_state, "WORKFLOW_STATE", state),
                     patch.object(provider_runner, "WORKFLOW_STATE", state)):
            item.start()
            self.addCleanup(item.stop)

        def step(*argv):
            return workflow.dispatch(workflow.parser().parse_args(list(argv)))

        step("begin", "1")
        step("begin", "2")
        (root / "child.txt").write_text("done\n")
        gw.git(root, "add", "-A")
        gw.git(root, "commit", "-m", "child")
        step("validate", "2", "--", "true")
        client.operations.clear()
        self.assertEqual(step("finish", "2")["state"], "Done")
        # Branch resolution and blocker checks need the same parent.
        self.assertEqual(sum(op == "Issue" and args["number"] == 1 for op, args in client.operations), 1)
        child = client.issues[(REPO, 2)]
        self.assertEqual((child["state"], child["stateReason"], child["status"]), ("CLOSED", "COMPLETED", "Done"))
        self.assertEqual(tracker.get("1").state, "In progress")


if __name__ == "__main__":
    unittest.main()
