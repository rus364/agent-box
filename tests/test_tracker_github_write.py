"""GitHub writes: both halves of the lifecycle, native relations, and the binding as the write boundary."""
import unittest
from unittest.mock import patch

from agent_box.tracker import github_api as api
from agent_box.tracker.core import TrackerError, claim
from github_fixtures import REPO, issue, project, writable
from tracker_fixtures import check_relation_scope


def raw(client, number, repo=REPO):
    return client.issues[(repo, number)]


class LifecycleWriteTests(unittest.TestCase):
    def test_done_moves_the_card_and_closes_the_issue(self):
        tracker, client = writable([issue(1, status="In review")])
        task = tracker.set_state(tracker.get("1"), "Done")
        self.assertEqual((task.state, raw(client, 1)["state"], raw(client, 1)["status"]), ("Done", "CLOSED", "Done"))

    def test_failure_between_the_two_writes_is_finished_by_a_rerun(self):
        """The card moves first, so a lost close reads as Unknown instead of a Done nothing revisits."""
        tracker, client = writable([issue(1, status="In review")], fail=["CloseIssue"])
        with self.assertRaises(TrackerError):
            tracker.set_state(tracker.get("1"), "Done")
        stalled = tracker.get("1")
        self.assertEqual(stalled.state, "Unknown")
        self.assertEqual(tracker.set_state(stalled, "Done").state, "Done")
        self.assertEqual(raw(client, 1)["state"], "CLOSED")

    def test_rerun_corrects_a_completed_close_the_board_made_while_ours_was_lost(self):
        tracker, client = writable([issue(1, status="Ready")], auto_close=True, fail=["CloseIssue"])
        with self.assertRaises(TrackerError):
            tracker.set_state(tracker.get("1"), "Done", unimplemented=True)
        self.assertEqual(raw(client, 1)["stateReason"], "COMPLETED")
        task = tracker.set_state(tracker.get("1"), "Done", unimplemented=True)
        self.assertEqual((task.state_reason, raw(client, 1)["stateReason"]), ("closed as not planned", "NOT_PLANNED"))

    def test_not_planned_survives_the_board_closing_the_issue_first(self):
        """Auto-close may close the issue as completed between our writes; the reason given still wins."""
        tracker, client = writable([issue(1, status="Ready")], auto_close=True)
        task = tracker.set_state(tracker.get("1"), "Done", unimplemented=True)
        self.assertEqual((task.state_reason, raw(client, 1)["stateReason"]), ("closed as not planned", "NOT_PLANNED"))

    def test_closing_without_implementation_is_not_planned(self):
        tracker, client = writable([issue(1, status="Ready")])
        task = tracker.set_state(tracker.get("1"), "Done", unimplemented=True)
        self.assertEqual((task.state_reason, raw(client, 1)["stateReason"]), ("closed as not planned", "NOT_PLANNED"))

    def test_leaving_done_reopens_the_issue(self):
        """Reopening on GitHub leaves the card in Done; both halves have to move."""
        tracker, client = writable([issue(1, status="Done", state="CLOSED", reason="COMPLETED")])
        task = tracker.set_state(tracker.get("1"), "Ready")
        self.assertEqual((task.state, raw(client, 1)["state"]), ("Ready", "OPEN"))

    def test_a_status_write_that_shows_late_is_not_a_refusal(self):
        """Project writes and workflows land seconds later; one stale read must not fail the step."""
        tracker, _ = writable([issue(1, status="Ready")], lag=2)
        self.assertEqual(tracker.set_state(tracker.get("1"), "In review").state, "In review")

    def test_closing_is_confirmed_only_once_the_card_reaches_done(self):
        """A closed issue reads as Done from any column, so the card itself must be checked."""
        for lag, confirmed in ((2, True), (10, False)):
            tracker, client = writable([issue(1, status="Ready")], lag=lag)
            with self.subTest(lag=lag):
                if confirmed:
                    tracker.set_state(tracker.get("1"), "Done")
                    self.assertEqual(raw(client, 1)["status"], "Done")
                else:
                    with self.assertRaisesRegex(TrackerError, "not confirmed"):
                        tracker.set_state(tracker.get("1"), "Done")

    def test_a_late_workflow_overwriting_the_column_is_written_again(self):
        """Item closed may land after a quick close and reopen and put the card back in Done."""
        tracker, client = writable([issue(1, status="Done", state="CLOSED", reason="COMPLETED")])
        apply = client.op_SetField

        def overwritten_once(**values):
            result = apply(**values)
            if not getattr(client, "overwrote", False):
                client.overwrote = True
                client.pending.append([0, lambda: client.issues[("octo/app", 1)].update(status="Done")])
            return result
        client.op_SetField = overwritten_once
        task = tracker.set_state(tracker.get("1"), "Ready")
        self.assertEqual((task.state, client.issues[("octo/app", 1)]["status"]), ("Ready", "Ready"))

    def test_reopening_waits_for_the_close_workflow_it_may_still_trigger(self):
        """Item closed from a quick close can land after Ready was already confirmed."""
        tracker, client = writable([issue(1, status="Done", state="CLOSED", reason="COMPLETED")])
        reopen = client.op_ReopenIssue

        def late_item_closed(**values):
            result = reopen(**values)
            client.pending.append([1, lambda: client.issues[("octo/app", 1)].update(status="Done")])
            return result
        client.op_ReopenIssue = late_item_closed
        task = tracker.set_state(tracker.get("1"), "Ready")
        self.assertEqual((task.state, client.issues[("octo/app", 1)]["status"]), ("Ready", "Ready"))

    def test_a_write_that_never_shows_is_reported(self):
        tracker, _ = writable([issue(1, status="Ready")], lag=10)
        with self.assertRaisesRegex(TrackerError, "not confirmed"):
            tracker.set_state(tracker.get("1"), "In review")

    def test_claim_does_not_repeat_a_state_write_after_a_transport_failure(self):
        """A lost confirmation cannot establish a late board workflow overwrote the claim."""
        tracker, client = writable([issue(1, status="Ready")])
        confirm = tracker.confirm

        def interrupted(task_id, check, message):
            if "State transition" in message:
                raise TrackerError("offline", "transport", True)
            return confirm(task_id, check, message)

        with patch.object(tracker, "confirm", side_effect=interrupted), self.assertRaises(TrackerError) as caught:
            claim(tracker, "1")
        self.assertEqual(caught.exception.category, "transport")
        self.assertEqual(client.writes.count("SetField"), 1)

    def test_lost_assignment_confirmation_reports_possible_ownership_before_any_move(self):
        """A failed reread can leave an assigned Ready issue that needs inspection."""
        tracker, client = writable([issue(17, status="Ready")])
        with patch.object(tracker, "confirm", side_effect=TrackerError("offline", "transport", True)), \
                self.assertRaises(TrackerError) as caught:
            claim(tracker, "17")
        self.assertEqual(client.writes, ["ReplaceAssignees"])
        self.assertEqual(raw(client, 17)["assignees"], ["octocat"])
        self.assertEqual((caught.exception.category, caught.exception.retryable), ("transport", True))
        self.assertIn("Task 17", str(caught.exception))
        self.assertIn("assignment may already be in place", str(caught.exception))
        self.assertIn("move to In progress was not attempted", str(caught.exception))

    def test_claim_assigns_the_token_user_and_starts_work(self):
        tracker, client = writable([issue(1, status="Ready")])
        task, started = claim(tracker, "1")
        self.assertEqual((task.assignees, task.state, started), (["octocat"], "In progress", True))
        # The token's user cannot change under one command.
        tracker.identity()
        self.assertEqual([name for name, _ in client.operations].count("Viewer"), 1)


class BoundaryTests(unittest.TestCase):
    def test_issues_off_the_board_or_in_other_repositories_are_never_written(self):
        """Both CLI endpoints and direct writes respect the same project and repository limits."""
        tracker, client = writable([issue(1), issue(2, repo="other/lib", status="Ready"), issue(3, status="Ready")])
        for task_id in ("1", "other/lib#2"):
            with self.subTest(task=task_id), self.assertRaisesRegex(TrackerError, "outside the repository binding"):
                tracker.comment(task_id, "note")
            check_relation_scope(self, tracker, "3", task_id)
        with self.assertRaisesRegex(TrackerError, "outside the repository binding"):
            tracker.relate("3", "blocked-by", "other/lib#2")
        self.assertEqual(client.writes, [])

    def test_board_that_cannot_express_the_state_refuses_before_writing(self):
        tracker, client = writable([issue(1, status="Ready")],
                                   projects={2: project(status=("Backlog", "Ready", "In progress", "Done"))})
        with self.assertRaisesRegex(TrackerError, "In review"):
            tracker.set_state(tracker.get("1"), "In review")
        self.assertEqual(client.writes, [])


class FieldWriteTests(unittest.TestCase):
    def test_final_issue_edit_blocks_overwriting_but_allows_journaling(self):
        """A concurrent description edit must survive both sync operations."""
        tracker, client = writable([issue(1, status="Ready", body="verified")])
        task = tracker.get("1")
        raw(client, 1)["body"] = "newer"
        with patch.object(tracker, "get", return_value=task):
            with self.assertRaisesRegex(TrackerError, "Task changed"):
                tracker.update(task, {"description": "overwrite"})
            self.assertEqual(client.writes, [])
            result = tracker.comment("1", "journal", expected=task)
        self.assertIn("Confirm your edit", result["hint"])
        self.assertEqual(raw(client, 1)["body"], "newer")
        self.assertEqual(raw(client, 1)["comments"], ["journal"])

    def test_update_refuses_a_task_changed_since_it_was_read(self):
        """A Status move changes only the card's timestamp; it must still count as a change."""
        tracker, client = writable([issue(1, status="Ready")])
        stale = tracker.get("1")
        raw(client, 1)["itemUpdatedAt"] = "2026-05-05T00:00:00Z"
        with self.assertRaisesRegex(TrackerError, "Task changed"):
            tracker.update(stale, {"description": "new"})
        self.assertEqual(client.writes, [])

    def test_text_priority_and_assignees_are_written_and_confirmed(self):
        tracker, client = writable([issue(1, status="Ready", priority="Low")])
        task = tracker.update(tracker.get("1"), {"title": "T", "description": "- [x] done", "priority": 3,
                                                 "assignees": ["octocat"]})
        self.assertEqual((task.title, task.description, task.priority, task.assignees),
                         ("T", "- [x] done", 3, ["octocat"]))
        self.assertEqual(tracker.update(task, {"priority": 0}).priority, 0)

    def test_priority_without_its_option_is_refused_before_writing(self):
        cases = [(project(priority=("P0", "P1", "P2")), 3, "no single Priority option High"),
                 (project(priority=("High", "high")), 3, "no single Priority option High"),
                 (project(priority=None), 0, "no single-select Priority field")]
        for board, priority, message in cases:
            tracker, client = writable([issue(1, status="Ready")], projects={2: board})
            with self.subTest(priority=priority, message=message), self.assertRaisesRegex(TrackerError, message):
                tracker.update(tracker.get("1"), {"title": "T", "priority": priority})
            self.assertEqual(client.writes, [])

    def test_create_puts_a_new_issue_on_the_board_in_backlog_under_its_parent(self):
        """Item added and Auto-add sub-issues may be off; the adapter does not rely on them."""
        tracker, client = writable([issue(1, status="In progress")])
        task = tracker.create("octo/2", "Child", "body", parent="1", priority=2)
        self.assertEqual((task.id, task.project, task.state, task.priority, task.parent),
                         ("2", "octo/2", "Backlog", 2, "1"))
        # The link confirmation already includes the column and priority.
        self.assertEqual(sum(op == "Issue" and args["number"] == 2 for op, args in client.operations), 2)
        self.assertEqual(tracker.get("1").children, ["2"])

    def test_create_finishes_when_the_project_auto_adds_the_issue_first(self):
        """A duplicate AddItem reply still leaves one issue with its requested fields and parent."""
        tracker, client = writable([issue(1, status="In progress")])
        transport = api.GitHubClient(client.url, "token")

        def auto_add(projectId, contentId):
            client.node(contentId).update(on=[2], status="Ready")
            return api.mutate(transport, "AddItem", projectId=projectId, contentId=contentId)

        duplicate = {"errors": [{"message": "Content already exists in this project"}]}
        with (patch.object(client, "op_AddItem", side_effect=auto_add),
              patch.object(transport, "request", return_value=duplicate)):
            task = tracker.create("octo/2", "Child", "body", parent="1", priority=3)
        self.assertEqual((task.id, task.project, task.state, task.priority, task.parent),
                         ("2", "octo/2", "Backlog", 3, "1"))
        item_ids = [variables["input"]["itemId"] for name, variables in client.operations if name == "SetField"]
        self.assertEqual(item_ids, ["I-2-2", "I-2-2"])
        self.assertEqual(tracker.get("1").children, ["2"])
        self.assertEqual(client.writes.count("CreateIssue"), 1)

    def test_failure_after_the_issue_exists_names_it(self):
        """An issue left off the board is invisible to search; the error is the only way back to it."""
        tracker, client = writable([], fail=["AddItem"])
        with self.assertRaisesRegex(TrackerError, "Issue #1 .* was created.*Do not create it again") as raised:
            tracker.create("octo/2", "Lost")
        self.assertEqual(raised.exception.category, "unknown-outcome")

    def test_create_with_no_returned_issue_number_is_an_unknown_outcome(self):
        """A successful mutation with an unreadable issue cannot authorize a second creation."""
        tracker, client = writable([])
        with patch.object(client, "op_CreateIssue", return_value={"createIssue": None}), \
                self.assertRaises(TrackerError) as caught:
            tracker.create("octo/2", "New")
        self.assertEqual((caught.exception.category, caught.exception.retryable), ("unknown-outcome", False))
        self.assertEqual(client.writes, ["CreateIssue"])

    def test_create_with_an_unwritable_parent_creates_nothing(self):
        tracker, client = writable([issue(1, repo="other/lib", status="Ready")])
        with self.assertRaises(TrackerError):
            tracker.create("octo/2", "Child", parent="other/lib#1")
        self.assertEqual(client.writes, [])

    def test_failed_tier_attachment_preserves_the_previous_label(self):
        """A failed or silently ignored add must not leave the task untiered."""
        for failed in (True, False):
            tracker, client = writable([issue(1, status="Ready", labels=["ab:tier:1"])],
                                       labels=["ab:tier:1"], fail=["AddLabels"] if failed else [])
            with self.subTest(failed=failed), patch.object(client, "op_AddLabels", return_value={}), \
                    self.assertRaises(TrackerError):
                tracker.set_tier("1", 2)
            self.assertEqual(tracker.get("1").labels, ["ab:tier:1"])
            self.assertNotIn("RemoveLabels", client.writes)

    def test_tier_verification_detects_another_concurrent_tier(self):
        """Checking only the removed label misses a third tier attached during the change."""
        tracker, client = writable([issue(1, status="Ready", labels=["ab:tier:1"])], labels=["ab:tier:1"])
        remove = client.op_RemoveLabels

        def race(**values):
            result = remove(**values)
            raw(client, 1)["labels"].append("ab:tier:3")
            return result

        with patch.object(client, "op_RemoveLabels", side_effect=race), self.assertRaises(TrackerError):
            tracker.set_tier("1", 2)

    def test_tier_and_normalized_labels_replace_only_their_own(self):
        tracker, client = writable([issue(1, status="Ready", labels=["bug", "ab:tier:1"])], labels=["bug", "ab:tier:1"])
        self.assertEqual(sorted(tracker.set_tier("1", 3).labels), ["ab:tier:3", "bug"])
        self.assertIn("ab:normalized", tracker.set_normalized("1").labels)
        self.assertEqual(sorted(tracker.set_normalized("1", False).labels), ["ab:tier:3", "bug"])
        self.assertEqual(sum(op == "Repository" and args["label"] == "ab:normalized"
                             for op, args in client.operations), 1)


class RelationWriteTests(unittest.TestCase):
    def setUp(self):
        self.tracker, self.client = writable([issue(n, status="Ready") for n in range(1, 5)])

    def test_local_issue_spellings_share_one_relation_and_cannot_link_to_self(self):
        """Both endpoints must compare as canonical IDs for removal, confirmation and cycle checks."""
        for kind in ("parent", "child", "blocks", "blocked-by", "related", "duplicate"):
            with self.subTest(kind=kind):
                self.tracker.relate(" 001 ", kind, "OCTO/App#02")
                self.assertTrue(self.tracker.related_to("1", kind, "2"))
                self.tracker.relate("octo/app#1", kind, " 002 ", remove=True)
                self.assertFalse(self.tracker.related_to("1", kind, "2"))
        before = list(self.client.writes)
        with self.assertRaisesRegex(TrackerError, "Invalid relation"):
            self.tracker.relate("3", "related", "octo/app#03")
        self.assertEqual(self.client.writes, before)

    def test_duplicate_closure_checks_unintegrated_work_before_writing(self):
        """The GitHub closing reason must obey the same branch check as Done."""
        from agent_box import git_workflow
        from agent_box.tracker import cli

        raw(self.client, 1)["parent"] = 2
        args = cli.parser().parse_args(["relation", "1", "duplicate", "2"])
        with (patch.object(cli, "context", return_value=(self.tracker, self.tracker.binding, "/repo")),
              patch.object(git_workflow, "has_origin", return_value=False),
              patch.object(git_workflow, "task_branches", return_value=["ab/1-work"]) as check):
            with self.assertRaisesRegex(TrackerError, "ab/1-work"):
                cli.dispatch(args)
            self.assertEqual(self.client.writes, [])
            check.assert_called_once_with("/repo", "1")
            check.return_value = []
            for remove in (False, True):
                with self.subTest(remove=remove):
                    args.remove = remove
                    self.client.operations.clear()
                    cli.dispatch(args)
                    reads = [params["number"] for name, params in self.client.operations if name == "Issue"]
                    self.assertEqual(reads, [1, 2, 1])
                    self.assertEqual(check.call_count, 2)

    def test_every_kind_is_added_and_removed_natively(self):
        from agent_box.tracker import cli

        cases = [("parent", lambda: self.tracker.get("1").parent == "2"),
                 ("child", lambda: "2" in self.tracker.get("1").children),
                 ("blocks", lambda: "1" in self.tracker.get("2").blockers),
                 ("blocked-by", lambda: "2" in self.tracker.get("1").blockers),
                 ("related", lambda: "1" in self.tracker.get("2").related)]
        for kind, present in cases:
            with self.subTest(kind=kind):
                self.client.operations.clear()
                with patch.object(cli, "context", return_value=(self.tracker, self.tracker.binding, "/repo")):
                    cli.dispatch(cli.parser().parse_args(["relation", "1", kind, "2"]))
                # Preflight sees both issues. Only an outgoing block needs the other side again.
                reads = [args["number"] for name, args in self.client.operations if name == "Issue"]
                self.assertEqual(reads, [1, 2, 1, 2] if kind == "blocks" else [1, 2, 1])
                self.assertTrue(present())
                self.tracker.relate("1", kind, "2", remove=True)
                self.assertFalse(present())

    def test_cycles_and_second_parents_are_refused(self):
        self.tracker.relate("1", "blocked-by", "2")
        with self.assertRaisesRegex(TrackerError, "cycle"):
            self.tracker.relate("2", "blocked-by", "1")
        self.tracker.relate("3", "parent", "1")
        with self.assertRaisesRegex(TrackerError, "different parent"):
            self.tracker.relate("3", "parent", "2")

    def test_marking_a_duplicate_closes_it_and_unmarking_keeps_it_closed(self):
        """GitHub records a duplicate only as a closing reason, and unmarking does not reopen."""
        task = self.tracker.relate("1", "duplicate", "2")
        self.assertEqual((task.state, task.state_reason), ("Done", "closed as a duplicate of 2"))
        task = self.tracker.relate("1", "duplicate", "2", remove=True)
        self.assertEqual((task.state, raw(self.client, 1)["duplicateOf"]), ("Done", None))
        with self.assertRaisesRegex(TrackerError, "only an open issue"):
            self.tracker.relate("1", "duplicate", "3")

    def test_marking_again_after_reopening_closes_the_issue_again(self):
        """Reopening drops GitHub's duplicate mark, so a second mark is a fresh close."""
        self.tracker.relate("1", "duplicate", "2")
        self.tracker.set_state(self.tracker.get("1"), "Ready")
        task = self.tracker.relate("1", "duplicate", "2")
        self.assertEqual((task.state, raw(self.client, 1)["state"], raw(self.client, 1)["status"]),
                         ("Done", "CLOSED", "Done"))

    def test_duplicate_on_a_broken_board_writes_nothing_and_a_rerun_finishes_the_card(self):
        board = self.client.projects[2]["fields"]["nodes"][1]
        done = board["options"].pop()
        with self.assertRaisesRegex(TrackerError, "Done"):
            self.tracker.relate("1", "duplicate", "2")
        self.assertEqual(self.client.writes, [])
        board["options"].append(done)
        self.client.op_CloseIssue(issueId=f"N-{REPO}-1", stateReason="DUPLICATE", duplicateIssueId=f"N-{REPO}-2")
        self.tracker._projects.clear()
        self.tracker.relate("1", "duplicate", "2")
        self.assertEqual(raw(self.client, 1)["status"], "Done")


if __name__ == "__main__":
    unittest.main()
