"""Maintaining many tasks at once: closing unbuilt work, checking items, marking Done.

Closing tasks the workflow never implemented used to need the provider's own
bulk-update extension, and every checklist item cost its own description write.
These tests protect the replacements together with the refusal that keeps the
shortcut honest: a task branch holding commits nothing has integrated is
unfinished work, not a card to close by hand.
"""
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from agent_box import git_workflow as gw, workflow_state
from agent_box.errors import AgentBoxError
from agent_box.repo_binding import Binding
from agent_box.tracker import cli, extensions, vikunja_api
from agent_box.tracker.core import NORMALIZED_LABEL, TrackerError, checkboxes, checklist_revision
from agent_box.tracker.vikunja import VikunjaAdapter
from tracker_fixtures import NativeClient, NormalizationClient, board, check_relation_scope, task
from workflow_fixtures import clone, origin_path, repository


class MaintenanceTests(unittest.TestCase):
    def setUp(self):
        self.client = NormalizationClient()
        self.binding = Binding('vikunja', self.client.url, '1', True)
        self.adapter = VikunjaAdapter(self.client.url, 'token', self.binding, self.client)
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.root = repository(self.directory.name)
        context = patch.object(cli, 'context', return_value=(self.adapter, self.binding, self.root))
        context.start()
        self.addCleanup(context.stop)

    def run_cli(self, *args):
        return cli.dispatch(cli.parser().parse_args(args))

    def commit_on(self, branch):
        gw.git(self.root, 'switch', '-c', branch)
        (self.root / branch.replace('/', '-')).write_text('work')
        gw.git(self.root, 'add', '-A')
        gw.git(self.root, 'commit', '-m', 'work')
        gw.git(self.root, 'switch', 'main')

    def test_tasks_that_were_never_implemented_close_with_one_journalled_reason(self):
        """Closing decided-elsewhere cards must not need the provider's bulk extension."""
        closed = self.run_cli('state', '5', '8', 'Done', '--reason', 'In Aufgabe 12 gelöst')
        self.assertNotIn('description', closed[0])
        self.assertEqual([(row['id'], row['state']) for row in closed], [('5', 'Done'), ('8', 'Done')])
        self.assertEqual([entry['comment'] for entry in self.client.journal[5]], ['In Aufgabe 12 gelöst'])
        self.assertEqual([entry['comment'] for entry in self.client.journal[8]], ['In Aufgabe 12 gelöst'])

    def test_closing_without_a_reason_still_sends_the_user_to_the_workflow(self):
        """The shortcut is for unbuilt work; implemented work still proves integration."""
        with self.assertRaisesRegex(TrackerError, 'workflow inspect 5'):
            self.run_cli('state', '5', 'Done')
        self.assertEqual(self.client.writes, [])
        with self.assertRaisesRegex(TrackerError, 'belongs to Done'):
            self.run_cli('state', '5', 'Ready', '--reason', 'Nicht mehr nötig')
        self.assertEqual(self.client.writes, [])

    def test_a_branch_whose_commits_nothing_contains_stops_the_whole_batch(self):
        """Closing that task by hand would abandon commits finish or land would move."""
        self.commit_on('ab/5-work')
        with self.assertRaisesRegex(TrackerError, 'ab/5-work.*workflow inspect 5'):
            self.run_cli('state', '8', '5', 'Done', '--reason', 'Nicht mehr nötig')
        self.assertEqual(self.client.writes, [])
        gw.git(self.root, 'merge', '--ff-only', 'ab/5-work')
        closed = self.run_cli('state', '8', '5', 'Done', '--reason', 'Nicht mehr nötig')
        self.assertEqual([row['state'] for row in closed], ['Done', 'Done'])

    def test_a_branch_another_checkout_pushed_further_is_still_unintegrated(self):
        """The local tip does not speak for the branch; origin may hold newer commits."""
        self.commit_on("ab/5-work")
        gw.git(self.root, "push", "-q", "origin", "ab/5-work")
        gw.git(self.root, "merge", "--ff-only", "ab/5-work")
        gw.git(self.root, "switch", "ab/5-work")
        (self.root / "later.txt").write_text("later")
        gw.git(self.root, "add", "-A")
        gw.git(self.root, "commit", "-m", "later work")
        gw.git(self.root, "push", "-q", "origin", "ab/5-work")
        gw.git(self.root, "reset", "--hard", "HEAD~1")
        gw.git(self.root, "switch", "main")
        with self.assertRaisesRegex(TrackerError, "ab/5-work"):
            self.run_cli("state", "5", "Done", "--reason", "Nicht mehr nötig")
        self.assertEqual(self.client.writes, [])
        gw.git(self.root, "merge", "--ff-only", "origin/ab/5-work")
        self.assertEqual(self.run_cli("state", "5", "Done", "--reason", "Nicht mehr nötig")[0]["state"], "Done")

    def test_a_branch_only_origin_knows_about_stops_the_close_until_it_is_fetched(self):
        """Another checkout can create the branch; this one would never see it locally."""
        other = clone(self.directory.name, "other")
        gw.git(other, "switch", "-c", "ab/5-work")
        (other / "elsewhere.txt").write_text("work")
        gw.git(other, "add", "-A")
        gw.git(other, "commit", "-m", "work elsewhere")
        gw.git(other, "push", "-q", "origin", "ab/5-work")
        with self.assertRaisesRegex(TrackerError, "has not fetched"):
            self.run_cli("state", "5", "Done", "--reason", "Nicht mehr nötig")
        gw.git(self.root, "fetch", "-q", "origin")
        with self.assertRaisesRegex(TrackerError, "workflow inspect 5"):
            self.run_cli("state", "5", "Done", "--reason", "Nicht mehr nötig")
        self.assertEqual(self.client.writes, [])
        gw.git(self.root, "merge", "--ff-only", "origin/ab/5-work")
        self.assertEqual(self.run_cli("state", "5", "Done", "--reason", "Nicht mehr nötig")[0]["state"], "Done")

    def test_an_origin_that_cannot_be_read_stops_the_close(self):
        """Reading nothing from origin must not be read as origin holding nothing."""
        origin = str(origin_path(self.directory.name))
        for url in (origin, origin + ".mirror"):
            gw.git(self.root, "remote", "set-url", "--add", "--push", "origin", url)
        with self.assertRaisesRegex(TrackerError, "no single push destination"):
            self.run_cli("state", "5", "Done", "--reason", "Nicht mehr nötig")
        self.assertEqual(self.client.writes, [])

    def test_a_checkout_without_an_origin_answers_from_its_own_refs(self):
        """A remote that was never configured holds nothing, and the refusal names no remedy."""
        gw.git(self.root, "remote", "remove", "origin")
        self.assertEqual(self.run_cli("state", "5", "Done", "--reason", "Nicht mehr nötig")[0]["state"], "Done")
        self.commit_on("ab/8-work")
        with self.assertRaisesRegex(TrackerError, "ab/8-work.*no origin"):
            self.run_cli("state", "8", "Done", "--reason", "Nicht mehr nötig")

    def test_a_base_another_checkout_advanced_asks_for_a_fetch_not_for_landing(self):
        """The work is landed; only this clone has not heard, and the remedy is a fetch."""
        self.commit_on("ab/5-work")
        gw.git(self.root, "push", "-q", "origin", "ab/5-work")
        other = clone(self.directory.name, "other")
        gw.git(other, "merge", "--no-ff", "-m", "land the work", "origin/ab/5-work")
        gw.git(other, "push", "-q", "origin", "main")
        with self.assertRaisesRegex(TrackerError, "has not fetched"):
            self.run_cli("state", "5", "Done", "--reason", "Nicht mehr nötig")
        self.assertEqual(self.client.writes, [])
        gw.git(self.root, "fetch", "-q", "origin")
        self.assertEqual(self.run_cli("state", "5", "Done", "--reason", "Nicht mehr nötig")[0]["state"], "Done")

    def test_work_the_parent_branch_already_carries_may_be_closed_by_hand(self):
        """A subtask branch outlives its integration in a clone; its commits are not lost."""
        self.client.tasks[8]['related_tasks'] = {'parenttask': [{'id': 5}]}
        gw.git(self.root, 'switch', '-c', 'ab/5-parent')
        gw.git(self.root, 'switch', '-c', 'ab/8-child')
        (self.root / 'child.txt').write_text('work')
        gw.git(self.root, 'add', '-A')
        gw.git(self.root, 'commit', '-m', 'child work')
        gw.git(self.root, 'switch', 'ab/5-parent')
        gw.git(self.root, 'merge', '--ff-only', 'ab/8-child')
        gw.git(self.root, 'switch', 'main')
        self.assertEqual(self.run_cli('state', '8', 'Done', '--reason', 'In der Elternaufgabe enthalten')[0]['state'], 'Done')
        with self.assertRaisesRegex(TrackerError, 'ab/5-parent'):
            self.run_cli('state', '5', 'Done', '--reason', 'Nicht mehr nötig')

    def test_a_batch_moves_nothing_until_every_named_task_is_reachable(self):
        """Half a closed batch is worse than none: the user has to reconstruct what moved."""
        with self.assertRaisesRegex(TrackerError, "outside the repository binding: 7"):
            self.run_cli("state", "5", "7", "Done", "--reason", "Nicht mehr nötig")
        self.assertEqual(self.client.writes, [])
        self.assertEqual(self.adapter.get("5").state, "Backlog")

    def test_a_board_that_cannot_be_read_keeps_the_failure_it_had(self):
        """A provider outage is retryable; a misconfigured column is not, and they differ."""
        broken = TrackerError("Vikunja API HTTP 503", "transport", retryable=True)
        with patch.object(self.adapter, "board", side_effect=broken):
            with self.assertRaises(TrackerError) as raised:
                self.run_cli("state", "5", "Done", "--reason", "Nicht mehr nötig")
        self.assertEqual((raised.exception.category, raised.exception.retryable), ("transport", True))
        self.assertEqual(self.client.writes, [])

    def test_reason_already_recorded_counts_as_a_change_even_when_state_was_done(self):
        """A reason can be the only change on a closed card and must not be posted again."""
        self.client.tasks[5]["done"] = True
        comment = self.adapter.comment

        def interrupt(ident, message):
            if ident == "8":
                raise TrackerError("lost reply", "unknown-outcome")
            return comment(ident, message)

        with patch.object(self.adapter, "comment", side_effect=interrupt), \
                patch.object(cli, "unintegrated", return_value=None), self.assertRaises(TrackerError) as caught:
            self.run_cli("state", "5", "8", "Done", "--reason", "Cancelled")
        self.assertEqual(cli.error_detail(caught.exception)["batch"]["changed"], ["5"])
        self.assertEqual(len(self.client.journal[5]), 1)

    def test_the_reason_reaches_the_journal_before_the_task_closes(self):
        """A task closed without the reason it was closed for defeats the whole command."""
        with self.assertRaisesRegex(TrackerError, "must say something"):
            self.run_cli("state", "5", "Done", "--reason", "   ")
        self.assertEqual(self.client.writes, [])
        with patch.object(self.adapter, "set_state", side_effect=TrackerError("transport", "transport")):
            with self.assertRaises(TrackerError):
                self.run_cli("state", "5", "Done", "--reason", "In Aufgabe 12 gelöst")
        self.assertEqual([entry["comment"] for entry in self.client.journal[5]], ["In Aufgabe 12 gelöst"])
        self.assertEqual(self.adapter.get("5").state, "Backlog")

    def test_one_write_records_several_checklist_decisions_for_a_known_revision(self):
        """A per-item write raced with itself and quoted back what the revision proves."""
        self.client.tasks[5]['description'] = '## Abnahme\n- [ ] erste Prüfung\n- [ ] zweite Prüfung\n- [ ] dritte Prüfung\n'
        self.client.revisions['/tasks/5'] = 'rev-1'
        listing = self.run_cli('checklist', '5')
        self.assertEqual([item['index'] for item in listing['items']], [1, 2, 3])
        # A comment or another field moves the task revision, but not the numbered items.
        self.client.revisions['/tasks/5'] = 'rev-2'
        updated = self.run_cli('check', '5', '1', '3', '--revision', listing['revision'])
        self.assertEqual([item['checked'] for item in checkboxes(updated.description)], [True, False, True])
        self.assertEqual([path for path, _ in self.client.writes], ['/tasks/5'])
        undone = self.run_cli('check', '5', '1', '--revision', listing['revision'], '--undo')
        self.assertEqual([item['checked'] for item in checkboxes(undone.description)], [False, False, True])

    def test_the_checklist_revision_covers_the_whole_requirement_and_nothing_else(self):
        """A reworded detail can change what a ticked item claims; other parts of the task cannot."""
        body = "## Goal\nText\n\n## Acceptance\n- [ ] first\n  wrapped detail\n  - nested case\n- [ ] second\n\n## Notes\nMore\n"
        revision = checklist_revision(body)
        for old, new in (("Text", "Other"), ("More", "Less"), ("- [ ] second", "- [x] second")):
            self.assertEqual(checklist_revision(body.replace(old, new)), revision, new)
        for old, new in (("wrapped detail", "another detail"), ("nested case", "harder case"), ("second", "third"),
                         ("- [ ] second\n", "")):
            self.assertNotEqual(checklist_revision(body.replace(old, new)), revision, new)

    def test_a_checklist_read_before_someone_else_edited_it_changes_nothing(self):
        """Without the item text quoted back, the revision is what proves the read is current."""
        self.client.tasks[5]['description'] = '- [ ] erste Prüfung\n'
        self.client.revisions['/tasks/5'] = 'rev-2'
        with self.assertRaisesRegex(TrackerError, 'revision'):
            self.run_cli('check', '5', '1', '--revision', 'rev-1')
        with self.assertRaisesRegex(TrackerError, 'no item 2'):
            self.run_cli('check', '5', '1', '2', '--revision', 'rev-2')
        self.assertEqual(self.client.writes, [])

    def test_an_edit_needs_a_revision_the_provider_actually_returned(self):
        """Without an ETag the comparison would pass on two empty strings and prove nothing."""
        self.client.tasks[5]["description"] = "- [ ] erste Prüfung\n"
        with self.assertRaisesRegex(TrackerError, "reread tracker checklist"):
            self.run_cli("check", "5", "1", "--revision", "")
        self.assertEqual(self.client.writes, [])

    def test_description_sync_refuses_a_stale_revision_and_accepts_current_stdin(self):
        """Only new text at the current revision should cost a write or invalidate other readers."""
        import io
        self.client.tasks[5]["description"] = "Another writer's text"
        self.client.revisions["/tasks/5"] = "rev-new"
        with patch("sys.stdin", io.StringIO("Preserved text with corrected reference\n")):
            with self.assertRaisesRegex(TrackerError, "revision"):
                self.run_cli("update", "5", "--revision", "rev-old", "--description-file", "-")
        self.assertEqual(self.client.writes, [])
        with patch("sys.stdin", io.StringIO("Another writer's text")):
            result = self.run_cli("update", "5", "--revision", "rev-new", "--description-file", "-")
            self.assertIs(result["unchanged"], True)
            self.assertEqual(result["revision"], "rev-new")
        self.assertEqual(self.client.writes, [])
        with patch("sys.stdin", io.StringIO("Preserved text with corrected reference\n")):
            result = self.run_cli("update", "5", "--revision", "rev-new", "--description-file", "-")
        self.assertEqual(result.description, "Preserved text with corrected reference\n")
        self.assertEqual(len(self.client.writes), 1)

    def test_sync_pipes_preserve_utf8_even_when_python_uses_a_legacy_locale(self):
        """A matching JSON reply can hide mojibake saved by the adapter when both pipes use Latin-1."""
        import io
        import os

        self.client.tasks[5]["description"] = "old\n- [x] Test"
        self.client.revisions["/tasks/5"] = "rev"
        description = "Проверка 🔎\n- [x] Test"
        for payload in (b"bad \xff\n- [x] Test", description.encode()):
            stdin = io.TextIOWrapper(io.BytesIO(payload), encoding="latin-1")
            stdout = io.TextIOWrapper(io.BytesIO(), encoding="latin-1", write_through=True)
            with (patch.dict(os.environ, AGENT_BOX_SYNC_PARENT=""), patch("sys.stdin", stdin),
                  patch("sys.stdout", stdout), patch("sys.stderr", io.StringIO())):
                result = cli.main(["update", "5", "--revision", "rev", "--description-file", "-"])
            if payload.startswith(b"bad"):
                self.assertEqual(result, 2)
                self.assertEqual(self.client.writes, [])
            else:
                self.assertEqual(result, 0)
                self.assertEqual(self.client.tasks[5]["description"], description)
                self.assertEqual(json.loads(stdout.buffer.getvalue())["description"], description)

    def test_empty_description_input_never_erases_the_task(self):
        """A heredoc or pipe that failed in a sandbox delivers empty stdin; saving it erased a real task."""
        import io
        self.client.tasks[5]["description"] = "Requirements"
        self.client.revisions["/tasks/5"] = "rev-1"
        for text in ("", " \n\n"):
            with self.subTest(text=text), patch("sys.stdin", io.StringIO(text)):
                with self.assertRaisesRegex(TrackerError, "empty"):
                    self.run_cli("update", "5", "--revision", "rev-1", "--description-file", "-")
        self.assertEqual(self.client.writes, [])

    def test_naming_a_task_by_id_is_no_way_past_the_binding(self):
        """Every task write shares one boundary; a project outside it stays readable only."""
        self.client.tasks[7]["description"] = "- [ ] erste Prüfung\n"
        self.client.revisions["/tasks/7"] = "rev-1"
        for command in (("check", "7", "1", "--revision", "rev-1"), ("normalized", "7"),
                        ("tier", "7", "2"), ("claim", "7")):
            with self.subTest(command=command[0]):
                with self.assertRaisesRegex(TrackerError, "outside the repository binding"):
                    self.run_cli(*command)
        check_relation_scope(self, self.adapter, "5", "7")
        self.assertEqual(self.client.writes, [])
        with self.assertRaisesRegex(TrackerError, "inside the repository binding"):
            self.run_cli("create", "--project", "9", "--title", "Outside", "--description-file", "/dev/null")
        self.assertEqual(self.client.writes, [])

    def test_vikunja_adapter_checks_both_endpoints_and_requires_a_binding_for_writes(self):
        """Canonical IDs read outside the binding cannot authorize edits via an adapter caller."""
        for binding, ident in ((None, "5"), (self.binding, "7")):
            adapter = VikunjaAdapter(self.client.url, "token", binding, self.client)
            found = adapter.get(ident)
            for write in (lambda: adapter.update(found, {"title": "Changed"}),
                          lambda: adapter.comment(ident, "Comment"),
                          lambda: adapter.create(found.project, "New task"),
                          lambda: adapter.set_normalized(ident),
                          lambda: adapter.set_tier(ident, 2),
                          lambda: adapter.relate("8", "related", ident),
                          lambda: adapter.relate(ident, "related", "8")):
                with self.subTest(ident=ident, line=write.__code__.co_firstlineno):
                    with self.assertRaisesRegex(TrackerError, "binding"):
                        write()
                    self.assertFalse(self.client.writes)

    def test_a_moved_task_cannot_be_written_using_a_stale_project(self):
        """A card that left the project since selection is no longer writable."""
        selected = self.adapter.get("5")
        self.client.tasks[5]["project_id"] = 9
        with self.assertRaisesRegex(TrackerError, "binding"):
            self.adapter.set_state(selected, "Ready")
        self.assertFalse(self.client.writes)

    def test_writes_need_a_positive_vikunja_project_id(self):
        """Neither the parent ID of every root nor a readable project name authorizes edits."""
        self.binding.project = "0"
        with self.assertRaisesRegex(TrackerError, "binding"):
            extensions.run(self.adapter, ["projects", "delete", "9", "--force"])
        self.binding.project = "Root"
        with self.assertRaisesRegex(TrackerError, "positive project ID"):
            self.run_cli("relation", "5", "related", "6")
        self.assertFalse(self.client.writes)

    def test_provider_writes_cannot_bypass_the_binding_or_delete_its_root(self):
        """Neither a raw task field nor a destructive provider flag expands repository scope."""
        fields = self.root / "fields.json"
        fields.write_text('{"percent_done": 0.5}')
        for command in (["projects", "delete", "Root", "--force"],
                        ["projects", "delete", "9", "--force"],
                        ["projects", "update", "Outside", "--title", "New"],
                        ["projects", "create", "--parent", "9", "--title", "New"],
                        ["projects", "create", "--title", "New root"],
                        ["board", "move", "9", "--task", "7", "--bucket", "901"],
                        ["labels", "add", "keep", "--task", "7"],
                        ["labels", "remove", "keep", "--task", "7"],
                        ["labels", "delete", "keep", "--force"],
                        ["task-fields", "7", "--file", str(fields)],
                        ["delete-task", "7", "--force"]):
            with self.subTest(command=command), self.assertRaisesRegex(TrackerError, "binding"):
                extensions.run(self.adapter, command)
        self.assertFalse(self.client.writes)
        self.assertEqual(extensions.run(self.adapter, ["task-fields", "8", "--file", str(fields)])["id"], "8")

    def test_unbound_provider_allows_setup_but_not_existing_task_edits(self):
        """Board preparation and project creation have to work before setup can save a binding."""
        adapter = VikunjaAdapter(self.client.url, "token", client=self.client)
        with self.assertRaisesRegex(TrackerError, "binding"):
            extensions.run(adapter, ["labels", "add", "keep", "--task", "5"])
        self.assertFalse(self.client.writes)
        with patch.object(self.client, "post", return_value={"id": 21}):
            self.assertEqual(extensions.run(adapter, ["projects", "create", "--title", "New"])["id"], 21)
        self.assertEqual(extensions.run(adapter, ["board", "init", "1"])[0]["project"], "1")

    def test_provider_bulk_failure_reports_completed_and_pending_patches(self):
        """A failed PATCH leaves later targets untouched even if its own outcome is uncertain."""
        client = NativeClient()
        client.tasks[8] = task(8, 2, 20, 200)
        adapter = VikunjaAdapter(client.url, "token", self.binding, client)
        path = self.root / "bulk.json"
        path.write_text(json.dumps([{"task": key, "changes": {"priority": 4}} for key in (5, 6, 8)]))
        with patch.object(client, "patch", side_effect=[{}, TrackerError("lost", "unknown-outcome")]), \
                self.assertRaises(TrackerError) as caught:
            extensions.run(adapter, ["bulk-update", str(path), "--apply"])
        self.assertEqual(cli.error_detail(caught.exception)["batch"],
                         {"changed": ["5"], "failed": "6", "untouched": ["8"]})

    def test_bulk_update_checks_every_project_before_first_patch(self):
        """A late outside row cannot leave earlier rows edited."""
        client = NativeClient()
        adapter = VikunjaAdapter(client.url, "token", self.binding, client)
        path = self.root / "bulk.json"
        path.write_text(json.dumps([{"task": key, "changes": {"priority": 4}} for key in (5, 7)]))
        with self.assertRaisesRegex(TrackerError, "binding"):
            extensions.run(adapter, ["bulk-update", str(path), "--apply"])
        self.assertFalse(client.writes)

    def test_completed_tasks_are_marked_processed_in_one_call(self):
        """A Done task has nothing left to normalize, so a pass should not read each one."""
        for ident in (5, 6, 8):
            self.client.tasks[ident]['done'] = True
        marked = self.run_cli('normalized', '--done')
        self.assertEqual([row['id'] for row in marked], ['5', '8'])
        self.assertTrue(all(NORMALIZED_LABEL in row['labels'] for row in marked))
        self.assertEqual(self.run_cli('normalized', '--done'), [])
        with self.assertRaisesRegex(TrackerError, "pass --done"):
            self.run_cli("normalized", "5", "--done")

    def test_recursion_searches_inside_the_binding_and_never_widens_it(self):
        """A binding that stops at its root must not label tasks in child projects."""
        self.binding.recursive = False
        self.adapter._scope = None
        for ident in (5, 8):
            self.client.tasks[ident]["done"] = True
        marked = self.run_cli("normalized", "--done", "--recursive")
        self.assertEqual([row["id"] for row in marked], ["5"])
        self.assertNotIn(NORMALIZED_LABEL, self.adapter.get("8").labels)

    def test_a_project_named_outside_the_binding_is_not_marked(self):
        """This command writes to every task it selects, so its scope is the binding's."""
        self.client.tasks[7]["done"] = True
        with self.assertRaisesRegex(TrackerError, "outside the repository binding"):
            self.run_cli("normalized", "--done", "--project", "9")
        self.assertEqual(self.client.writes, [])


def related(**kinds):
    return {kind: [{'id': ident} for ident in idents] for kind, idents in kinds.items()}


class MoveTests(unittest.TestCase):
    """Moving a task tree between bound projects, the only supported way to do it.

    Vikunja keeps a moved task's ID and history but renumbers it and drops the
    card into the target's default column, so a move that only patched the
    project would silently reset every task to Backlog.
    """

    def setUp(self):
        self.client = NativeClient()
        keep = {'id': 1, 'title': 'keep'}
        self.client.tasks = {
            21: task(21, 1, 10, 101, index=3, priority=3, labels=[keep], assignees=[{'id': 7}],
                     related_tasks=related(subtask=[22, 23], blocked=[30])),
            22: task(22, 1, 10, 102, index=4, related_tasks=related(parenttask=[21], subtask=[24])),
            23: task(23, 1, 10, 104, index=5, done=True, related_tasks=related(parenttask=[21])),
            24: task(24, 1, 10, 103, index=6, related_tasks=related(parenttask=[22])),
            30: task(30, 1, 10, 100, index=7, related_tasks=related(blocking=[21])),
            40: task(40, 2, 20, 200, index=1),
            50: task(50, 9, 90, 900, index=1),
        }
        self.client.journal = {21: [{'comment': 'Entscheidung'}, {'comment': 'Fortschritt'}]}
        self.binding = Binding('vikunja', self.client.url, '1', True)
        self.adapter = VikunjaAdapter(self.client.url, 'token', self.binding, self.client)
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.state = Path(directory.name) / 'state'
        self.root = Path(directory.name) / 'repository'
        for target in (patch.object(cli, 'WORKFLOW_STATE', self.state),
                       patch.object(workflow_state, 'WORKFLOW_STATE', self.state),
                       patch.object(cli, 'context', return_value=(
                           self.adapter, self.binding, self.root))):
            target.start()
            self.addCleanup(target.stop)

    def run_cli(self, *args):
        return cli.dispatch(cli.parser().parse_args(args))

    def test_a_parent_moves_with_its_subtree_into_the_columns_it_left(self):
        """Without restoring state every moved card would land in Backlog and lose its place."""
        moved = self.run_cli('move', '21', '--project', '2')
        self.assertEqual([(row['id'], row['project'], row['state'], row['previous_number'], row['number'])
                          for row in moved],
                         [('21', '2', 'Ready', 3, 2), ('22', '2', 'In progress', 4, 3),
                          ('24', '2', 'In review', 6, 4), ('23', '2', 'Done', 5, 5)])
        self.assertNotIn('description', moved[0])
        parent = self.adapter.get('21')
        self.assertEqual((parent.children, parent.blockers, parent.labels, parent.priority, parent.assignees),
                         (['22', '23'], ['30'], ['keep'], 3, ['7']))
        self.assertEqual(len(self.adapter.comments('21')), 2)
        self.assertEqual(self.adapter.get('30').project, '1')
        # Done is read from the task's flag, so only the card itself shows where it lies.
        self.assertEqual(self.client.tasks[23]['buckets'][0]['id'],
                         self.client.boards[2]['views'][0]['done_bucket_id'])

    def test_a_subtask_cannot_leave_its_parent_behind(self):
        """The provider keeps parent and child in one project; a half-moved tree would break it."""
        with self.assertRaisesRegex(TrackerError, 'moves only with its parent.*22'):
            self.run_cli('move', '22', '--project', '2')
        self.assertEqual(self.client.writes, [])

    def test_neither_end_of_a_move_may_leave_the_binding(self):
        """Outside projects stay readable, never writable, from either side of a move."""
        with self.assertRaisesRegex(TrackerError, 'Target project is outside'):
            self.run_cli('move', '21', '--project', '9')
        with self.assertRaisesRegex(TrackerError, 'outside the repository binding: 50'):
            self.run_cli('move', '50', '--project', '2')
        self.assertEqual(self.client.writes, [])

    def test_a_target_board_that_cannot_hold_the_states_stops_the_move_before_it_starts(self):
        """Discovering the missing column after the first patch would strand a task in Backlog."""
        self.client.boards[2] = board(20, 200, done_bucket=203, titles=('Backlog', 'Ready', 'In progress', 'Done'))
        with self.assertRaises(TrackerError) as raised:
            self.run_cli('move', '21', '--project', '2')
        self.assertEqual(raised.exception.category, 'configuration')
        self.assertEqual(self.client.writes, [])

    def test_move_checkpoint_failure_reports_the_completed_parent_and_pending_children(self):
        """Losing local storage after a move must not hide which cards already changed projects."""
        def checkpoint(pending):
            if '22' in pending:
                raise OSError("checkpoint unavailable")

        with self.assertRaises(TrackerError) as caught:
            self.adapter.move([self.adapter.get('21')], '2', {}, checkpoint)
        self.assertEqual(cli.error_detail(caught.exception)["batch"],
                         {"changed": ["21"], "failed": "22", "untouched": ["24", "23"]})
        self.assertEqual(self.adapter.get('21').project, '2')
        self.assertEqual(self.adapter.get('22').project, '1')

    def test_a_failed_journal_cleanup_names_the_move_that_already_happened(self):
        """The provider confirmed the move; a full disk afterwards must not read as an unknown write."""
        def cleanup_fails(pending):
            if not pending:
                raise OSError("disk full")

        saved = {}
        for step in ("move", "resume"):
            with self.subTest(step=step):
                with self.assertRaisesRegex(TrackerError, "Task 40 is already in project 1 in Backlog.*Rerun") as caught:
                    self.adapter.move([self.adapter.get('40')], '1', saved, cleanup_fails)
                self.assertNotEqual(caught.exception.category, "unknown-outcome")
                self.assertEqual((self.adapter.get('40').project, self.adapter.get('40').state), ('1', 'Backlog'))
                # The file on disk still holds the entry its failed cleanup meant to drop.
                saved = {'40': {'state': 'Backlog', 'number': 1,
                                'fingerprint': self.adapter._move_fingerprint(self.adapter.get('40'))}}

    def test_a_move_that_could_not_be_verified_stays_recoverable(self):
        """Clearing the journal before the comparison would make the rerun skip the unchecked card."""
        original, pending = self.adapter._move_fingerprint, {}

        def unreadable(task):
            if task.project == '1':
                raise TrackerError('lost connection', 'transport', retryable=True)
            return original(task)

        for step in ("move", "resume"):
            with self.subTest(step=step), patch.object(self.adapter, '_move_fingerprint', unreadable):
                with self.assertRaisesRegex(TrackerError, "Task 40 is already in project 1 in Backlog.*not verified"):
                    self.adapter.move([self.adapter.get('40')], '1', pending, Mock())
                self.assertEqual(list(pending), ['40'])
        self.assertEqual([row['id'] for row in self.adapter.move([self.adapter.get('40')], '1', pending, Mock())], ['40'])
        self.assertEqual(pending, {})

    def test_a_rerun_finishes_an_interrupted_move_without_touching_what_already_moved(self):
        """An interruption must be recoverable by repeating the same command."""
        original = self.client.patch

        def interrupted(path, body, markdown=False):
            if path == '/tasks/24':
                raise TrackerError('lost connection', 'transport', retryable=True)
            return original(path, body, markdown)

        with patch.object(self.client, 'patch', interrupted), self.assertRaises(TrackerError) as caught:
            self.run_cli('move', '21', '--project', '2')
        self.assertEqual(cli.error_detail(caught.exception)["batch"],
                         {"changed": ["21", "22"], "failed": "24", "untouched": ["23"]})
        self.client.writes.clear()
        moved = self.run_cli('move', '21', '--project', '2')
        self.assertEqual([(row['id'], row['state']) for row in moved], [('24', 'In review'), ('23', 'Done')])
        self.assertNotIn(('/tasks/21', {'project_id': 2}), self.client.writes)
        self.assertEqual(self.adapter.get('22').state, 'In progress')

    def test_a_rerun_restores_the_column_a_card_lost_between_its_two_writes(self):
        """After the project changes the card already says Backlog; only the journal remembers In review."""
        original = self.adapter.set_state

        def interrupted(found, state):
            if found.id == '24':
                raise TrackerError('lost connection', 'transport', retryable=True)
            return original(found, state)

        with patch.object(self.adapter, 'set_state', interrupted), self.assertRaises(TrackerError):
            self.run_cli('move', '21', '--project', '2')
        self.assertEqual((self.adapter.get('24').project, self.adapter.get('24').state), ('2', 'Backlog'))
        moved = self.run_cli('move', '21', '--project', '2')
        self.assertEqual([(row['id'], row['state'], row['previous_number']) for row in moved],
                         [('24', 'In review', 6), ('23', 'Done', 5)])
        self.assertEqual(list(self.state.rglob('*.json')), [])

    def test_a_rerun_still_reports_what_the_interrupted_move_lost(self):
        """Finishing the column must not turn a dropped blocker into a silent success."""
        original_state, original_patch = self.adapter.set_state, self.client.patch

        def interrupted(found, state):
            if found.id == '21':
                raise TrackerError('lost connection', 'transport', retryable=True)
            return original_state(found, state)

        def lossy(path, body, markdown=False):
            result = original_patch(path, body, markdown)
            if path == '/tasks/21':
                self.client.tasks[21]['related_tasks'].pop('blocked')
            return result

        with patch.object(self.adapter, 'set_state', interrupted), patch.object(self.client, 'patch', lossy), \
                self.assertRaises(TrackerError):
            self.run_cli('move', '21', '--project', '2')
        with self.assertRaisesRegex(TrackerError, 'Task 21 lost relations'):
            self.run_cli('move', '21', '--project', '2')

    def test_another_move_waits_for_an_interrupted_one(self):
        """A second move would leave the first one's lost columns unrecoverable behind it."""
        original = self.adapter.set_state

        def interrupted(found, state):
            if found.id == '24':
                raise TrackerError('lost connection', 'transport', retryable=True)
            return original(found, state)

        with patch.object(self.adapter, 'set_state', interrupted), self.assertRaises(TrackerError):
            self.run_cli('move', '21', '--project', '2')
        self.client.writes.clear()
        with self.assertRaisesRegex(TrackerError, 'interrupted move of tasks 24 into project 2'):
            self.run_cli('move', '30', '--project', '2')
        with self.assertRaisesRegex(TrackerError, 'interrupted move of tasks 24 into project 2'):
            self.run_cli('move', '40', '--project', '1')
        self.assertEqual(self.client.writes, [])

    def test_a_deleted_task_does_not_hold_every_later_move_hostage(self):
        """Its column has nowhere to go; refusing forever would leave only a hand-edited journal."""
        original = self.adapter.set_state

        def interrupted(found, state):
            if found.id == '24':
                raise TrackerError('lost connection', 'transport', retryable=True)
            return original(found, state)

        with patch.object(self.adapter, 'set_state', interrupted), self.assertRaises(TrackerError):
            self.run_cli('move', '21', '--project', '2')
        self.client.tasks[22]['related_tasks'].pop('subtask')
        del self.client.tasks[24]
        read = self.client.get

        def deleted(path):
            if path.startswith('/tasks/24'):
                raise vikunja_api.APIError(404, 'The task does not exist.', 4002)
            return read(path)

        with patch.object(self.client, 'get', deleted):
            moved = self.run_cli('move', '21', '--project', '2')
        self.assertEqual([row['id'] for row in moved], ['23'])
        self.assertEqual(list(self.state.rglob('moves/*.json')), [])

    def test_a_concurrent_move_waits_instead_of_overwriting_the_journal(self):
        """Two moves sharing one journal could erase the only record of a lost column."""
        with workflow_state.lock(self.root, 'move'), self.assertRaisesRegex(AgentBoxError, 'move'):
            self.run_cli('move', '21', '--project', '2')
        self.assertEqual(self.client.writes, [])

    def test_a_move_that_drops_a_relation_is_reported_not_passed_off_as_success(self):
        """Silently losing a blocker would unblock work the workflow must still hold back."""
        original = self.client.patch

        def lossy(path, body, markdown=False):
            result = original(path, body, markdown)
            if path == '/tasks/21':
                self.client.tasks[21]['related_tasks'].pop('blocked')
            return result

        with patch.object(self.client, 'patch', lossy), \
                self.assertRaisesRegex(TrackerError, 'Task 21 lost relations') as raised:
            self.run_cli('move', '21', '--project', '2')
        self.assertEqual(raised.exception.category, 'conflict')

    def test_a_relation_kind_the_workflow_does_not_model_is_still_verified(self):
        """Ordering and duplicate edges carry meaning too; the move promises to keep every relation."""
        self.client.tasks[21]['related_tasks']['precedes'] = [{'id': 30}]
        original = self.client.patch

        def lossy(path, body, markdown=False):
            result = original(path, body, markdown)
            if path == '/tasks/21':
                self.client.tasks[21]['related_tasks'].pop('precedes')
            return result

        with patch.object(self.client, 'patch', lossy), \
                self.assertRaisesRegex(TrackerError, 'Task 21 lost relations'):
            self.run_cli('move', '21', '--project', '2')

    def test_bulk_updates_cannot_move_tasks_either(self):
        """A bulk project change would skip the subtree, the binding and the column restore."""
        with self.assertRaisesRegex(vikunja_api.ImportConflict, 'project_id.*tracker move'):
            vikunja_api.plan_bulk_updates([{'task': '21', 'changes': {'project_id': 2}}],
                                          list(self.client.tasks.values()))

    def test_the_provider_field_escape_hatch_no_longer_moves_tasks(self):
        """A raw project_id patch skips the subtree, the binding and the column restore."""
        with tempfile.TemporaryDirectory() as directory:
            fields = Path(directory) / 'fields.json'
            fields.write_text(json.dumps({'project_id': 2}))
            with self.assertRaisesRegex(TrackerError, 'tracker move'):
                extensions.run(self.adapter, ['task-fields', '21', '--file', str(fields)])
        self.assertEqual(self.client.writes, [])


class DeleteProjectTests(unittest.TestCase):
    """Deleting an emptied subproject, the last step of collapsing a project tree.

    Vikunja deletes a project's tasks and child projects with it and has no undo,
    so only an empty leaf inside the binding may go, and never the binding root.
    """

    def setUp(self):
        self.client = NativeClient()
        self.client.projects += [{'id': 3, 'title': 'Emptied', 'parent_project_id': 1, 'max_permission': 2},
                                 {'id': 4, 'title': 'Parent', 'parent_project_id': 1, 'max_permission': 2},
                                 {'id': 8, 'title': 'Leaf', 'parent_project_id': 4, 'max_permission': 2}]
        # A done task still belongs to the project and would be deleted with it.
        self.client.tasks[6]['done'] = True
        binding = Binding('vikunja', self.client.url, '1', True)
        adapter = VikunjaAdapter(self.client.url, 'token', binding, self.client)
        target = patch.object(cli, 'context', return_value=(adapter, binding, Path('/repository')))
        target.start()
        self.addCleanup(target.stop)

    def run_cli(self, *args):
        return cli.dispatch(cli.parser().parse_args(args))

    def test_an_empty_subproject_is_deleted(self):
        self.assertEqual(self.run_cli('delete-project', '3'), {'deleted': '3', 'title': 'Emptied'})
        self.assertNotIn(3, [project['id'] for project in self.client.projects])

    def test_a_task_added_before_the_archive_stops_the_delete(self):
        """The provider's delete is unconditional; only the recheck under archive can see a late writer.

        The project is unarchived again, so the late task stays usable where it was put.
        """
        original = self.client.patch

        def concurrent(path, body, markdown=False):
            if body.get('is_archived'):
                self.client.tasks[60] = task(60, 3, 30, 300, index=1)
            return original(path, body, markdown)

        with patch.object(self.client, 'patch', concurrent), \
                self.assertRaisesRegex(TrackerError, 'Project 3 still has 1 tasks'):
            self.run_cli('delete-project', '3')
        self.assertEqual(self.client.writes, [('/projects/3', {'title': 'Emptied', 'is_archived': True}),
                                              ('/projects/3', {'title': 'Emptied', 'is_archived': False})])

    def test_anything_that_would_be_deleted_with_the_project_refuses(self):
        """Tasks, child projects, the binding root and outside projects all stay; nothing is written."""
        for project, message in (('2', 'Project 2 still has 1 tasks; move them out'),
                                 ('4', 'Project 4 still has child projects 8'),
                                 ('1', 'Project 1 is the root of the binding'),
                                 ('9', 'Project 9 is outside the repository binding')):
            with self.subTest(project=project), self.assertRaisesRegex(TrackerError, message):
                self.run_cli('delete-project', project)
        self.assertEqual(self.client.writes, [])


if __name__ == '__main__':
    unittest.main()
