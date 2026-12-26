"""Tracker progress and readiness cannot silently erase work or release unavailable code."""
import errno
import importlib
import io
import json
import os
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import redirect_stdout
from dataclasses import replace
from pathlib import Path
from threading import Event
from unittest.mock import Mock, patch

from workflow_fixtures import BINDING, repository


class TrackerWorkflowTests(unittest.TestCase):
    def core(self):
        return importlib.import_module("agent_box.tracker.core")

    def test_claim_cli_keeps_task_json_for_new_work_and_resumes(self):
        """Internal claim provenance must not change the public task JSON response."""
        from agent_box import workflow_state
        from agent_box.tracker import cli

        for state in ("Ready", "In progress", "In review"):
            with self.subTest(state=state), tempfile.TemporaryDirectory() as tmp:
                task = self.core().Task("1", "p", "Work", state=state, assignees=["7"])
                adapter = Mock()
                adapter.get.return_value = task
                adapter.identity.return_value = {"id": 7}
                adapter.update.side_effect = lambda current, fields: replace(current, **fields)
                adapter.set_state.side_effect = lambda current, state: replace(current, state=state)
                output = io.StringIO()
                with patch.object(cli, "context", return_value=(adapter, None, Path(tmp))), \
                     patch.object(workflow_state, "WORKFLOW_STATE", Path(tmp) / "state"), \
                     redirect_stdout(output):
                    self.assertEqual(cli.main(["claim", "1", "--resume"]), 0)
                self.assertEqual(json.loads(output.getvalue()), replace(task, state="In progress").to_dict())

    def test_in_progress_runs_claim_without_bypassing_readiness_or_ownership(self):
        """State must assign eligible work and leave an ineligible batch untouched."""
        from agent_box import workflow_state
        from agent_box.tracker import cli

        ready = self.core().Task("1", BINDING.project, "Work", state="Ready")
        tasks = {"1": ready, "2": replace(ready, id="2", assignees=["8"])}
        adapter = Mock()
        adapter.get.side_effect = tasks.__getitem__
        adapter.identity.return_value = {"id": 7}
        adapter.subtree.return_value = [BINDING.project]
        adapter.update.side_effect = lambda current, fields: replace(current, **fields)
        adapter.set_state.side_effect = lambda current, state: replace(current, state=state)
        with tempfile.TemporaryDirectory() as tmp, \
                patch.object(cli, "context", return_value=(adapter, BINDING, Path(tmp))), \
                patch.object(workflow_state, "WORKFLOW_STATE", Path(tmp) / "state"):
            with self.assertRaisesRegex(cli.TrackerError, "another user"):
                cli.dispatch(cli.parser().parse_args(["state", "1", "2", "In progress"]))
            ready.blockers = ["2"]
            with self.assertRaisesRegex(cli.TrackerError, "Dependency 2"):
                cli.dispatch(cli.parser().parse_args(["state", "1", "In progress"]))
            for state in ("In progress", "In review"):
                tasks["2"] = replace(ready, id="2", state=state, assignees=["7"], blockers=[])
                with self.assertRaisesRegex(cli.TrackerError, f"already {state}.*agent-box tracker claim 2 --resume"):
                    cli.dispatch(cli.parser().parse_args(["state", "2", "In progress"]))
            adapter.update.assert_not_called()
            adapter.set_state.assert_not_called()
            ready.blockers = []
            row, = cli.dispatch(cli.parser().parse_args(["state", "1", "In progress"]))
            self.assertEqual((row["action"], row["state"], row["assignees"]), ("claim", "In progress", ["7"]))
            adapter.update.assert_called_once_with(ready, {"assignees": ["7"]})

    def test_partial_batches_distinguish_completed_failed_and_untouched_tasks(self):
        """A failed confirmation can follow a comment or assignment on the failed task itself."""
        from agent_box import workflow_state
        from agent_box.tracker import cli

        tasks = {key: cli.Task(key, BINDING.project, "Work", state="Ready") for key in ("1", "2", "3")}
        for command, effect in ((["state", "1", "2", "3", "Done", "--reason", "Cancelled"], "comment"),
                                (["state", "1", "2", "3", "In progress"], "assigned"),
                                (["normalized", "1", "2", "3"], "")):
            adapter = Mock()
            adapter.get.side_effect = tasks.__getitem__
            adapter.identity.return_value = {"id": 7}
            adapter.subtree.return_value = [BINDING.project]
            adapter.update.side_effect = lambda current, fields: replace(current, **fields)
            failure = cli.TrackerError("lost reply", "unknown-outcome")
            if effect:
                adapter.set_state.side_effect = [replace(tasks["1"], state=command[4], assignees=["7"]), failure]
            adapter.set_normalized.side_effect = [replace(tasks["1"], labels=["ab:normalized"]), failure]
            with self.subTest(command=command), tempfile.TemporaryDirectory() as tmp, \
                    patch.object(cli, "context", return_value=(adapter, BINDING, Path(tmp))), \
                    patch.object(cli, "unintegrated", return_value=None), \
                    patch.object(workflow_state, "WORKFLOW_STATE", Path(tmp) / "state"):
                with self.assertRaises(cli.TrackerError) as caught:
                    cli.dispatch(cli.parser().parse_args(command))
                detail = cli.error_detail(caught.exception)
                self.assertEqual(detail["category"], "unknown-outcome")
                self.assertFalse(detail["retryable"])
                self.assertEqual(detail["batch"], {"changed": ["1"], "failed": "2", "untouched": ["3"]})
                if effect:
                    self.assertIn(effect, detail["error"].lower())

    def test_malformed_batch_reply_keeps_progress_without_exposing_provider_data(self):
        """A bad response must not hide earlier no-ops or suggest retrying completed writes."""
        core = self.core()
        items = {key: core.Task(key, "p", "Work") for key in ("1", "2", "3", "4")}
        write = Mock(side_effect=[items["1"], replace(items["2"], state="Ready"), KeyError("private data")])
        with self.assertRaises(core.TrackerError) as caught:
            core.write_batch(items, write)
        detail = core.error_detail(caught.exception)
        self.assertEqual(detail["batch"], {"unchanged": ["1"], "changed": ["2"], "failed": "3", "untouched": ["4"]})
        self.assertNotIn("private data", detail["error"])
        self.assertFalse(detail["retryable"])
        self.assertEqual(write.call_count, 3)

    def test_claim_does_not_report_a_possible_write_when_the_assignment_preflight_fails(self):
        """Vikunja rechecks ownership immediately before sending its separate assignment request."""
        from tracker_fixtures import adapter, task

        core = self.core()
        tracker, client = adapter(tasks={17: task(17, 1, 10, 101)})
        ready = tracker.get("17")
        with patch.object(tracker, "identity", return_value={"id": 7}), \
                patch.object(tracker, "get", side_effect=[ready, replace(ready, assignees=["8"])]), \
                self.assertRaisesRegex(core.TrackerError, "Task changed") as caught:
            core.claim(tracker, "17")
        self.assertNotIn("may already", str(caught.exception))
        self.assertFalse(client.writes)

    def test_assignment_rechecks_ownership_only_after_an_intervening_patch(self):
        """A concurrent reassignment during a field change must stop the separate assignment write."""
        from tracker_fixtures import adapter, task

        tracker, client = adapter(tasks={17: task(17, 1, 10, 101)})
        ready = tracker.get("17")
        changed = replace(ready, assignees=["8"])
        with patch.object(tracker, "get", side_effect=[ready, changed]), patch.object(client, "put") as put:
            self.assertEqual(tracker.update(ready, {"assignees": ["8"]}), changed)
            put.assert_called_once()
        with patch.object(tracker, "get", side_effect=[ready, changed]), patch.object(client, "put") as put, \
                self.assertRaisesRegex(self.core().TrackerError, "Assignment changed") as caught:
            tracker.update(ready, {"title": "New", "assignees": ["7"]})
        put.assert_not_called()
        self.assertFalse(caught.exception.write_refused)

    def test_claim_waits_for_sole_assignment_before_moving_a_ready_task(self):
        """A successful update can still return a stale task or another user's assignment."""
        core = self.core()
        task = core.Task("17", "p", "Work", state="Ready")
        adapter = Mock()
        adapter.identity.return_value = {"id": 7}
        adapter.get.return_value = task
        adapter.update.return_value = task
        with self.assertRaisesRegex(core.TrackerError, "Task 17.*move to In progress was not attempted"):
            core.claim(adapter, task.id)
        adapter.set_state.assert_not_called()

    def test_active_work_without_sole_ownership_never_suggests_resume(self):
        """Resuming cannot take over an unassigned task or another user's work."""
        core = self.core()
        adapter = Mock()
        adapter.identity.return_value = {"id": 7}
        for owners in ([], ["8"], ["7", "8"]):
            adapter.get.return_value = core.Task("2", "p", "Work", state="In progress", assignees=owners)
            for resume in (False, True):
                with self.subTest(owners=owners, resume=resume), self.assertRaisesRegex(
                        core.TrackerError, "Inspect ownership before taking over") as refused:
                    core.claim(adapter, "2", resume=resume)
                self.assertNotIn("--resume", str(refused.exception))
        adapter.update.assert_not_called()
        adapter.set_state.assert_not_called()

    def configure_tracker(self, *, workflow_enabled):
        from agent_box.config import Config
        from agent_box.repo_binding import Binding
        from agent_box.tracker import cli

        config = Config()
        config.tracker.enabled = True
        config.workflow.enabled = workflow_enabled
        self.enterContext(patch.object(cli, "effective_config", return_value=config))
        self.enterContext(patch.object(Binding, "session", return_value=BINDING))

    def test_tracker_only_writes_work_without_workflow_storage(self):
        """A bound tracker-only session can edit and claim tasks without a workflow storage grant."""
        from agent_box import workflow_state
        from agent_box.tracker import cli

        self.configure_tracker(workflow_enabled=False)
        with tempfile.TemporaryDirectory() as tmp:
            root = repository(tmp, remote=False)
            state = Path(tmp) / "state"
            body = Path(tmp) / "description.md"
            body.write_text("Revised description")
            task = self.core().Task("1", BINDING.project, "Work", state="Ready",
                                    revision="old", description="- [ ] acceptance")
            checked = replace(task, description="- [x] acceptance", revision="checked")
            updated = replace(checked, description=body.read_text(), revision="updated")
            assigned = replace(updated, assignees=["7"])
            started = replace(assigned, state="In progress")
            adapter = Mock()
            adapter.get.side_effect = [task, task, checked, updated, updated]
            adapter.subtree.return_value = [BINDING.project]
            adapter.identity.return_value = {"id": "7"}
            adapter.update.side_effect = [checked, updated, assigned]
            adapter.set_state.return_value = started

            def dispatch(*args):
                return cli.dispatch(cli.parser().parse_args(args))

            with patch.object(cli, "context", return_value=(adapter, BINDING, root)), \
                 patch.object(workflow_state, "WORKFLOW_STATE", state), \
                 patch.object(workflow_state, "_open_lock",
                              side_effect=OSError(errno.EROFS, "Read-only filesystem")) as open_lock:
                self.assertEqual(dispatch("check", "1", "1", "--revision", task.revision), checked)
                self.assertEqual(dispatch("update", "1", "--revision", checked.revision,
                                          "--description-file", str(body)), updated)
                self.assertEqual(dispatch("claim", "1"), started)
            self.assertEqual([call.args for call in adapter.update.call_args_list],
                             [(task, {"description": checked.description}),
                              (checked, {"description": updated.description}),
                              (updated, {"assignees": ["7"]})])
            adapter.set_state.assert_called_once_with(assigned, "In progress")
            open_lock.assert_called_once()
            # Only the claim tries the family lock; a denied store leaves no lock file behind.
            self.assertEqual([path for path in state.rglob("*") if path.is_file()], [])

    def test_tracker_only_claim_serializes_with_the_family_task_lock(self):
        """A tracker-only claim meets workflow's task lock whenever the state root is writable."""
        from agent_box import workflow_state
        from agent_box.errors import AgentBoxError
        from agent_box.tracker import cli

        self.configure_tracker(workflow_enabled=False)
        with tempfile.TemporaryDirectory() as tmp:
            root = repository(tmp, remote=False)
            task = self.core().Task("1", BINDING.project, "Work", state="Ready")
            assigned = replace(task, assignees=["7"])
            started = replace(assigned, state="In progress")
            adapter = Mock()
            adapter.get.return_value = task
            adapter.subtree.return_value = [BINDING.project]
            adapter.identity.return_value = {"id": "7"}
            adapter.update.return_value = assigned
            adapter.set_state.return_value = started
            args = cli.parser().parse_args(["claim", "1"])
            with patch.object(cli, "context", return_value=(adapter, BINDING, root)), \
                 patch.object(workflow_state, "WORKFLOW_STATE", Path(tmp) / "state"):
                with workflow_state.task_lock(root, "1", "plan sync"), \
                     self.assertRaisesRegex(AgentBoxError, r"task 1 \(plan sync\)"):
                    cli.dispatch(args)
                adapter.update.assert_not_called()
                self.assertEqual(cli.dispatch(args), started)

                failure = PermissionError("Tracker write denied")
                with patch.object(adapter, "update", side_effect=failure) as update:
                    with self.assertRaisesRegex(PermissionError, "Tracker write denied"):
                        cli.dispatch(args)
                    update.assert_called_once()

    def test_claims_for_different_tasks_overlap_in_one_checkout(self):
        """Claims reserve their own task without blocking a second task in the same checkout."""
        from agent_box import workflow_state
        from agent_box.errors import AgentBoxError
        from agent_box.tracker import cli

        self.configure_tracker(workflow_enabled=True)
        with tempfile.TemporaryDirectory() as tmp:
            root = repository(tmp, remote=False)
            tasks = {ident: self.core().Task(ident, BINDING.project, ident, state="Ready") for ident in ("1", "2")}
            adapter = Mock()
            adapter.get.side_effect = tasks.__getitem__
            adapter.subtree.return_value = [BINDING.project]
            adapter.identity.return_value = {"id": "7"}

            def claim_task(ident):
                return cli.dispatch(cli.parser().parse_args(["claim", ident]))

            def assign(task, fields):
                with self.assertRaisesRegex(AgentBoxError, rf"task {task.id} is held by task {task.id} \(claim\)"):
                    with workflow_state.task_lock(root, task.id, "test"):
                        self.fail("The claim released its task before recording the assignment")
                if task.id == "1":
                    self.assertEqual(claim_task("2").state, "In progress")
                return replace(task, **fields)

            adapter.update.side_effect = assign
            adapter.set_state.side_effect = lambda task, state: replace(task, state=state)
            with patch.object(cli, "context", return_value=(adapter, BINDING, root)), \
                 patch.object(workflow_state, "WORKFLOW_STATE", Path(tmp) / "state"):
                self.assertEqual(claim_task("1").state, "In progress")
            self.assertEqual([call.args[0].id for call in adapter.update.call_args_list], ["1", "2"])

    def test_read_only_description_update_locks_only_its_destination_across_worktrees(self):
        """An existing lock fences a stale update, and a destination without one can still be edited."""
        from agent_box import git_workflow, workflow_state
        from agent_box.tracker import cli

        self.configure_tracker(workflow_enabled=True)
        with tempfile.TemporaryDirectory() as tmp:
            root = repository(tmp, remote=False)
            linked = Path(tmp) / "linked"
            git_workflow.git(root, "worktree", "add", "--detach", str(linked), "main")
            body = Path(tmp) / "description.md"
            body.write_text("Replacement")
            tasks = {ident: self.core().Task(ident, BINDING.project, ident, state="Ready", revision="old")
                     for ident in ("1", "2")}
            state = Path(tmp) / "state"
            family = state / workflow_state.family_directory(root)
            opened_lock = Event()
            open_file = os.open

            def open_read_only_store(path, flags, *args, **kwargs):
                in_store = isinstance(path, Path) and path.is_relative_to(state)
                if in_store and flags & (os.O_ACCMODE | os.O_CREAT):
                    raise OSError(errno.EROFS, "Read-only workflow state")
                fd = open_file(path, flags, *args, **kwargs)
                if in_store and path.suffix == ".lock":
                    opened_lock.set()
                return fd

            adapter = Mock()
            adapter.get.side_effect = tasks.__getitem__
            adapter.subtree.return_value = [BINDING.project]
            adapter.update.side_effect = lambda task, fields: replace(task, **fields)

            def update(ident):
                args = cli.parser().parse_args(["update", ident, "--revision", "old", "--description-file", str(body)])
                return cli.dispatch(args)

            with patch.object(cli, "context", return_value=(adapter, BINDING, linked)), \
                 patch.object(workflow_state, "WORKFLOW_STATE", state), \
                 patch.dict(os.environ, AGENT_BOX_SYNC_PARENT=""), ThreadPoolExecutor(max_workers=2) as pool:
                with workflow_state.description_update_lock(root, "1"):
                    (existing_lock,) = family.glob("description-*.lock")
                    holder_note = existing_lock.read_bytes()
                    with patch.object(workflow_state.os, "open", side_effect=open_read_only_store):
                        waiting = pool.submit(update, "1")
                        self.assertTrue(opened_lock.wait(timeout=5))
                        other = pool.submit(update, "2").result(timeout=5)
                        self.assertEqual(other.description, "Replacement")
                        with self.assertRaises(TimeoutError):
                            waiting.result(timeout=0.1)
                        tasks["1"] = replace(tasks["1"], revision="fresh", description="First update")
                with self.assertRaisesRegex(cli.TrackerError, "Task changed"):
                    waiting.result(timeout=5)
            self.assertEqual(list(family.glob("description-*.lock")), [existing_lock])
            self.assertEqual(existing_lock.read_bytes(), holder_note)
            adapter.update.assert_called_once_with(tasks["2"], {"description": "Replacement"})

    def test_read_only_description_update_reaches_the_tracker_when_nfs_refuses_the_lock(self):
        """NFS refuses LOCK_EX on a read-only descriptor; the sandboxed update falls back to revision checks."""
        import fcntl
        from agent_box import workflow_state
        from agent_box.tracker import cli

        self.configure_tracker(workflow_enabled=True)
        with tempfile.TemporaryDirectory() as tmp:
            root = repository(tmp, remote=False)
            body = Path(tmp) / "description.md"
            body.write_text("Replacement")
            task = self.core().Task("1", BINDING.project, "1", state="Ready", revision="old")
            state = Path(tmp) / "state"
            open_file, flock = os.open, fcntl.flock

            def open_read_only_store(path, flags, *args, **kwargs):
                if isinstance(path, Path) and path.is_relative_to(state) and flags & (os.O_ACCMODE | os.O_CREAT):
                    raise OSError(errno.EROFS, "Read-only workflow state")
                return open_file(path, flags, *args, **kwargs)

            def nfs_lock(fd, operation):
                if operation & fcntl.LOCK_EX and fcntl.fcntl(fd, fcntl.F_GETFL) & os.O_ACCMODE == os.O_RDONLY:
                    raise OSError(errno.EBADF, "exclusive NFS lock on read-only descriptor")
                return flock(fd, operation)

            adapter = Mock()
            adapter.get.return_value = task
            adapter.subtree.return_value = [BINDING.project]
            adapter.update.side_effect = lambda task, fields: replace(task, **fields)
            args = cli.parser().parse_args(["update", "1", "--revision", "old", "--description-file", str(body)])
            with patch.object(cli, "context", return_value=(adapter, BINDING, root)), \
                 patch.object(workflow_state, "WORKFLOW_STATE", state), \
                 patch.dict(os.environ, AGENT_BOX_SYNC_PARENT=""):
                workflow_state.ensure_description_lock(root, "1")
                with patch.object(workflow_state.os, "open", side_effect=open_read_only_store), \
                     patch.object(fcntl, "flock", side_effect=nfs_lock):
                    self.assertEqual(cli.dispatch(args).description, "Replacement")
            adapter.update.assert_called_once_with(task, {"description": "Replacement"})

    def test_check_waits_for_a_description_update_and_keeps_it(self):
        """A box is ticked in the text saved meanwhile; only changed items make the numbers stale."""
        from agent_box import workflow_state
        from agent_box.tracker import cli

        self.configure_tracker(workflow_enabled=True)
        with tempfile.TemporaryDirectory() as tmp:
            root = repository(tmp, remote=False)
            task = self.core().Task("1", BINDING.project, "Work", description="- [ ] acceptance", revision="old")
            snapshot_read = Event()
            adapter = Mock()
            adapter.subtree.return_value = [BINDING.project]

            def read(_):
                snapshot = task
                snapshot_read.set()
                return snapshot

            adapter.get.side_effect = read
            read_revision = cli.checklist_revision(task.description)
            args = cli.parser().parse_args(["check", "1", "1", "--revision", read_revision])
            with patch.object(cli, "context", return_value=(adapter, BINDING, root)), \
                 patch.object(workflow_state, "WORKFLOW_STATE", Path(tmp) / "state"), \
                 ThreadPoolExecutor(max_workers=1) as pool:
                with workflow_state.description_update_lock(root, "1"):
                    waiting = pool.submit(cli.dispatch, args)
                    self.assertTrue(snapshot_read.wait(timeout=5))
                    with self.assertRaises(TimeoutError):
                        waiting.result(timeout=0.1)
                    task = replace(task, revision="fresh", description="New requirements\n\n- [ ] acceptance")
                waiting.result(timeout=5)
                adapter.update.assert_called_once_with(task, {"description": "New requirements\n\n- [x] acceptance"})
                adapter.update.reset_mock()
                self.assertEqual(cli.dispatch(cli.parser().parse_args(["checklist", "1"]))["revision"], read_revision)
                for body, stale in (("- [ ] another item\n- [ ] acceptance", read_revision), (task.description, "old")):
                    task = replace(task, description=body)
                    with self.subTest(body=body), self.assertRaisesRegex(cli.TrackerError, "reread tracker checklist"):
                        cli.dispatch(cli.parser().parse_args(["check", "1", "1", "--revision", stale]))
            adapter.update.assert_not_called()

    def test_untiered_readiness_claim_resume_and_completion_preserve_labels(self):
        """Ordinary tracker lifecycle operations must never invent a routing tier."""
        c = self.core()
        task = c.Task("1", "p", "Work", state="Ready", labels=["product"],
                      description="- [ ] acceptance")
        adapter = Mock()
        adapter.get.side_effect = lambda _: task
        adapter.identity.return_value = {"id": 7}

        def update(current, fields):
            nonlocal task
            task = replace(current, **fields)
            return task

        adapter.update.side_effect = update
        adapter.set_state.side_effect = lambda current, state: update(current, {"state": state})
        self.assertEqual(c.ready_tasks([task], adapter.get, "7"), [task])
        claimed, started = c.claim(adapter, "1")
        self.assertTrue(started)
        self.assertEqual((claimed.state, claimed.assignees), ("In progress", ["7"]))
        self.assertIsNone(claimed.tier)
        self.assertEqual(claimed.labels, ["product"])
        self.assertIn("Acceptance or validation checklist remains incomplete",
                      c.completion_reasons(task, [task], "7"))
        adapter.update(task, {"description": c.set_checkboxes(task.description, [1], True)})
        child = c.Task("2", "p", "Child", parent=task.id, state="Done",
                       description="- [x] acceptance\n- [ ] validation")
        self.assertEqual(c.completion_reasons(task, [task, child], "7"),
                         ["Acceptance or validation checklist remains incomplete (2 item 2)"])
        for state in ("In progress", "In review"):
            current = adapter.set_state(task, state)
            self.assertEqual(c.completion_reasons(current, [current], "7"), [])
            resumed, started = c.claim(adapter, "1", resume=True)
            self.assertFalse(started)
            self.assertEqual(resumed.state, "In progress")
            self.assertIsNone(resumed.tier)
            self.assertEqual(resumed.labels, ["product"])
        finished = adapter.set_state(task, "Done")
        self.assertEqual(c.completion_reasons(finished, [finished], "7", states=("Done",)), [])
        self.assertIsNone(finished.tier)
        self.assertEqual(finished.labels, ["product"])
        self.assertEqual([entry.args[1] for entry in adapter.update.call_args_list],
                         [{"assignees": ["7"]}, {"description": "- [x] acceptance"}])

    def test_cross_parent_blocker_waits_for_its_parent_merge(self):
        c = self.core()
        tasks = {"1": c.Task("1", "p", "Parent A", state="In progress"),
                 "2": c.Task("2", "p", "API", state="Done", parent="1"),
                 "3": c.Task("3", "p", "UI", state="Ready", parent="1", blockers=["2"]),
                 "4": c.Task("4", "p", "Other parent", state="In progress"),
                 "5": c.Task("5", "p", "External client", state="Ready", parent="4", blockers=["2"])}
        self.assertEqual(c.blocking_reasons(tasks["3"], tasks.__getitem__), [])
        self.assertTrue(c.blocking_reasons(tasks["5"], tasks.__getitem__))
        tasks["1"].state = "Done"
        self.assertEqual(c.blocking_reasons(tasks["5"], tasks.__getitem__), [])

    def test_parent_and_blocker_outages_are_transport_failures_for_ready_next_and_claim(self):
        """An unreachable dependency says nothing about eligibility or ownership."""
        from agent_box import workflow_state
        from agent_box.tracker import cli

        for links in ({"parent": "2"}, {"blockers": ["2"]}):
            task = cli.Task("1", BINDING.project, "Work", state="Ready", **links)
            adapter = Mock()
            adapter.identity.return_value = {"id": 7}
            adapter.subtree.return_value = [BINDING.project]
            adapter.search.return_value = [task]

            def read(ident):
                if ident == "1":
                    return task
                raise cli.TrackerError("offline", "transport", True)

            adapter.get.side_effect = read
            with tempfile.TemporaryDirectory() as tmp, \
                    patch.object(cli, "context", return_value=(adapter, BINDING, Path(tmp))), \
                    patch.object(workflow_state, "WORKFLOW_STATE", Path(tmp) / "state"):
                for command in (["ready"], ["next"], ["claim", "1"]):
                    with self.subTest(command=command, links=links), self.assertRaises(cli.TrackerError) as caught:
                        cli.dispatch(cli.parser().parse_args(command))
                    self.assertEqual((caught.exception.category, caught.exception.retryable), ("transport", True))
            adapter.update.assert_not_called()

    def test_missing_parent_and_blocker_are_read_once_per_selection(self):
        """Unavailable links still block every sibling without repeated requests."""
        c = self.core()
        tasks = [c.Task(str(index), "p", "Work", state="Ready", **links)
                 for index, links in enumerate(({"parent": "p"}, {"parent": "p"},
                                                {"blockers": ["b"]}, {"blockers": ["b"]}))]
        get = Mock(side_effect=c.TrackerError("gone", "not-found"))
        self.assertEqual(c.ready_tasks(tasks, get), [])
        self.assertEqual([call.args[0] for call in get.call_args_list], ["p", "b"])

    def test_unknown_dependency_and_cycles_are_not_ready(self):
        c = self.core()
        task = c.Task("1", "p", "Work", state="Ready", blockers=["2"])
        self.assertTrue(c.blocking_reasons(task, {}.__getitem__))
        task.parent = "1"
        with self.assertRaises(c.TrackerError):
            c.root_task(task, {"1": task}.__getitem__)

    def test_checkbox_edits_change_only_named_items_and_ignore_code_fences(self):
        """One write records several decisions; an example inside a fence is not an item."""
        c = self.core()
        self.assertEqual(c.checkboxes("~~~\n~~~text\n- [ ] hidden\n~~~~  \n"), [])
        body = "## Steps\n- [ ] API\n```md\n- [ ] example\n```\n- [x] UI\n"
        self.assertEqual(len(c.checkboxes(body)), 2)
        self.assertEqual(c.set_checkboxes(body, [1], True), body.replace("- [ ] API", "- [x] API"))
        both = c.set_checkboxes(body, [2, 1], True)
        self.assertEqual(both, body.replace("- [ ] API", "- [x] API"))
        self.assertEqual(c.set_checkboxes(both, [1, 2], False),
                         body.replace("- [ ] API", "- [ ] API").replace("- [x] UI", "- [ ] UI"))
        with self.assertRaisesRegex(c.TrackerError, "no item 3"):
            c.set_checkboxes(body, [1, 3], True)

    def test_unicode_spacing_cannot_hide_a_required_check_or_expose_a_literal_example(self):
        """Landing and sync must use Markdown indentation and line endings at the original offsets."""
        c = self.core()
        for prefix in ("\xa0~~~", "\u2003<div>", "<custom\xa0attr>", "<custom>\xa0",
                       "text\u2028~~~", "text\x85~~~", "text\v~~~", "text\f~~~"):
            for newline in ("\n", "\r\n", "\r"):
                with self.subTest(prefix=prefix, newline=newline):
                    body = prefix + newline + "- [ ] rollback" + newline
                    task = c.Task("1", "p", "Work", description=body, state="In progress", assignees=["7"])
                    self.assertEqual(c.completion_reasons(task, [task], "7"),
                                     ["Acceptance or validation checklist remains incomplete"])
                    done = c.set_checkboxes(body, [1], True)
                    self.assertEqual(done, body.replace("[ ]", "[x]"))
                    self.assertNotEqual(c.sync_progress(done), c.sync_progress(done.replace("rollback", "other")))
        for prefix in ("~~~\n~~~\xa0\n", "<div>\n\xa0\n", "\xa0", "<custom>\f\n", "\ufeff~~~\n"):
            self.assertEqual(c.checkboxes(prefix + "- [ ] example"), [])

    def test_thematic_breaks_do_not_turn_indented_code_into_requirements(self):
        """A separator creates no list columns, even inside a numbered item."""
        c = self.core()
        for separator in ("- - -", "*  *\t* * ", "_ _ _", "-- -", "- --"):
            for prefix in ("", "1. ", "1.   "):
                with self.subTest(separator=separator, prefix=prefix):
                    indent = " " * len(prefix)
                    example = f"{prefix}{separator}\r\n\r\n{indent}    - - [ ] Example\r\n\r\n"
                    body = example + indent + "- - [ ] real"
                    checked = c.set_checkboxes(body, [1], True)
                    self.assertEqual(checked, example + indent + "- - [x] real")
                    task = c.Task("1", "p", "Work", description=checked, state="In progress", assignees=["7"])
                    self.assertEqual(c.completion_reasons(task, [task], "7"), [])

    def test_stacked_markers_use_the_innermost_checkbox_without_rewriting_the_prefix(self):
        """Landing, reviewer input and sync must all see the same item and preserve literal examples."""
        from agent_box import workflow
        from agent_box.tracker.cli import sync_progress
        c = self.core()
        for prefix in ("- - ", "1. + * ", "  +\t2) "):
            with self.subTest(prefix=prefix):
                body = "Other [x]\r\n" + prefix + "[X] Verify\tAPI [x]\r\n"
                pending = body.replace("[X]", "[ ]")
                self.assertEqual(c.checkboxes(body)[0]["text"], "Verify\tAPI [x]")
                self.assertFalse(c.checkboxes(pending)[0]["checked"])
                self.assertEqual(c.set_checkboxes(body, [1], False), pending)
                self.assertEqual(workflow.unchecked(body), pending)
                self.assertNotEqual(sync_progress(body), sync_progress(pending))

    def test_fenced_list_examples_never_substitute_for_real_checklist_progress(self):
        """A closing fence in a list must not hide the next actual checkbox from sync or check."""
        from agent_box.tracker.cli import sync_progress
        c = self.core()
        for marker in ("- ", "1. ", "- * ", "  + "):
            for fence in ("~~~", "```"):
                prefix = " " * len(marker)
                body = f"{marker}{fence}md\n{prefix}- [ ] example\n{prefix}{fence}\n\n- [ ] real"
                with self.subTest(marker=marker, fence=fence):
                    self.assertEqual([item["text"] for item in c.checkboxes(body)], ["real"])
                    edited = body.replace("[ ] real", "[x] real")
                    self.assertEqual(c.set_checkboxes(body, [1], True), edited)
                    self.assertNotEqual(sync_progress(edited), sync_progress(body))
        self.assertEqual(c.checkboxes("- ~~~\n  unclosed\n- [ ] real")[0]["text"], "real")

    def test_indented_examples_are_code_relative_to_the_list_content_column(self):
        """A nested task can have four leading spaces while a top-level example cannot."""
        c = self.core()
        body = ("Intro\n\n    - [ ] hidden\n\n- Parent\n    - [ ] nested\n\n"
                "          - [x] hidden example\n  - [x] sibling\n")
        self.assertEqual([item["text"] for item in c.checkboxes(body)], ["nested", "sibling"])

    def test_commented_checkboxes_do_not_count_or_receive_progress(self):
        """An example fence in a hidden block cannot mask a later real requirement."""
        c = self.core()
        body = "<!--\n- [x] hidden\n\n```\n-->\n~~~\n<!--\n~~~\n- [ ] visible\n"
        self.assertEqual([item["text"] for item in c.checkboxes(body)], ["visible"])
        self.assertEqual(c.set_checkboxes(body, [1], True), body.replace("[ ] visible", "[x] visible"))

    def test_raw_html_blocks_cannot_hide_completed_items_from_sync(self):
        """An HTML literal has no checkbox, even if its contents look like a list."""
        c = self.core()
        item = "- [x] evidence"
        for start, end in (("<PRE class='sample'>", "</pre>"), ("<script>", "</SCRIPT>"),
                           ("<style>", "</style>"), ("<textarea>", "</textarea>"),
                           ("<![CDATA[", "]]>"), ("<?xml", "?>"), ("<!DOCTYPE", ">"),
                           ("<div>", "</div>\n"), ("<custom-tag id='example'>", "</custom-tag>\n")):
            with self.subTest(start=start):
                wrapped = f"{start}\n{item}\n{end}"
                self.assertNotEqual(c.sync_progress(wrapped), c.sync_progress(item))
                body = wrapped + "\n- [ ] visible"
                self.assertEqual(c.set_checkboxes(body, [1], True), wrapped + "\n- [x] visible")
        self.assertEqual(c.checkboxes("<pre>\n\n- [x] hidden\n</pre>"), [])
        self.assertEqual(c.checkboxes("1. <pre>\n\n   - [x] hidden\n   </pre>"), [])
        self.assertEqual(c.checkboxes("- <pre>\n  - [ ] hidden\n- [x] real")[0]["text"], "real")
        self.assertEqual(c.checkboxes("<div>\n</div>\n- [ ] hidden\n\n- [ ] real")[0]["text"], "real")

    def test_angle_bracket_placeholders_do_not_hide_the_next_requirement(self):
        """Markdown permits underscores in attributes but not in element names."""
        c = self.core()
        for placeholder in ("<deployment_target>", "</deployment_target>", "<déploiement>", "<x data_ä='1'>"):
            body = placeholder + "\n- [ ] Confirm staging"
            self.assertNotEqual(c.sync_progress(body), c.sync_progress(placeholder))
            self.assertEqual(c.set_checkboxes(body, [1], True), body.replace("[ ]", "[x]"))
        self.assertEqual(c.checkboxes("<deployment-target data_x='1'>\n- [ ] literal"), [])
        self.assertEqual(c.checkboxes("- Parent\n<custom>\n2. [ ] literal"), [])
        self.assertEqual(c.checkboxes("- Parent\n  <custom>\n2. [ ] real")[0]["text"], "real")

    def test_ordered_requirements_after_headings_and_tables_reach_landing_and_sync(self):
        """An underline ends the preceding paragraph, so a list can start at two."""
        c = self.core()
        for block in ("Release checks\n==============", "Checks\n-", "Checks\n  --  ", "Checks\n---",
                      "A | B\n-- | --", "| A | B |\n| :- | -: |\n| x | y |", "A\n:-:\nrow",
                      "A\\|B | C\n--|--\nrow\nmore", "- Parent\n  Heading\n  ==="):
            with self.subTest(block=block):
                indent = "  " if block.startswith("- Parent") else ""
                body = block + "\n" + indent + "2. [ ] Verify rollback"
                task = c.Task("1", "p", "Work", description=body, state="In progress", assignees=["7"])
                self.assertEqual(c.completion_reasons(task, [task], "7"),
                                 ["Acceptance or validation checklist remains incomplete"])
                done = c.set_checkboxes(body, [1], True)
                self.assertNotEqual(c.sync_progress(done), c.sync_progress(done.replace("rollback", "other")))
        for paragraph in ("===", "Title\n    ===", "Title\n= =", "A | B\n---|---|---",
                          "A | B\n---|---\n\nParagraph", "A | B\n---|---\n~~~"):
            self.assertEqual(c.checkboxes(paragraph + "\n2. [ ] example"), [])
        self.assertEqual(len(c.checkboxes("- [x] claim\n===\n  2. [ ] continuation")), 1)

    def test_ordered_continuations_do_not_split_completed_paragraphs(self):
        """Only an ordered list starting at one can interrupt an open paragraph."""
        c = self.core()
        for prefix in ("", "  2. still part of the claim\n", "        continued\n"):
            body = "- [x] rollout\n" + prefix + "  2) [ ] staging only"
            self.assertEqual([item["text"] for item in c.checkboxes(body)], ["rollout"])
            self.assertNotEqual(c.sync_progress(body), c.sync_progress(body.replace("staging", "production")))
        for body in ("1. [x] done\n2. [ ] sibling", "- [x] done\n  01. [ ] nested",
                     "- [x] done\n  > quote\n  2. [ ] nested", "- [x] done\n  > quote\nlazy\n  2. [ ] nested",
                     "- [x] done\n\n  2) [ ] nested", "- [x] done\n  1. [ ] nested"):
            self.assertEqual([i["checked"] for i in c.checkboxes(body)], [True, False])
        # At column zero the bullet list has ended. A new ordered list
        # can start at two without changing the preceding item.
        outside = "- [x] Deploy\n2. Use staging only"
        self.assertEqual(c.sync_progress(outside), c.sync_progress("- [x] Deploy"))

    def test_empty_list_marker_opens_a_container_only_for_immediate_content(self):
        """A nested requirement can block landing while a separated code example cannot."""
        c = self.core()
        for marker in ("10.", "10)   ", "1.\t", "-", "* ", "+", "- -"):
            with self.subTest(marker=marker):
                body = marker + "\r\n    - [ ] recovery"
                task = c.Task("1", "p", "Work", description=body, state="In progress", assignees=["7"])
                self.assertIn("Acceptance or validation checklist remains incomplete",
                              c.completion_reasons(task, [task], "7"))
                self.assertEqual(c.set_checkboxes(body, [1], True), body.replace("[ ]", "[x]"))
        for prefix in ("10.\n\n", "Paragraph\n10.\n", "10.\n  \n", "10.\n    example\n\n    "):
            self.assertEqual(c.checkboxes(prefix + "    - [ ] code"), [])

    def test_setup_is_idempotent_and_refuses_edited_blocks_without_partial_writes(self):
        b = importlib.import_module("agent_box.repo_binding")
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "AGENTS.md").write_bytes(b"User rules\r\n")
            binding = b.Binding("vikunja", "https://tasks.example", "12")
            b.write_setup(root, binding)
            before = (root / "AGENTS.md").read_bytes()
            b.write_setup(root, binding)
            self.assertEqual((root / "AGENTS.md").read_bytes(), before)
            self.assertTrue(before.endswith(b"User rules\r\n"))
            (root / "AGENTS.md").write_bytes(before.replace(b"Read the tracked task", b"Changed rule"))
            previous = (root / ".agent-box.json").read_bytes()
            binding.project = "99"
            with self.assertRaises(Exception):
                b.write_setup(root, binding)
            self.assertEqual((root / ".agent-box.json").read_bytes(), previous)


if __name__ == "__main__":
    unittest.main()
