"""Managed worktree commands use real Git and a simulated tracker."""
import shlex
import sys
import tempfile
import unittest
from contextlib import chdir
from pathlib import Path
from unittest.mock import Mock, patch

from agent_box import git_workflow as gw, provider_runner, text_delivery, workflow, workflow_state
from agent_box.config import Config
from agent_box.errors import AgentBoxError
from agent_box.repo_binding import Binding
from agent_box.tracker.core import Task
from workflow_fixtures import (
    BINDING, candidate, clone, install_profiles, managed_runner, patch_agent_homes, repository, routing_session,
)


class ManagedWorktreeTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory(prefix="agent box worktrees ")
        self.addCleanup(directory.cleanup)
        self.root = repository(directory.name).resolve()
        self.directory = Path(directory.name)
        self.state = self.directory / "state"
        self.parent = Task("7", "1", "Parent", state="Ready")
        self.tasks = {self.parent.id: self.parent}
        self.config = Config.from_dict({"workflow": {"enabled": True}})
        self.config.workflow.sync.policy = "off"
        self.config.workflow.review.policy = "off"
        adapter = self.adapter = Mock()
        adapter.get.side_effect = self.tasks.__getitem__
        adapter.resolve.side_effect = lambda ident, *_args, **_kwargs: adapter.get(ident)
        adapter.identity.return_value = {"id": 1}
        adapter.update.side_effect = self.update
        adapter.set_state.side_effect = lambda task, state: self.update(task, {"state": state})
        for setting in (
            patch.object(workflow, "effective_config", return_value=self.config),
            patch.object(Binding, "load", return_value=BINDING),
            patch.object(workflow, "make_adapter", return_value=adapter),
            patch.object(workflow, "WORKFLOW_STATE", self.state),
            patch.object(workflow_state, "WORKFLOW_STATE", self.state),
        ):
            setting.start()
            self.addCleanup(setting.stop)

    @staticmethod
    def update(task, fields):
        for key, value in fields.items():
            setattr(task, key, value)
        return task

    def dispatch(self, *args, cwd=None):
        with chdir(cwd or self.root):
            return workflow.dispatch(workflow.parser().parse_args(args))

    def begin(self, task="7", *, cwd=None):
        self.config.workflow.worktrees = True
        return self.dispatch("begin", task, "--worktree", cwd=cwd)

    def child(self):
        child = Task("8", "1", "Child", state="Ready", parent=self.parent.id)
        self.parent.children.append(child.id)
        self.tasks[child.id] = child
        return child

    def test_sparse_configuration_refuses_both_flags_and_plain_begin_still_switches(self):
        """A saved opt-in is required for isolated checkouts, including on explicit resume."""
        for command in ("begin", "resume"):
            with self.subTest(command=command), self.assertRaisesRegex(AgentBoxError, "Git worktrees"):
                self.dispatch(command, "7", "--worktree")
        self.adapter.update.assert_not_called()
        self.assertFalse((self.root / ".agent-box").exists())
        self.config.workflow.worktrees = True
        result = self.dispatch("begin", "7")
        self.assertEqual(gw.current_branch(self.root), "ab/7-parent")
        self.assertNotIn("worktree", result)
        self.assertFalse((self.root / ".agent-box").exists())

    def test_creates_in_main_and_reuses_from_a_linked_checkout_subdirectory(self):
        """Worktree discovery follows the Git family, even from a second checkout and after renaming a task."""
        before = gw.head_sha(self.root)
        result = self.begin()
        target = self.root / ".agent-box/worktrees/7-parent"
        self.assertEqual(result["branch_start"], {"branch": "ab/7-parent", "from_branch": "main", "commit": before})
        self.assertEqual(Path(result["worktree"]["path"]), target)
        self.assertEqual(gw.head_sha(target), before)
        self.assertEqual(gw.current_branch(self.root), "main")
        self.assertEqual((self.root / ".agent-box/.gitignore").read_bytes(), b"*\n")
        self.assertEqual(gw.worktree_changes(self.root), [])
        self.assertFalse((self.root / ".gitignore").exists())

        second = self.directory / "second checkout"
        gw.git(self.root, "worktree", "add", "--detach", second, before)
        nested = second / "subdirectory"
        nested.mkdir()
        self.parent.title = "Renamed parent"
        for command, flags in (("begin", ("--resume",)), ("resume", ())):
            with self.subTest(command=command):
                result = self.dispatch(command, "7", "--worktree", *flags, cwd=nested)
                self.assertEqual(Path(result["worktree"]["path"]), target)
                self.assertIsNone(result["branch_start"])
        self.assertIsNone(gw.current_branch(second))
        self.assertTrue(nested.is_dir())
        self.assertEqual(gw.head_sha(second), before)

    def test_new_worktree_can_start_from_a_dirty_detached_main_subdirectory(self):
        """Isolating work leaves the calling index, tracked edits and untracked files in place."""
        nested = self.root / "src"
        nested.mkdir()
        tracked = nested / "app.py"
        tracked.write_text("committed")
        gw.git(self.root, "add", "src")
        gw.git(self.root, "commit", "-m", "seed tracked file")
        tip = gw.head_sha(self.root)
        gw.git(self.root, "switch", "--detach")
        tracked.write_text("staged")
        gw.git(self.root, "add", "src")
        tracked.write_text("unstaged")
        untracked = nested / "draft"
        untracked.write_text("keep me")
        changes = gw.worktree_changes(self.root)
        excludes = (self.root / ".git/info/exclude").read_bytes()
        result = self.begin(cwd=nested)

        self.assertIsNone(gw.current_branch(self.root))
        self.assertEqual(gw.worktree_changes(self.root), changes)
        self.assertEqual(gw.head_sha(self.root), tip)
        self.assertEqual(gw.git(self.root, "show", ":src/app.py"), "staged")
        self.assertEqual(tracked.read_text(), "unstaged")
        self.assertEqual(untracked.read_text(), "keep me")
        self.assertEqual((self.root / ".git/info/exclude").read_bytes(), excludes)
        self.assertEqual((Path(result["worktree"]["path"]) / "src/app.py").read_text(), "committed")

    def test_start_reserves_the_destination_checkout_instead_of_the_caller(self):
        """A worker on the task checkout fences reuse while the caller's lock stays independent."""
        with workflow_state.lock(self.root, "work"):
            result = self.begin()
        target = Path(result["worktree"]["path"])
        with workflow_state.lock(target, "work"), self.assertRaisesRegex(AgentBoxError, "Another local work"):
            self.dispatch("resume", "7", "--worktree")
        self.assertEqual(gw.current_branch(target), "ab/7-parent")

    def test_start_reserves_review_budget_inside_the_main_launch_grants(self):
        """A main launch can reserve a future checkout and shares its budget lock after registration."""
        self.config.workflow.worktrees = True
        grants = [self.state / directory for directory in workflow_state.prepare_checkout(self.state, self.root)]
        open_lock = workflow_state._open_lock

        def scoped_open_lock(path, *, read_only=False, create=True):
            if not read_only and not any(path.is_relative_to(grant) for grant in grants):
                raise PermissionError(f"Lock is outside the main launch grants: {path}")
            return open_lock(path, read_only=read_only, create=create)

        with patch.object(workflow_state, "_open_lock", side_effect=scoped_open_lock):
            target = Path(self.begin()["worktree"]["path"])
            with workflow_state.lock(target, "review-budget"):
                with self.assertRaisesRegex(AgentBoxError, "Another local review-budget"):
                    self.dispatch("resume", "7", "--worktree")
            self.assertEqual(self.dispatch("resume", "7", "--worktree")["worktree"]["path"], str(target))

    def test_plain_begin_and_resume_preserve_the_managed_checkout_for_its_task(self):
        """Only the task already using a managed checkout can continue there without the flag."""
        task = self.child()
        target = Path(self.begin(task.id)["worktree"]["path"])
        other = Task("9", "1", "Other", state="In progress", assignees=["1"])
        self.tasks[other.id] = other
        gw.git(self.root, "branch", gw.branch_name(other), "main")
        self.config.workflow.worktrees = False
        self.adapter.update.reset_mock()

        for command, flags in (("begin", ("--resume",)), ("resume", ())):
            with self.subTest(command=command):
                with self.assertRaisesRegex(AgentBoxError, "your own checkout or pass --worktree"):
                    self.dispatch(command, other.id, *flags, cwd=target)
                self.adapter.update.assert_not_called()
                result = self.dispatch(command, task.id, *flags, cwd=target)
                self.assertEqual(result["branch"], gw.branch_name(task))
                self.assertEqual(gw.current_branch(target), gw.branch_name(task))
                self.adapter.update.reset_mock()

    def test_begin_adopts_a_fetched_remote_task_branch_with_tracking(self):
        """Starting from a fetched branch retains published work and its upstream despite the different title."""
        branch = "ab/7-published"
        gw.git(self.root, "switch", "-c", branch)
        gw.git(self.root, "commit", "--allow-empty", "-m", "published work")
        tip = gw.head_sha(self.root)
        gw.git(self.root, "push", "origin", branch)
        other = clone(self.directory)
        result = self.begin(cwd=other)
        target = other / ".agent-box/worktrees/7-published"
        self.assertEqual(Path(result["worktree"]["path"]), target)
        self.assertEqual(gw.head_sha(target), tip)
        self.assertEqual(gw.git(target, "rev-parse", "--abbrev-ref", "@{upstream}"), f"origin/{branch}")
        self.assertEqual(gw.current_branch(other), "main")
        self.assertIsNone(result["branch_start"])

    def test_resume_recovers_a_live_remote_branch_from_an_unrelated_checkout(self):
        """Live resume recovers the verified commit even if the clone has no tracking ref yet."""
        other = clone(self.directory)
        branch = "ab/7-published"
        gw.git(self.root, "switch", "-c", branch)
        gw.git(self.root, "commit", "--allow-empty", "-m", "published work")
        tip = gw.head_sha(self.root)
        gw.git(self.root, "push", "origin", branch)
        gw.git(other, "switch", "-c", "unrelated")
        (other / "draft").write_text("unfinished")
        self.config.workflow.worktrees = True
        self.parent.state, self.parent.assignees = "In progress", ["1"]
        result = self.dispatch("resume", "7", "--worktree", cwd=other)
        self.assertEqual(gw.head_sha(Path(result["worktree"]["path"])), tip)
        self.assertEqual(gw.current_branch(other), "unrelated")
        self.assertEqual((other / "draft").read_text(), "unfinished")

    def test_new_worktree_refuses_to_leave_recorded_evidence_in_the_caller(self):
        """An unoccupied branch still needs its existing checkout to retain workflow provenance."""
        initial = self.dispatch("begin", "7")
        evidence_file = workflow.evidence_path(self.root, self.parent)
        saved = evidence_file.read_bytes()
        gw.git(self.root, "switch", "main")
        self.adapter.update.reset_mock()
        self.config.workflow.worktrees = True
        target = self.root / ".agent-box/worktrees/7-parent"

        for command, flags in (("begin", ("--resume",)), ("resume", ())):
            with self.subTest(command=command):
                with self.assertRaises(AgentBoxError) as failure:
                    self.dispatch(command, "7", "--worktree", *flags)
                self.assertIn(f"Task 7 has workflow evidence in {self.root}", str(failure.exception))
                self.assertIn("without --worktree", str(failure.exception))

        self.assertFalse(target.exists())
        self.assertFalse(workflow.evidence_path(target, self.parent).exists())
        self.assertEqual(evidence_file.read_bytes(), saved)
        self.assertEqual(gw.current_branch(self.root), "main")
        self.assertEqual(gw.local_branch_head(self.root, initial["branch"]), initial["task_branch_head"])
        self.adapter.update.assert_not_called()

    def test_child_worktree_refuses_to_strand_the_parent_evidence(self):
        """An implicitly provisioned parent checkout would start empty while its provenance stays in main."""
        self.dispatch("begin", "7")
        self.assertTrue(workflow.read_evidence(self.root, self.parent))
        gw.git(self.root, "switch", "main")
        self.child()
        with self.assertRaisesRegex(AgentBoxError, f"Task 7 has workflow evidence in {self.root}"):
            self.begin("8")
        self.assertFalse((self.root / ".agent-box/worktrees").exists())
        self.assertEqual(gw.current_branch(self.root), "main")

    def test_before_sync_command_runs_in_the_task_checkout(self):
        """Run from the caller's checkout, the sync would read that checkout's code and storage."""
        self.config.workflow.sync.policy = "always"
        request = {"status": "REQUIRED", "command": "agent-box workflow sync 7 --event before"}
        with patch("agent_box.plan_sync.schedule", return_value=request):
            result = self.begin()
        target = result["worktree"]["path"]
        self.assertEqual(result["plan_sync"]["command"],
                         f"cd {shlex.quote(target)} && agent-box workflow sync 7 --event before")

    def test_new_worktree_refuses_to_strand_a_review_limit(self):
        """A user's review ceiling recorded for the caller's checkout must not reset in a fresh worktree."""
        self.dispatch("begin", "7")
        self.dispatch("review-budget", "7", "--limit", "0", "--reason", "user stopped review")
        workflow.evidence_path(self.root, self.parent).unlink()
        gw.git(self.root, "switch", "main")
        self.config.workflow.worktrees = True
        with self.assertRaisesRegex(AgentBoxError, f"Task 7 has workflow evidence in {self.root}"):
            self.dispatch("begin", "7", "--worktree", "--resume")
        self.assertFalse((self.root / ".agent-box/worktrees").exists())

    def test_scouts_ignore_ambiguous_task_refs_without_a_managed_checkout(self):
        """The checkout guard must not resolve branches that a read-only scout never needed."""
        gw.git(self.root, "branch", "ab/7-old")
        gw.git(self.root, "branch", "ab/7-new")
        workflow.require_task_checkout(self.root, self.parent)

    def test_inspect_from_main_qualifies_the_plan_sync_command(self):
        """Run from main, a manual sync would read main's head instead of the task revision."""
        target = Path(self.begin()["worktree"]["path"])
        result = self.dispatch("inspect", "7")
        self.assertEqual(result["plan_sync"]["command"], f"cd {shlex.quote(str(target))} && agent-box workflow sync 7")

    def test_occupied_branch_in_main_is_preserved(self):
        """Opting in cannot displace the user's current task checkout or claim the task."""
        gw.git(self.root, "switch", "-c", "ab/7-parent")
        with self.assertRaisesRegex(AgentBoxError, "occupied by a user-owned worktree"):
            self.begin()
        self.assertEqual(gw.current_branch(self.root), "ab/7-parent")
        self.adapter.update.assert_not_called()

    def test_user_owned_linked_worktree_is_reported_and_never_reused(self):
        """A matching local ref alone does not give agent-box ownership of a linked checkout."""
        other = self.directory / "user checkout"
        gw.git(self.root, "worktree", "add", "-b", "ab/7-parent", other, "main")
        (other / "draft").write_text("user work")
        self.config.workflow.worktrees = True
        result = self.dispatch("inspect", "7")
        self.assertEqual(result["worktree"]["ownership"], "user-owned")
        self.assertEqual(Path(result["worktree"]["path"]), other)
        for command in ("begin", "resume"):
            self.parent.state, self.parent.assignees = "In progress", ["1"]
            with self.subTest(command=command), self.assertRaisesRegex(AgentBoxError, "user-owned"):
                self.dispatch(command, "7", "--worktree")
        self.assertEqual((other / "draft").read_text(), "user work")
        self.assertEqual(gw.current_branch(other), "ab/7-parent")
        self.assertFalse((self.root / ".agent-box").exists())

    def test_reserved_path_refuses_unregistered_files_and_another_branch(self):
        """A path collision cannot lead to cleanup, checkout or a tracker claim."""
        target = self.root / ".agent-box/worktrees/7-parent"
        target.parent.mkdir(parents=True)
        target.write_text("user file")
        with self.assertRaisesRegex(AgentBoxError, "exists without a registered worktree"):
            self.begin()
        self.assertEqual(target.read_text(), "user file")
        target.unlink()
        gw.git(self.root, "worktree", "add", "-b", "unrelated", target, "main")
        with self.assertRaisesRegex(AgentBoxError, "holds unrelated"):
            self.begin()
        self.adapter.update.assert_not_called()
        self.assertEqual(gw.current_branch(target), "unrelated")

    def test_creating_the_ignore_rule_preserves_visible_files_in_agent_box(self):
        """Tracked and visible untracked paths block the wildcard before Git can hide local files."""
        directory = self.root / ".agent-box"
        directory.mkdir()
        visible = directory / "local notes"
        visible.write_text("user data")
        branch = gw.branch_name(self.parent)
        target = directory / "worktrees" / branch.removeprefix("ab/")

        for tracked in (False, True):
            with self.subTest(tracked=tracked):
                if tracked:
                    gw.git(self.root, "add", "--", visible)
                with self.assertRaisesRegex(AgentBoxError, r"\.agent-box contains"):
                    gw.switch_branch(self.root, branch, "main", worktree=target)
                self.assertFalse((directory / ".gitignore").exists())
                self.assertFalse(target.exists())
                self.assertEqual(visible.read_text(), "user data")

    def test_implicit_parent_and_child_use_separate_checkouts_and_checkout_evidence(self):
        """Starting a child can provision its parent and records the Ready start only in the child checkout."""
        child = self.child()
        result = self.begin(child.id)
        parent_root = self.root / ".agent-box/worktrees/7-parent"
        child_root = self.root / ".agent-box/worktrees/8-child"
        self.assertEqual(gw.current_branch(parent_root), "ab/7-parent")
        self.assertEqual(gw.current_branch(child_root), "ab/8-child")
        self.assertEqual(Path(result["worktree"]["path"]), child_root)
        self.assertEqual(gw.head_sha(parent_root), gw.head_sha(child_root))
        self.assertEqual(result["parent_branch_start"]["from_branch"], "main")
        self.assertEqual(result["branch_start"]["from_branch"], "ab/7-parent")
        self.assertEqual(workflow.read_evidence(parent_root, self.parent)["branch_root"], self.parent.id)
        self.assertEqual(workflow.read_evidence(child_root, child)["child_start"]["parent"], self.parent.id)
        for task in (self.parent, child):
            self.assertEqual(workflow.read_evidence(self.root, task), {})
        self.assertEqual(gw.current_branch(self.root), "main")

    def test_child_forks_from_the_managed_parent_tip(self):
        """The child's checkout includes parent work that the main checkout does not contain."""
        parent = Path(self.begin()["worktree"]["path"])
        gw.git(parent, "commit", "--allow-empty", "-m", "parent work")
        tip = gw.head_sha(parent)
        child = self.child()
        result = self.begin(child.id, cwd=parent)
        child_root = Path(result["worktree"]["path"])
        self.assertEqual(gw.head_sha(child_root), tip)
        self.assertNotEqual(gw.head_sha(self.root), tip)
        self.assertEqual(workflow.read_evidence(child_root, child)["child_start"]["head"], tip)
        self.assertEqual(gw.current_branch(parent), "ab/7-parent")

    def test_native_delegates_receive_the_managed_checkout_in_the_handoff_and_assignment(self):
        """A native child that starts in the coordinator's workspace can locate the task files."""
        target = Path(self.begin()["worktree"]["path"])
        nested = target / "sub"
        nested.mkdir()
        brief = self.directory / "brief.md"
        brief.write_text("Inspect the project files.")
        self.config._session_container = False
        for role in ("worker", "scout"):
            self.config.workflow.role(role).models = [candidate("codex", "task-model", "high")]
        patch_agent_homes(self, self.directory)
        install_profiles(self.config)

        with routing_session("codex"), patch.object(text_delivery, "WORKFLOW_TEXTS", self.state / "texts"):
            for role, instruction in (("worker", "Edit files only under"), ("scout", "Read the task checkout at")):
                with self.subTest(role=role):
                    result = self.dispatch("delegate", "7", "--role", role, "--native", "--brief", str(brief),
                                           cwd=nested)
                    self.assertEqual(result["launch"], "native")
                    self.assertEqual(result["checkout"], str(target))
                    assignment = Path(result["input"]["path"]).with_name("source.txt").read_text(encoding="utf-8")
                    self.assertIn(f"{instruction} `{target}`.", assignment)

    def test_delegates_from_the_main_checkout_report_the_task_worktree_before_launch(self):
        """Both roles must use the task checkout so they inspect the right files and use its storage."""
        continuation = self.begin()["worktree"]["continue"]
        self.config.workflow.worktrees = False
        brief = self.directory / "brief.md"
        brief.write_text("Inspect the project files.")
        route = candidate("codex", "task-model", "high")
        for role in ("worker", "scout"):
            self.config.workflow.role(role).models = [route]

        with (
            patch.object(workflow, "candidates", return_value={**route, "fallbacks": []}),
            patch.object(workflow, "execute") as execute,
            patch.object(text_delivery, "publish") as publish,
        ):
            for role in ("worker", "scout"):
                with self.subTest(role=role):
                    with self.assertRaises(AgentBoxError) as failure:
                        self.dispatch("delegate", "7", "--role", role, "--managed", "--brief", str(brief))
                    self.assertIn(continuation, str(failure.exception))
        execute.assert_not_called()
        publish.assert_not_called()

    def test_managed_worker_receives_the_task_checkout_and_archives_its_reply_there(self):
        """Delegating from a subdirectory uses the task root for both the scoped CLI and its reply archive."""
        target = Path(self.begin()["worktree"]["path"])
        sub = target / "sub"
        sub.mkdir()
        brief = self.directory / "brief.md"
        brief.write_text("Update the assigned file.")
        self.config._session_container = False
        route = candidate("agy", "claude-sonnet-5-5-low", "default")
        self.config.workflow.worker.models = [route]
        with (
            patch.object(provider_runner, "WORKFLOW_STATE", self.state),
            patch.object(text_delivery, "WORKFLOW_TEXTS", self.state / "texts"),
            patch.object(workflow, "candidates", return_value={**route, "fallbacks": []}),
            patch.object(workflow, "run", side_effect=managed_runner(lambda *args, **kwargs: "Worker report")) as run,
        ):
            result = self.dispatch("delegate", "7", "--role", "worker", "--managed", "--brief", str(brief),
                                   "--write-path", "change.py", cwd=sub)
        self.assertEqual(run.call_args.args[2], target)
        self.assertEqual(run.call_args.args[0]["assignment"], {"writes": ["change.py"]})
        self.assertTrue(run.call_args.kwargs["work_fds"])
        reply = Path(result["response_path"])
        storage = self.state / workflow_state.family_directory(self.root) / "worktrees" / workflow_state.repository_key(target)
        self.assertEqual(reply.parent, storage / "delegate-responses")
        self.assertEqual(reply.read_text(), "Worker report")

    def test_validate_and_review_require_the_managed_task_checkout(self):
        """Commands from the main checkout report the continuation before creating any evidence."""
        target = Path(self.begin()["worktree"]["path"])
        self.config.workflow.worktrees = False
        continuation = self.dispatch("inspect", "7")["worktree"]["continue"]
        marker = self.directory / "validation-ran"
        command = ("validate", "7", "--", sys.executable, "-c",
                   "from pathlib import Path; import sys; Path(sys.argv[1]).touch()", str(marker))
        for args in (command, ("review", "7"), ("review", "7", "--result", "answer.md"),
                     ("review-budget", "7", "--limit", "9", "--reason", "user decision"),
                     ("sync", "7", "--managed")):
            with self.subTest(args=args), self.assertRaises(AgentBoxError) as failure:
                self.dispatch(*args)
            self.assertIn(continuation, str(failure.exception))
        self.assertFalse(marker.exists())
        self.assertEqual(workflow.read_evidence(self.root, self.parent), {})

        self.dispatch(*command, cwd=target)
        self.assertTrue(marker.exists())
        self.assertEqual(self.dispatch("review", "7", cwd=target)["review"]["verdict"], "SKIPPED")

    def test_inspect_points_at_the_task_checkout_and_validation_stays_there(self):
        """An active task keeps its checkout and validation after the setting is disabled."""
        self.config.workflow.sync.policy = "always"
        with patch("agent_box.plan_sync.schedule") as schedule:
            target = Path(self.begin()["worktree"]["path"])
        self.assertEqual(schedule.call_args.args[0], target)
        self.assertEqual(schedule.call_args.kwargs["head"], gw.head_sha(target))
        self.config.workflow.sync.policy = "off"
        gw.git(target, "commit", "--allow-empty", "-m", "task work")
        self.dispatch("validate", "7", "--", sys.executable, "-c", "pass", cwd=target)
        self.config.workflow.worktrees = False
        outside = self.dispatch("inspect", "7")
        self.assertEqual(outside["worktree"]["ownership"], "managed")
        self.assertEqual(outside["worktree"]["path"], str(target))
        command = f"cd {shlex.quote(str(target))} && agent-box workflow inspect 7"
        self.assertEqual(outside["worktree"]["continue"], command)
        self.assertEqual(outside["next_step"], command)
        self.assertIsNone(outside["validation"])
        self.assertEqual(self.dispatch("inspect", "7", cwd=target)["validation"]["exit"], 0)
        self.assertEqual(workflow.read_evidence(self.root, self.parent), {})
