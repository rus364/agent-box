"""Managed worktree commands use real Git and a simulated tracker."""
import json
import os
import shlex
import shutil
import subprocess
import sys
import tempfile
import unittest
from contextlib import chdir, redirect_stdout
from io import StringIO
from pathlib import Path
from unittest.mock import Mock, patch

from agent_box import (
    git_workflow as gw, migrations, project_config, provider_runner, repo_binding, review_results, role_tools, text_delivery,
    workflow, workflow_state,
)
from agent_box.config import Config, ScoutConfig, effective_config
from agent_box.errors import AgentBoxError
from agent_box.repo_binding import BINDING_FILE, Binding, binding_document, git_dir
from agent_box.tracker.core import Task, TrackerError, claim
from workflow_fixtures import (
    BINDING, answer, candidate, clone, install_profiles, managed_runner, patch_agent_homes, repository,
    routing_session, selected_route,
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
        adapter.subtree.return_value = [BINDING.project]
        adapter.set_state.side_effect = lambda task, state: self.update(task, {"state": state})
        self.binding_patch = patch.object(Binding, "load", return_value=BINDING)
        for setting in (
            patch.object(workflow, "effective_config", return_value=self.config),
            self.binding_patch,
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

    def test_github_begin_commits_guidance_first_in_the_parent_worktree(self):
        """The new parent carries the refresh and its child inherits it, with the base untouched."""
        self.assertEqual(self.config.workflow.merge_mode, "github")
        base = self.commit(self.root, "AGENTS.md", "Project rules\n")
        gw.git(self.root, "push", "origin", "main")
        child = self.child()

        result = self.begin(child.id)

        self.assertEqual(gw.head_sha(self.root), base)
        self.assertEqual((self.root / "AGENTS.md").read_text(), "Project rules\n")
        self.assertEqual(result["parent_branch_start"]["commit"], result["task_branch_head"])
        target = Path(result["worktree"]["path"])
        self.assertEqual(gw.git(target, "rev-parse", "HEAD^"), base)
        self.assertEqual(gw.git(target, "show", "-s", "--format=%s"), "docs: sync agent-box workflow instructions")
        self.assertEqual(gw.changed_paths(target, base, "HEAD"), ["AGENTS.md"])
        self.assertTrue((target / "AGENTS.md").read_text().endswith("Project rules\n"))
        self.config.workflow.review.sensitive_paths = ["AGENTS.md"]
        self.assertEqual(workflow.diff_stats(target, "main", self.config.workflow.review), ([], 0))
        self.commit(target, "AGENTS.md", (target / "AGENTS.md").read_text() + "Human edit\n")
        self.assertEqual(workflow.diff_stats(target, "main", self.config.workflow.review)[0], ["AGENTS.md"])

    def test_review_counts_a_self_checksummed_workflow_block(self):
        """A valid checksum alone cannot exempt custom task instructions from review triggers."""
        self.commit(self.root, "AGENTS.md", "Project rules\n")
        gw.git(self.root, "push", "origin", "main")
        target = Path(self.begin()["worktree"]["path"])
        agents = target / "AGENTS.md"
        self.commit(target, "AGENTS.md", repo_binding.update_block(agents.read_text(), "Custom guidance\n",
                                                                   "workflow", agents))

        paths, lines = workflow.diff_stats(target, "main", self.config.workflow.review)

        self.assertEqual(paths, ["AGENTS.md"])
        self.assertGreater(lines, 0)

    def test_github_begin_uses_original_source_when_committed_guidance_is_unusable(self):
        """Content that cannot be safely refreshed must still be usable as the parent branch source."""
        agents = self.root / "AGENTS.md"
        block = repo_binding.block_text("Old guidance\n", "workflow").encode()
        cases = (
            ("User-edited block", block.replace(b"Old guidance", b"Edited guidance")),
            ("Malformed", block + block),
            ("can't decode", b"\xff"),
            ("non-regular Git entry", None),
        )
        for ident, (reason, data) in enumerate(cases, 10):
            with self.subTest(reason=reason):
                if data is None:
                    agents.unlink()
                    agents.symlink_to("README.md")
                else:
                    agents.write_bytes(data)
                gw.git(self.root, "add", "AGENTS.md")
                gw.git(self.root, "commit", "-m", "Unusable guidance")
                gw.git(self.root, "push", "origin", "main")
                base = gw.head_sha(self.root)
                task = self.tasks[str(ident)] = Task(str(ident), "1", f"Parent {ident}", state="Ready")

                result = self.begin(task.id)

                self.assertEqual(result["branch_start"]["commit"], base)
                self.assertEqual(gw.head_sha(self.root), base)
                self.assertEqual(len(result["warnings"]), 1)
                self.assertIn(reason, result["warnings"][0])

    def test_github_begin_uses_original_source_without_git_identity_or_after_timeout(self):
        """An unattended guidance commit may fail while the normal branch creation still succeeds."""
        base = self.commit(self.root, "AGENTS.md", repo_binding.block_text("Old guidance\n", "workflow"))
        gw.git(self.root, "push", "origin", "main")
        gw.git(self.root, "config", "--unset", "user.name")
        gw.git(self.root, "config", "--unset", "user.email")
        result = self.dispatch("begin", self.parent.id)
        self.assertEqual(result["branch_start"]["commit"], base)
        self.assertEqual(len(result["warnings"]), 1)
        self.assertIn("identity", result["warnings"][0].lower())

        gw.git(self.root, "switch", "main")
        task = self.tasks["10"] = Task("10", "1", "Another parent", state="Ready")
        run = gw._run

        def timed_out(args, *positional, **kwargs):
            if args[:2] == ["git", "log"] and args[-1] == "AGENTS.md":
                raise subprocess.TimeoutExpired(args, 30)
            return run(args, *positional, **kwargs)

        with patch.object(gw, "_run", side_effect=timed_out):
            result = self.begin(task.id)
        self.assertEqual(result["branch_start"]["commit"], base)
        self.assertEqual(len(result["warnings"]), 1)
        self.assertIn("Cannot read AGENTS.md history", result["warnings"][0])
        self.assertIn("TimeoutExpired", result["warnings"][0])
        self.assertEqual(gw.head_sha(self.root), base)

    def test_github_begin_with_older_package_keeps_the_newer_source_guidance(self):
        """Neither a new parent nor its base should acquire a rollback commit from an older runtime."""
        older = "Previous package\n"
        self.commit(self.root, "AGENTS.md", repo_binding.block_text(older, "workflow"))
        base = self.commit(self.root, "AGENTS.md", repo_binding.block_text("New guidance\n", "workflow"))
        gw.git(self.root, "push", "origin", "main")
        with patch.object(repo_binding, "AGENT_RULES", older):
            result = self.begin()
        self.assertEqual(result["branch_start"]["commit"], base)
        self.assertEqual(gw.head_sha(self.root), base)
        self.assertEqual(len(result["warnings"]), 1)
        self.assertIn("newer workflow guidance", result["warnings"][0])

    def child(self, ident="8", title="Child", *, parent=None):
        parent = self.parent if parent is None else parent
        child = Task(ident, "1", title, state="Ready", parent=parent.id)
        parent.children.append(child.id)
        self.tasks[child.id] = child
        return child

    def commit(self, root, name, content):
        (root / name).write_text(content)
        gw.git(root, "add", "--", name)
        gw.git(root, "commit", "-m", f"Edit {name}")
        return gw.head_sha(root)

    def validate(self, task, root):
        self.dispatch("validate", task.id, "--", sys.executable, "-c", "pass", cwd=root)

    def use_managed_reviewer(self, reviewer):
        patch_agent_homes(self, self.directory)
        self.config._session_container = False
        self.config.workflow.review.policy = "always"
        self.config.workflow.review.models = [candidate("claude", "m", "high")]
        for setting in (
            patch.object(workflow, "candidates", side_effect=selected_route),
            patch.object(workflow, "preflight"),
            patch.object(workflow, "run", side_effect=managed_runner(reviewer)),
            patch.object(text_delivery, "WORKFLOW_TEXTS", self.state / "texts"),
        ):
            setting.start()
            self.addCleanup(setting.stop)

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

    def test_validate_inherits_an_uncommitted_binding_from_main(self):
        """Starting before setup is committed still lets both checkouts validate the task."""
        self.binding_patch.stop()
        main_file = self.root / BINDING_FILE
        document = binding_document(self.root, BINDING)
        document["workflow"] = {"worktrees": True, "merge_mode": "local"}
        project_config.save(main_file, document)
        main_bytes = main_file.read_bytes()
        with patch.object(workflow, "effective_config",
                          side_effect=lambda **kwargs: effective_config(self.config, **kwargs)):
            target = Path(self.dispatch("begin", self.parent.id, "--worktree")["worktree"]["path"])
            command = ("from pathlib import Path; import sys; "
                       "assert Path.cwd() == Path(sys.argv[1])")
            for cwd in (self.root, target):
                with self.subTest(cwd=cwd):
                    result = self.dispatch("validate", self.parent.id, "--", sys.executable,
                                           "-c", command, str(target), cwd=cwd)
                    self.assertEqual(result["validation"]["exit"], 0)
                    self.assertEqual(workflow.make_adapter.call_args.args[0], BINDING)

        self.assertEqual(effective_config(self.config, project_root=target).workflow.merge_mode, "local")
        self.assertEqual(main_file.read_bytes(), main_bytes)
        self.assertFalse((target / BINDING_FILE).exists())
        self.assertEqual(gw.current_branch(self.root), "main")

        override = Binding(BINDING.provider, BINDING.server, BINDING.project, recursive=True)
        # A document without the inherited settings shows that the local file replaces main's.
        document = binding_document(target, override)
        self.assertEqual(document.pop("workflow"), {"worktrees": True, "merge_mode": "local"})
        project_config.save(target / BINDING_FILE, document)
        self.assertEqual(Binding.session(target), override)
        self.assertFalse(effective_config(self.config, project_root=target).workflow.worktrees)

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

    def test_task_record_locks_share_the_family_grant_across_checkouts(self):
        """Main and managed launches share task record locks while sibling tasks keep independent reservations."""
        self.config.workflow.worktrees = True
        grants = [self.state / directory for directory in workflow_state.prepare_checkout(self.state, self.root)]
        open_lock = workflow_state._open_lock

        def scoped_open_lock(path, *, read_only=False, create=True):
            if not read_only and not any(path.is_relative_to(grant) for grant in grants):
                raise PermissionError(f"Lock is outside the main launch grants: {path}")
            return open_lock(path, read_only=read_only, create=create)

        with patch.object(workflow_state, "_open_lock", side_effect=scoped_open_lock):
            target = Path(self.begin()["worktree"]["path"])
            managed_grants = workflow_state.prepare_checkout(self.state, target)
            self.assertIn(workflow_state.family_directory(self.root), managed_grants)
            for purpose in ("review", "review-budget", "review-result"):
                options = {"task": "7"} if purpose != "review-result" else {}
                with self.subTest(purpose=purpose), workflow_state.lock(self.root, purpose, **options):
                    with self.assertRaisesRegex(AgentBoxError, f"Another local {purpose}"):
                        with workflow_state.lock(target, purpose, **options):
                            self.fail("Both checkouts acquired the same record lock")
                    if options:
                        with workflow_state.lock(target, purpose, task="8"):
                            pass
            with workflow_state.lock(target, "review-budget", task="7"):
                with self.assertRaisesRegex(AgentBoxError, "Another local review-budget"):
                    self.dispatch("resume", "7", "--worktree")
            self.assertEqual(self.dispatch("resume", "7", "--worktree")["worktree"]["path"], str(target))

    def test_plain_begin_from_a_managed_sibling_uses_a_separate_checkout(self):
        """The first sibling's worker can keep editing while a plain begin isolates the second."""
        first = self.child()
        source = Path(self.begin(first.id)["worktree"]["path"])
        other = self.child("9", "Other")
        with workflow_state.lock(source, "work", operation="delegate worker", work_task=first.id):
            (source / "draft").write_text("keep")
            result = self.dispatch("begin", other.id, cwd=source)
        target = Path(result["worktree"]["path"])
        self.assertNotEqual(target, source)
        self.assertEqual(gw.current_branch(target), gw.branch_name(other))
        self.assertEqual(gw.current_branch(source), gw.branch_name(first))
        self.assertEqual((source / "draft").read_text(), "keep")

    def test_branch_refusals_leave_both_ready_claims_and_checkouts_untouched(self):
        """A child or parent ref that cannot be used must fail before either tracker write."""
        self.config.workflow.worktrees = True
        child = self.child()
        start = gw.head_sha(self.root)
        later = self.commit(self.root, "later", "remote work")
        branch = gw.branch_name(child)
        gw.git(self.root, "branch", branch, start)
        for case in ("exists", "behind", "diverged", "parent behind"):
            remote = f"refs/remotes/origin/{branch}"
            if case == "behind":
                gw.git(self.root, "update-ref", remote, later)
            if case == "diverged":
                tip = gw.git(self.root, "commit-tree", "HEAD^{tree}", "-p", start, "-m", "local work")
                gw.git(self.root, "branch", "-f", branch, tip)
            if case == "parent behind":
                gw.git(self.root, "branch", "-D", branch)
                gw.git(self.root, "update-ref", "-d", remote)
                branch = gw.branch_name(self.parent)
                gw.git(self.root, "branch", branch, start)
                gw.git(self.root, "update-ref", f"refs/remotes/origin/{branch}", later)
            for flags in ([], ["--worktree"]):
                with self.subTest(case=case, flags=flags):
                    before = gw.worktree_inventory(self.root)
                    with self.assertRaisesRegex(AgentBoxError, "already exists" if case == "exists" else "diverged"):
                        self.dispatch("begin", child.id, *flags, *([] if case == "exists" else ["--resume"]))
                    self.adapter.update.assert_not_called()
                    self.adapter.set_state.assert_not_called()
                    for task in (self.parent, child):
                        self.assertEqual((task.state, task.assignees), ("Ready", []))
                    self.assertEqual(gw.worktree_inventory(self.root), before)
                    if case != "parent behind":
                        self.assertIsNone(gw.task_branch(self.root, self.parent))

    def test_untracked_collisions_refuse_a_child_before_claiming_its_parent(self):
        """Git would refuse the switch only after the tracker already shows both tasks as started."""
        child = self.child()
        branch = gw.branch_name(self.parent)
        gw.git(self.root, "switch", "-c", branch)
        (self.root / "folder").mkdir()
        self.commit(self.root, "folder/tracked.txt", "committed")
        gw.git(self.root, "switch", "main")
        for name, ignored in (("folder/tracked.txt", False), ("folder/tracked.txt", True), ("folder", False)):
            path = self.root / name
            path.parent.mkdir(exist_ok=True)
            path.write_text("mine")
            exclude = self.root / ".git/info/exclude"
            exclude.write_text("tracked.txt\n" if ignored else "")
            with self.subTest(name=name, ignored=ignored), self.assertRaisesRegex(AgentBoxError, f"overwritten.*{name}"):
                self.dispatch("begin", child.id, "--resume")
            self.assertEqual(path.read_text(), "mine")
            self.adapter.update.assert_not_called()
            self.adapter.set_state.assert_not_called()
            self.assertEqual((self.parent.state, gw.current_branch(self.root)), ("Ready", "main"))
            path.unlink()
            if name != "folder":
                path.parent.rmdir()
        (self.root / "folder").mkdir()
        (self.root / "folder/draft").write_text("keep")
        # Filenames are bytes: one that is not UTF-8 must neither block nor break the check.
        raw = os.fsdecode(b"caf\xe9")
        self.commit(self.root, raw, "tracked")
        self.assertEqual(self.dispatch("begin", child.id, "--resume")["branch"], gw.branch_name(child))
        self.assertEqual((self.root / "folder/draft").read_text(), "keep")

    def test_untracked_directory_replaced_by_a_task_file_refuses_before_the_claim(self):
        """Git keeps the directory's untracked files, so the switch would fail after the claim."""
        gw.git(self.root, "switch", "-c", gw.branch_name(self.parent))
        self.commit(self.root, "folder", "a file here")
        gw.git(self.root, "switch", "main")
        (self.root / "folder").mkdir()
        draft = self.root / "folder/draft"
        draft.write_text("mine")
        child = self.child()
        with self.assertRaisesRegex(AgentBoxError, "overwritten.*folder/draft"):
            self.dispatch("begin", child.id, "--resume")
        self.adapter.update.assert_not_called()
        self.assertEqual((self.parent.state, draft.read_text()), ("Ready", "mine"))
        draft.unlink()
        self.assertEqual(self.dispatch("begin", child.id, "--resume")["branch"], gw.branch_name(child))

    def test_unclaimable_child_never_starts_its_ready_parent(self):
        """A blocked, finished or foreign task cannot justify starting the deliverable."""
        self.config.workflow.worktrees = True
        child = self.child()
        self.tasks["9"] = Task("9", "1", "Dependency", state="Ready")
        for state, owners, blockers in (("Ready", [], ["9"]), ("Done", [], []), ("Ready", ["2"], [])):
            child.state, child.assignees, child.blockers = state, owners, blockers
            for flags in ([], ["--worktree"]):
                with self.subTest(state=state, owners=owners, blockers=blockers, flags=flags):
                    with self.assertRaises(TrackerError):
                        self.dispatch("begin", child.id, *flags)
                    self.adapter.update.assert_not_called()
                    self.adapter.set_state.assert_not_called()
                    self.assertEqual((self.parent.state, self.parent.assignees), ("Ready", []))
                    self.assertIsNone(gw.task_branch(self.root, self.parent))
                    self.assertEqual(gw.current_branch(self.root), "main")

    def test_an_explicit_start_moves_backlog_tasks_and_says_so(self):
        """Naming the task is the decision to work on it; a separate move to Ready added only another command."""
        self.parent.state = "Backlog"
        child = self.child()
        child.state = "Backlog"
        warnings = self.begin(child.id)["warnings"]
        self.assertEqual((self.parent.state, child.state), ("In progress", "In progress"))
        self.assertEqual(warnings, ["Task 7 was started from Backlog", "Task 8 was started from Backlog"])

    def test_begin_leaves_a_dirty_checkout_alone_and_uses_a_worktree(self):
        """Someone's edits in the main checkout are no reason to refuse a task that never needs that checkout."""
        self.commit(self.root, "shared.txt", "original\n")
        (self.root / "shared.txt").write_text("mine\n")
        with self.assertRaisesRegex(AgentBoxError, "shared.txt"):
            self.dispatch("begin", "7")
        self.assertIn("Commit intended changes", self.dispatch("inspect", "7")["next_step"])
        self.config.workflow.worktrees = True
        self.assertIn("workflow begin 7", self.dispatch("inspect", "7")["next_step"])
        result = self.dispatch("begin", "7")
        checkout = Path(result["worktree"]["path"])
        self.assertNotEqual(checkout, self.root)
        self.assertIn("uncommitted changes, so the task started in its own worktree", " ".join(result["warnings"]))
        self.assertEqual((self.root / "shared.txt").read_text(), "mine\n")
        self.assertEqual((checkout / "shared.txt").read_text(), "original\n")
        (checkout / "shared.txt").write_text("unfinished\n")
        with self.assertRaisesRegex(AgentBoxError, "shared.txt"):
            self.dispatch("begin", "7")

    def test_plain_begin_does_not_continue_over_new_files_or_reopen_a_parent(self):
        """New files on the task branch may be another session's; reopening reviewed work needs the explicit flag."""
        child = self.child()
        self.config.workflow.worktrees = False
        self.dispatch("begin", child.id)
        (self.root / "draft").write_text("unfinished")
        with self.assertRaisesRegex(AgentBoxError, "draft.*begin 8 --resume"):
            self.dispatch("begin", child.id)
        self.dispatch("begin", child.id, "--resume")
        (self.root / "draft").unlink()
        self.assertIn("already In progress", " ".join(self.dispatch("begin", child.id)["warnings"]))
        self.parent.state = "In review"
        with self.assertRaisesRegex(AgentBoxError, "To reopen it from In review.*--resume"):
            self.dispatch("begin", child.id)
        self.assertEqual(self.parent.state, "In review")

    def test_validate_merges_a_moved_base_only_into_a_clean_managed_checkout(self):
        """The merged code is what lands, so it is what validation must cover; other checkouts stay as they are."""
        self.commit(self.root, "shared.txt", "original\n")
        first, sibling = self.child(), self.child("9", "Sibling")
        first_root = Path(self.begin(first.id)["worktree"]["path"])
        sibling_root = Path(self.begin(sibling.id)["worktree"]["path"])
        merged_in = self.commit(first_root, "first.txt", "first\n")
        before = self.commit(sibling_root, "second.txt", "second\n")
        self.validate(first, first_root)
        self.dispatch("finish", first.id, cwd=first_root)
        (sibling_root / "draft").write_text("unfinished")
        with self.assertRaisesRegex(AgentBoxError, "draft"):
            self.dispatch("validate", sibling.id, "--", "true")
        self.assertEqual(gw.head_sha(sibling_root), before)
        (sibling_root / "draft").unlink()
        with patch.object(workflow, "managed_storage_key", return_value=None), \
                self.assertRaisesRegex(AgentBoxError, "From a clean .*, merge .*, then run agent-box workflow validate"):
            self.dispatch("validate", sibling.id, "--", "true")
        self.assertEqual(gw.head_sha(sibling_root), before)
        # The merge would replace an ignored file of the same name for good.
        exclude = self.root / ".git/info/exclude"
        exclude.write_text("first.txt\n")
        (sibling_root / "first.txt").write_text("local settings\n")
        with self.assertRaisesRegex(AgentBoxError, "overwritten by .*first.txt"):
            self.dispatch("validate", sibling.id, "--", "true")
        self.assertEqual((sibling_root / "first.txt").read_text(), "local settings\n")
        (sibling_root / "first.txt").unlink()
        exclude.write_text("")
        hook = self.root / ".git/hooks/pre-merge-commit"
        hook.parent.mkdir(exist_ok=True)
        hook.write_text("#!/bin/sh\nexit 1\n")
        hook.chmod(0o755)
        with self.assertRaisesRegex(AgentBoxError, "the branch is unchanged"):
            self.dispatch("validate", sibling.id, "--", "true")
        self.assertEqual((gw.head_sha(sibling_root), gw.worktree_operation(sibling_root)), (before, None))
        gw.require_clean(sibling_root)
        hook.unlink()
        with self.assertRaisesRegex(AgentBoxError, "Validation failed") as failed:
            self.dispatch("validate", sibling.id, "--", "false")
        self.assertIn("Merged ", " ".join(failed.exception.__notes__))
        gw.git(sibling_root, "reset", "--hard", before)
        result = self.dispatch("validate", sibling.id, "--", "test", "-f", "first.txt")
        head = gw.head_sha(sibling_root)
        self.assertEqual((result["head"], result["base_head"]), (head, merged_in))
        self.assertEqual(gw.git(sibling_root, "rev-parse", "HEAD^1", "HEAD^2").split(), [before, merged_in])
        self.assertIn(f"Merged {gw.branch_name(self.parent)}", result["warnings"][0])
        self.assertEqual(self.dispatch("finish", sibling.id, cwd=sibling_root)["integrated_head"], head)

    def test_plain_begin_after_tracker_claim_starts_parent_and_child_once(self):
        """A separate claim still allows first branch creation and records the child's original tip."""
        child = self.child()
        for task in (self.parent, child):
            with self.subTest(task=task.id):
                claim(self.adapter, task.id)
                self.adapter.set_state.reset_mock()
                preview = self.dispatch("inspect", task.id)
                self.assertIn(f"workflow begin {task.id}", preview["next_step"])
                self.assertNotIn("--resume", preview["next_step"])
                result = self.dispatch("begin", task.id)
                self.assertEqual(result["branch"], gw.branch_name(task))
                self.assertEqual(result["branch_start"], preview["branch_start"])
                self.adapter.set_state.assert_not_called()
                again = self.dispatch("begin", task.id)
                self.assertIn("already In progress", again["warnings"][0])
                self.assertIsNone(again["branch_start"])
        saved = workflow.read_evidence(self.root, child)
        self.assertTrue(workflow.unmoved_child(saved, gw.head_sha(self.root), self.parent.id))

    def test_plain_begin_preserves_unrelated_untracked_files_and_refuses_collisions(self):
        """Git can carry a draft across branches, but a path needed by the target must survive unchanged."""
        self.commit(self.root, "target.txt", "committed")
        gw.git(self.root, "switch", "-c", "other", "HEAD^")
        draft = self.root / "draft"
        draft.write_text("keep")
        collision = self.root / "target.txt"
        collision.write_text("mine")
        with self.assertRaisesRegex(AgentBoxError, "target.txt"):
            self.dispatch("begin", "7")
        self.assertEqual(gw.current_branch(self.root), "other")
        self.assertEqual(collision.read_text(), "mine")
        (self.root / ".gitignore").write_text("target.txt\n")
        with self.assertRaisesRegex(AgentBoxError, "target.txt"):
            self.dispatch("begin", "7")
        self.assertEqual(collision.read_text(), "mine")
        collision.rename(self.directory / "saved")
        result = self.dispatch("begin", "7")
        self.assertEqual(result["branch"], gw.branch_name(self.parent))
        self.assertEqual(collision.read_text(), "committed")
        self.assertEqual(draft.read_text(), "keep")

    def test_plain_begin_still_refuses_tracked_edits_before_claim(self):
        """Unrelated tracked edits would contaminate the new branch even if Git could carry them."""
        self.commit(self.root, "tracked", "original")
        (self.root / "tracked").write_text("local change")
        with self.assertRaisesRegex(AgentBoxError, "clean working tree.*tracked"):
            self.dispatch("begin", "7")
        self.assertEqual(self.parent.state, "Ready")
        self.assertEqual(gw.current_branch(self.root), "main")

    def test_plain_begin_and_resume_preserve_the_managed_checkout_for_its_task(self):
        """An unrelated start gets the main checkout hint even when the managed checkout is locked."""
        task = self.child()
        target = Path(self.begin(task.id)["worktree"]["path"])
        other = Task("9", "1", "Other", state="In progress", assignees=["1"])
        self.tasks[other.id] = other
        gw.git(self.root, "branch", gw.branch_name(other), "main")
        self.config.workflow.worktrees = False
        self.adapter.update.reset_mock()
        ready = Task("11", "1", "Ready task", state="Ready")
        self.tasks[ready.id] = ready
        with workflow_state.lock(target, "work"), self.assertRaises(AgentBoxError) as blocked:
            self.dispatch("begin", ready.id, cwd=target)
        self.assertIn(f"main checkout at {self.root} or pass --worktree", str(blocked.exception))
        self.assertEqual(ready.state, "Ready")
        self.assertEqual(gw.current_branch(target), gw.branch_name(task))
        self.adapter.update.assert_not_called()

        for command, flags in (("begin", ("--resume",)), ("resume", ())):
            with self.subTest(command=command):
                with workflow_state.lock(target, "work"), self.assertRaises(AgentBoxError) as blocked:
                    self.dispatch(command, other.id, *flags, cwd=target)
                self.assertIn(f"main checkout at {self.root} or pass --worktree", str(blocked.exception))
                self.adapter.update.assert_not_called()
                result = self.dispatch(command, task.id, *flags, cwd=target)
                self.assertEqual(result["branch"], gw.branch_name(task))
                self.assertEqual(gw.current_branch(target), gw.branch_name(task))
                self.adapter.update.reset_mock()

    def test_plain_begin_preserves_a_detached_or_rebranched_managed_checkout(self):
        """A registered managed path stays reserved after it leaves its task branch."""
        target = Path(self.begin()["worktree"]["path"])
        head = self.commit(target, "checkpoint", "keep this commit")
        other = Task("9", "1", "Other", state="Ready")
        self.tasks[other.id] = other
        self.adapter.update.reset_mock()

        for branch, switch in ((None, ("--detach",)), ("custom", ("-c", "custom"))):
            with self.subTest(branch=branch):
                gw.git(target, "switch", *switch)
                with self.assertRaises(AgentBoxError) as blocked:
                    self.dispatch("begin", other.id, cwd=target)
                self.assertIn(f"main checkout at {self.root} or pass --worktree", str(blocked.exception))
                self.assertEqual(gw.current_branch(target), branch)
                self.assertEqual(gw.head_sha(target), head)
                self.assertEqual(gw.local_branch_head(self.root, gw.branch_name(self.parent)), head)
                self.assertEqual(other.state, "Ready")
                self.adapter.update.assert_not_called()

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

    def test_resume_recovers_a_remote_child_with_its_parent_in_a_user_checkout(self):
        """Remote recovery can provision the child without moving the local parent."""
        parent_branch = self.dispatch("begin", self.parent.id)["branch"]
        child = self.child()
        child.state, child.assignees = "In progress", ["1"]
        child_branch = gw.branch_name(child)
        other = clone(self.directory)
        gw.git(other, "switch", "-c", child_branch)
        head = self.commit(other, "published.txt", "child work\n")
        gw.git(other, "push", "origin", child_branch)
        self.config.workflow.worktrees = True

        result = self.dispatch("resume", child.id, "--worktree")

        child_root = Path(result["worktree"]["path"])
        self.assertEqual(gw.head_sha(child_root), head)
        _, worktrees = gw.worktree_inventory(self.root)
        self.assertEqual(worktrees, {self.root: parent_branch, child_root: child_branch})

    def test_begin_worktree_reuses_family_evidence_and_budget(self):
        """Moving a free branch preserves acceptance, provenance and the user's review ceiling."""
        self.dispatch("begin", "7")
        head = self.commit(self.root, "work.txt", "task work\n")
        self.validate(self.parent, self.root)
        self.dispatch("approve", "7", "--reason", "user accepted this head")
        self.dispatch("review-budget", "7", "--limit", "3", "--reason", "user decision")
        evidence_file = workflow.evidence_path(self.root, self.parent)
        budget_file = workflow.review_budget_path(self.root, BINDING, self.parent)
        evidence_before, budget_before = evidence_file.read_bytes(), budget_file.read_bytes()
        saved = workflow.read_evidence(self.root, self.parent)
        gw.git(self.root, "switch", "main")
        self.config.workflow.worktrees = True

        result = self.dispatch("begin", "7", "--worktree", "--resume")
        target = Path(result["worktree"]["path"])
        self.assertEqual(gw.current_branch(self.root), "main")
        self.assertEqual(gw.head_sha(target), head)
        self.assertEqual(workflow.read_evidence(target, self.parent), saved)
        self.assertEqual(workflow.evidence_path(target, self.parent), evidence_file)
        self.assertEqual(workflow.review_budget_path(target, BINDING, self.parent), budget_file)
        self.assertEqual((evidence_file.read_bytes(), budget_file.read_bytes()), (evidence_before, budget_before))
        budget = self.dispatch("review-budget", "7", "--reason", "continue")["review_budget"]
        self.assertEqual((budget["limit"], budget["limit_reason"]), (3, "user decision"))

        gw.git(target, "commit", "--allow-empty", "-m", "change the accepted head")
        self.validate(self.parent, target)
        current = workflow.read_evidence(target, self.parent)
        self.assertNotIn("human_acceptance", current)
        self.assertEqual(current["branch_root"], self.parent.id)
        self.assertEqual(workflow.read_evidence(self.root, self.parent), current)

    def test_old_checkout_records_are_ignored_and_left_untouched(self):
        """Upgrading requires fresh validation and leaves the checkout-keyed files in place."""
        checkout_key = workflow_state.repository_key(self.root)
        old_paths = {
            self.state / "evidence" / checkout_key / workflow.evidence_path(self.root, self.parent).name:
                (migrations.WORKFLOW_EVIDENCE, {"validation": {"exit": 0}}),
            self.state / "review-budgets" / checkout_key / workflow.review_budget_path(self.root, BINDING, self.parent).name:
                (migrations.REVIEW_BUDGET, {"used": 2, "ceiling": 2, "ceiling_reason": "old ceiling"}),
        }
        for path, (schema, value) in old_paths.items():
            migrations.write(path, value, schema)
        original = {path: path.read_bytes() for path in old_paths}

        target = Path(self.begin()["worktree"]["path"])
        self.assertNotIn("validation", workflow.read_evidence(target, self.parent))
        self.assertEqual(workflow.read_review_state(target, BINDING, self.parent), {"used": 0})
        self.validate(self.parent, target)
        self.dispatch("review-budget", "7", "--limit", "4", "--reason", "fresh decision")
        self.assertEqual({path: path.read_bytes() for path in old_paths}, original)

    def test_child_worktree_sees_the_implicit_parents_family_evidence(self):
        """A parent worktree sees the provenance previously recorded from main."""
        self.dispatch("begin", "7")
        self.validate(self.parent, self.root)
        saved = workflow.read_evidence(self.root, self.parent)
        gw.git(self.root, "switch", "main")
        self.child()

        self.begin("8")

        target = self.root / ".agent-box/worktrees/7-parent"
        self.assertEqual(workflow.read_evidence(target, self.parent), saved)
        self.assertEqual(workflow.read_evidence(self.root, self.parent), saved)
        self.assertEqual(gw.current_branch(self.root), "main")

    def test_before_sync_command_from_begin_can_resolve_the_task_checkout(self):
        """A scheduled command can be used verbatim from the caller's checkout."""
        self.config.workflow.sync.policy = "always"
        request = {"status": "REQUIRED", "command": "agent-box workflow sync 7 --event before"}
        with patch("agent_box.plan_sync.schedule", return_value=request):
            result = self.begin()
        self.assertEqual(result["plan_sync"]["command"], "agent-box workflow sync 7 --event before")

    def test_resume_worktree_reuses_the_family_budget_without_evidence(self):
        """The user's review ceiling survives resume even when no evidence file exists."""
        self.dispatch("begin", "7")
        self.dispatch("review-budget", "7", "--limit", "0", "--reason", "user stopped review")
        workflow.evidence_path(self.root, self.parent).unlink()
        gw.git(self.root, "switch", "main")
        self.config.workflow.worktrees = True

        result = self.dispatch("resume", "7", "--worktree")

        target = Path(result["worktree"]["path"])
        self.assertEqual(workflow.read_review_budget(target, BINDING, self.parent, 3)["limit"], 0)
        self.assertEqual(workflow.read_review_budget(self.root, BINDING, self.parent, 3)["limit"], 0)

    def test_scouts_ignore_ambiguous_task_refs_without_a_managed_checkout(self):
        """Checkout routing leaves unrelated ambiguity alone when no managed checkout matches."""
        gw.git(self.root, "branch", "ab/7-old")
        gw.git(self.root, "branch", "ab/7-new")
        self.assertEqual(workflow.task_checkout(self.root, self.parent), self.root)

    def test_several_managed_checkouts_for_one_task_require_reconciliation(self):
        """Routing refuses to guess which task branch to use when both have worktrees."""
        self.begin()
        other = self.root / ".agent-box/worktrees/7-other"
        gw.git(self.root, "worktree", "add", "-b", "ab/7-other", other, "main")
        with self.assertRaisesRegex(AgentBoxError, "Several local branches claim task 7"):
            self.dispatch("review-budget", "7", "--reason", "user decision")

    def test_inspect_from_main_qualifies_the_plan_sync_command(self):
        """Run from main, a manual sync would read main's head instead of the task revision."""
        target = Path(self.begin()["worktree"]["path"])
        result = self.dispatch("inspect", "7")
        self.assertEqual(result["plan_sync"]["command"], f"cd {shlex.quote(str(target))} && agent-box workflow sync 7")

    def test_occupied_branch_in_main_is_preserved(self):
        """Opting in cannot displace the user's current task checkout or claim the task."""
        gw.git(self.root, "switch", "-c", "ab/7-parent")
        with self.assertRaisesRegex(AgentBoxError, "occupied by a user-owned worktree.*without --worktree"):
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

    def test_child_begin_refuses_a_user_checkout_holding_the_child_branch(self):
        """Keeping a user-owned parent in place cannot grant ownership of the child checkout."""
        self.dispatch("begin", self.parent.id)
        child = self.child()
        checkout = self.directory / "user child"
        child_branch = gw.branch_name(child)
        gw.git(self.root, "worktree", "add", "-b", child_branch, checkout, "HEAD")
        (checkout / "draft").write_text("user work")

        with self.assertRaisesRegex(AgentBoxError, "occupied by a user-owned worktree"):
            self.begin(child.id)

        self.assertEqual(child.state, "Ready")
        self.assertEqual(gw.current_branch(checkout), child_branch)
        self.assertEqual((checkout / "draft").read_text(), "user work")
        self.assertFalse((self.root / ".agent-box/worktrees").exists())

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

    def test_implicit_parent_and_child_use_separate_checkouts_and_task_evidence(self):
        """Starting a child can provision its parent and keeps each task's own branch provenance."""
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
        for checkout, task in ((parent_root, self.parent), (child_root, child)):
            self.assertEqual(workflow.evidence_path(self.root, task), workflow.evidence_path(checkout, task))
        self.assertEqual(gw.current_branch(self.root), "main")

    def test_child_begin_locks_a_missing_parent_before_creation_or_recovery(self):
        """A child must not create a parent branch or remove a registration under another writer."""
        child = self.child()
        parent = self.root / ".agent-box/worktrees/7-parent"
        key = workflow_state.managed_checkout_key(parent, git_dir(self.root, common=True))
        with workflow_state.lock(parent, "work", managed_key=key), self.assertRaises(workflow_state.BusyWorkflowLock):
            self.begin(child.id)
        self.assertEqual(self.parent.state, "Ready")
        self.assertIsNone(gw.task_branch(self.root, self.parent))

        self.begin()
        with workflow_state.lock(parent, "work"):
            shutil.rmtree(parent)
            with self.assertRaises(workflow_state.BusyWorkflowLock):
                self.begin(child.id)
        self.assertFalse(parent.exists())
        self.assertIn(parent, gw.worktree_inventory(self.root)[1])
        self.assertEqual(child.state, "Ready")

    def test_child_forks_from_the_managed_parent_tip_while_a_worker_edits_it(self):
        """A parent's worker can keep editing while the child starts from committed files alone."""
        parent = Path(self.begin()["worktree"]["path"])
        tip = self.commit(parent, "shared.txt", "committed")
        child = self.child()
        with workflow_state.lock(parent, "work", handoff=True, operation="delegate worker", work_task=self.parent.id):
            (parent / "shared.txt").write_text("staged")
            gw.git(parent, "add", "shared.txt")
            (parent / "shared.txt").write_text("unstaged")
            result = self.begin(child.id, cwd=parent)

        child_root = Path(result["worktree"]["path"])
        self.assertEqual(gw.head_sha(child_root), tip)
        self.assertNotEqual(gw.head_sha(self.root), tip)
        self.assertEqual(workflow.read_evidence(child_root, child)["child_start"]["head"], tip)
        self.assertEqual((child_root / "shared.txt").read_text(), "committed")
        self.assertEqual(gw.current_branch(parent), "ab/7-parent")
        self.assertEqual(gw.git(parent, "show", ":shared.txt"), "staged")
        self.assertEqual((parent / "shared.txt").read_text(), "unstaged")

    def test_parallel_siblings_integrate_disjoint_edits_to_one_file_after_fresh_acceptance(self):
        """Eligible siblings can share a file, and the second finish needs acceptance over the advanced parent."""
        self.config.workflow.merge_mode = "local"
        self.use_managed_reviewer(lambda *args, **kwargs: answer())
        template = "top\n" + "\n".join(f"context {i}" for i in range(12)) + "\nbottom\n"
        main_head = self.commit(self.root, "shared.txt", template)
        first = self.child()
        first_root = Path(self.begin(first.id)["worktree"]["path"])
        sibling = self.child("9", "Sibling")
        sibling_root = Path(self.begin(sibling.id, cwd=first_root)["worktree"]["path"])
        self.assertNotEqual(first_root, sibling_root)
        self.assertEqual((first.state, sibling.state), ("In progress", "In progress"))
        parent_branch = gw.branch_name(self.parent)
        parent_root, ownership = gw.task_worktree(parent_branch, *gw.worktree_inventory(first_root))
        self.assertEqual(ownership, "managed")
        self.assertEqual(gw.head_sha(parent_root), main_head)

        first_head = self.commit(first_root, "shared.txt", template.replace("top\n", "first\n"))
        sibling_head = self.commit(sibling_root, "shared.txt", template.replace("bottom\n", "second\n"))
        for task, cwd in ((first, first_root), (sibling, sibling_root)):
            self.validate(task, cwd)
            self.assertEqual(self.dispatch("review", task.id, "--managed", cwd=cwd)["verdict"], "PASS")
        with workflow_state.target_lock(first_root, parent_branch, first.id, "finish"):
            with self.assertRaisesRegex(AgentBoxError, r"target refs/heads/ab/7-parent.*task 8 \(finish\)"):
                self.dispatch("finish", sibling.id, cwd=sibling_root)

        self.assertEqual(self.dispatch("finish", first.id, cwd=first_root)["integrated_head"], first_head)
        self.assertEqual(gw.head_sha(parent_root), first_head)
        with self.assertRaisesRegex(
            AgentBoxError, r"have diverged.*Run agent-box workflow validate 9 -- \S+python3 -c pass\. It merges ab/7-parent first",
        ) as moved:
            self.dispatch("finish", sibling.id, cwd=sibling_root)
        self.assertIn(str(parent_root), str(moved.exception))
        self.assertEqual(sibling.state, "In progress")
        self.assertEqual(gw.head_sha(sibling_root), sibling_head)

        self.validate(sibling, sibling_root)
        self.assertTrue(gw._is_ancestor(sibling_root, first_head, gw.head_sha(sibling_root)))
        with self.assertRaisesRegex(AgentBoxError, "fresh independent PASS"):
            self.dispatch("finish", sibling.id, cwd=sibling_root)
        review = self.dispatch("review", sibling.id, "--managed", cwd=sibling_root)
        self.assertEqual(review["verdict"], "PASS")
        self.assertEqual(review["focused"]["kind"], "overlap")
        self.assertEqual(review["focused"]["overlap"], ["shared.txt"])
        self.assertEqual(self.dispatch("finish", sibling.id, cwd=sibling_root)["state"], "Done")
        self.assertEqual((parent_root / "shared.txt").read_text(),
                         template.replace("top\n", "first\n").replace("bottom\n", "second\n"))
        self.assertEqual(gw.head_sha(parent_root), gw.head_sha(sibling_root))
        for checkout, branch in ((self.root, "main"), (parent_root, parent_branch),
                                 (first_root, gw.branch_name(first)), (sibling_root, gw.branch_name(sibling))):
            self.assertEqual(gw.current_branch(checkout), branch)
            self.assertFalse(gw.worktree_changes(checkout))

    def test_rebased_sibling_needs_new_validation_but_keeps_its_independent_review(self):
        """The sibling's tree can be proven from its own round while the parent stays checked out."""
        self.config.workflow.merge_mode = "local"
        self.use_managed_reviewer(lambda *args, **kwargs: answer())
        first, second = self.child(), self.child("9", "Sibling")
        left = Path(self.begin(first.id)["worktree"]["path"])
        right = Path(self.begin(second.id)["worktree"]["path"])
        for task, root in ((first, left), (second, right)):
            self.commit(root, f"{task.id}.py", "independent work")
            self.validate(task, root)
            result = self.dispatch("review", task.id, "--managed", cwd=root)
        self.dispatch("finish", first.id, cwd=left)
        gw.git(right, "rebase", gw.branch_name(self.parent))
        inspected = self.dispatch("inspect", second.id, cwd=right)
        self.assertEqual(inspected["review"]["carried"]["round"], result["round"])
        self.assertNotIn("review", inspected["next_step"])
        with self.assertRaisesRegex(AgentBoxError, "validation"):
            self.dispatch("finish", second.id, cwd=right)
        self.validate(second, right)
        self.assertEqual(self.dispatch("finish", second.id, cwd=right)["state"], "Done")

    def test_plain_sibling_begins_and_finishes_with_the_parent_checked_out_elsewhere(self):
        """Plain begin can use the parent ref without taking its checkout or creating a worktree."""
        first = self.child()
        second = self.child("9", "Second child")
        first_root = Path(self.begin(first.id)["worktree"]["path"])
        parent_branch = gw.branch_name(self.parent)
        parent_root, _ = gw.task_worktree(parent_branch, *gw.worktree_inventory(self.root))
        initial = gw.head_sha(parent_root)

        first_head = self.commit(first_root, "first.txt", "first work")
        self.validate(first, first_root)
        self.assertEqual(self.dispatch("finish", first.id)["integrated_head"], first_head)
        self.assertEqual(gw.head_sha(parent_root), first_head)
        self.assertNotEqual(initial, first_head)
        self.assertEqual(gw.current_branch(self.root), "main")
        self.config.workflow.worktrees = False

        begun = self.dispatch("begin", second.id)
        self.assertEqual(begun["branch"], gw.branch_name(second))
        self.assertEqual(begun["branch_start"]["commit"], first_head)
        self.assertIsNone(begun["parent_branch_start"])
        self.assertEqual(gw.current_branch(parent_root), parent_branch)
        second_head = self.commit(self.root, "second.txt", "second work")
        self.validate(second, self.root)

        self.config.workflow.cleanup_local_branches = True
        finished = self.dispatch("finish", second.id)
        self.assertEqual(finished["integrated_head"], second_head)
        # The parent branch is held elsewhere, so a switch to it cannot release this branch.
        self.assertIn("switch that checkout to another branch", finished["cleanup"]["local"]["reason"])
        self.assertEqual(gw.current_branch(self.root), gw.branch_name(second))
        self.assertEqual(gw.current_branch(parent_root), parent_branch)
        self.assertEqual(gw.head_sha(parent_root), second_head)
        self.assertEqual((parent_root / "first.txt").read_text(), "first work")
        self.assertEqual((parent_root / "second.txt").read_text(), "second work")

    def test_moved_parent_makes_an_in_flight_sibling_review_stale(self):
        """A PASS delivered after its parent advances cannot accept the old sibling scope."""
        self.config.workflow.merge_mode = "local"
        first, sibling = self.child(), self.child("9", "Sibling")
        first_root = Path(self.begin(first.id)["worktree"]["path"])
        sibling_root = Path(self.begin(sibling.id)["worktree"]["path"])
        self.commit(first_root, "first.txt", "first\n")
        self.commit(sibling_root, "second.txt", "second\n")
        self.validate(first, first_root)
        self.validate(sibling, sibling_root)

        def reviewer(*args, **kwargs):
            if args[2] == sibling_root:
                self.assertEqual(self.dispatch("finish", first.id, cwd=first_root)["state"], "Done")
            return answer()

        self.use_managed_reviewer(reviewer)
        self.dispatch("review", first.id, "--managed", cwd=first_root)
        result = self.dispatch("review", sibling.id, "--managed", cwd=sibling_root)
        self.assertEqual(result["reconciliation"]["status"], "stale")
        self.assertNotIn("review", workflow.read_evidence(sibling_root, sibling))
        with self.assertRaisesRegex(AgentBoxError, "have diverged"):
            self.dispatch("finish", sibling.id, cwd=sibling_root)
        self.assertEqual(sibling.state, "In progress")

    def test_unresolved_sibling_conflict_leaves_another_parent_free_to_integrate(self):
        """A real merge conflict stays in the sibling checkout while a different target can advance."""
        self.commit(self.root, "shared.txt", "original\n")
        first, sibling = self.child(), self.child("9", "Sibling")
        first_root = Path(self.begin(first.id)["worktree"]["path"])
        sibling_root = Path(self.begin(sibling.id)["worktree"]["path"])
        first_head = self.commit(first_root, "shared.txt", "first\n")
        sibling_head = self.commit(sibling_root, "shared.txt", "sibling\n")
        self.validate(first, first_root)
        self.validate(sibling, sibling_root)
        self.dispatch("finish", first.id, cwd=first_root)
        parent_branch = gw.branch_name(self.parent)
        with self.assertRaisesRegex(AgentBoxError, r"have diverged.*Conflicting paths:.*ab-work step 2"):
            self.dispatch("finish", sibling.id, cwd=sibling_root)
        with self.assertRaisesRegex(AgentBoxError, "Conflicting paths:"):
            self.dispatch("validate", sibling.id, "--", "true")
        self.assertEqual(gw.head_sha(sibling_root), sibling_head)
        gw.require_clean(sibling_root)
        sibling_branch = gw.branch_name(sibling)
        ordinary = gw.base_change(sibling_root, sibling_branch, parent_branch, sibling_head, first_head, sibling.id)
        self.assertIn(f"From a clean {sibling_branch}, merge {parent_branch} and handle conflicts via ab-work step 2",
                      ordinary["message"])
        with self.assertRaises(AgentBoxError):
            gw.git(sibling_root, "merge", "--no-edit", parent_branch)
        conflict = (sibling_root / "shared.txt").read_text()
        self.assertIn("<<<<<<< HEAD", conflict)
        self.assertTrue(gw.git(sibling_root, "ls-files", "--unmerged"))

        other = Task("10", "1", "Other parent", state="Ready")
        self.tasks[other.id] = other
        child = self.child("11", "Other child", parent=other)
        child_root = Path(self.begin(child.id, cwd=sibling_root)["worktree"]["path"])
        other_head = self.commit(child_root, "other.txt", "other work\n")
        self.validate(child, child_root)
        self.assertEqual(self.dispatch("finish", child.id, cwd=child_root)["state"], "Done")
        self.assertEqual(gw.local_branch_head(self.root, gw.branch_name(other)), other_head)
        self.assertEqual(gw.local_branch_head(self.root, parent_branch), first_head)
        self.assertEqual((sibling_root / "shared.txt").read_text(), conflict)
        self.assertEqual(sibling.state, "In progress")

        resolved_head = self.commit(sibling_root, "shared.txt", "first and sibling\n")
        self.validate(sibling, sibling_root)
        self.assertEqual(self.dispatch("finish", sibling.id, cwd=sibling_root)["state"], "Done")
        self.assertEqual(gw.local_branch_head(self.root, parent_branch), resolved_head)

    def test_begin_child_keeps_the_parent_in_main_and_finish_fast_forwards_it(self):
        """A parent started in main retains its checkout and receives the accepted files in place."""
        parent_branch = self.dispatch("begin", self.parent.id)["branch"]
        parent_head = self.commit(self.root, "parent.txt", "parent work\n")
        parent_evidence = workflow.read_evidence(self.root, self.parent)
        child = self.child()

        result = self.begin(child.id)

        child_root = Path(result["worktree"]["path"])
        child_branch = gw.branch_name(child)
        _, worktrees = gw.worktree_inventory(self.root)
        self.assertEqual(worktrees, {self.root: parent_branch, child_root: child_branch})
        self.assertIsNone(result["parent_branch_start"])
        self.assertEqual(result["branch_start"]["commit"], parent_head)
        self.assertEqual(gw.head_sha(self.root), parent_head)
        self.assertFalse(gw.worktree_changes(self.root))
        self.assertEqual(workflow.read_evidence(self.root, self.parent), parent_evidence)
        inspected = self.dispatch("inspect", child.id)
        self.assertEqual(inspected["worktree"], result["worktree"])
        self.assertEqual(inspected["integration_target"], parent_branch)
        parent_status = self.dispatch("inspect", self.parent.id, cwd=child_root)["worktree"]
        self.assertEqual((parent_status["path"], parent_status["ownership"]), (str(self.root), "user-owned"))

        head = self.commit(child_root, "accepted.txt", "accepted\n")
        self.validate(child, child_root)
        note = self.root / "user-notes.txt"
        note.write_text("private notes\n")

        self.assertEqual(self.dispatch("finish", child.id, cwd=child_root)["state"], "Done")
        self.assertEqual(gw.current_branch(self.root), parent_branch)
        self.assertEqual(gw.head_sha(self.root), head)
        self.assertEqual((self.root / "accepted.txt").read_text(), "accepted\n")
        self.assertEqual(note.read_text(), "private notes\n")
        self.assertEqual(gw.worktree_changes(self.root), ["?? user-notes.txt"])
        self.assertEqual(gw.current_branch(child_root), gw.branch_name(child))

    def test_finish_preserves_a_dirty_user_checkout_and_names_it_for_retry(self):
        """Uncommitted user work stops integration even when Git could fast-forward unrelated files."""
        initial = self.commit(self.root, "kept.txt", "committed\n")
        parent_branch = self.dispatch("begin", self.parent.id)["branch"]
        (self.root / "kept.txt").write_text("user edit\n")
        child = self.child()
        child_root = Path(self.begin(child.id)["worktree"]["path"])
        self.assertEqual((child_root / "kept.txt").read_text(), "committed\n")
        child_head = self.commit(child_root, "accepted.txt", "accepted\n")
        self.validate(child, child_root)

        for staged in (False, True):
            with self.subTest(staged=staged):
                if staged:
                    gw.git(self.root, "add", "kept.txt")
                with self.assertRaisesRegex(AgentBoxError, "Cannot fast-forward.*clean working tree.*retry") as blocked:
                    self.dispatch("finish", child.id, cwd=child_root)
                self.assertIn(str(self.root), str(blocked.exception))
        self.assertEqual(gw.worktree_changes(self.root), ["M  kept.txt"])
        self.assertEqual(gw.current_branch(self.root), parent_branch)
        self.assertEqual(gw.head_sha(self.root), initial)
        self.assertEqual((self.root / "kept.txt").read_text(), "user edit\n")
        self.assertFalse((self.root / "accepted.txt").exists())
        self.assertEqual(child.state, "In progress")
        self.assertEqual(gw.current_branch(child_root), gw.branch_name(child))
        self.assertEqual(gw.head_sha(child_root), child_head)

    def test_finish_preserves_the_parent_ref_during_a_detached_rebase(self):
        """The parent still owns its branch while its checkout resolves rebase conflicts."""
        parent_root = Path(self.begin()["worktree"]["path"])
        parent_branch = gw.branch_name(self.parent)
        parent_head = self.commit(parent_root, "conflict.txt", "parent work\n")
        onto = self.commit(self.root, "conflict.txt", "different base work\n")
        child = self.child()
        child_root = Path(self.begin(child.id)["worktree"]["path"])
        child_head = self.commit(child_root, "child.txt", "accepted child work\n")
        self.validate(child, child_root)

        with self.assertRaises(AgentBoxError):
            gw.git(parent_root, "rebase", "--apply", onto)
        self.assertIsNone(gw.current_branch(parent_root))
        self.assertTrue((git_dir(parent_root) / "rebase-apply" / "head-name").is_file())
        with self.assertRaisesRegex(AgentBoxError, "rebase in progress.*Finish the Git operation"):
            self.dispatch("finish", child.id)
        self.assertEqual(gw.local_branch_head(self.root, parent_branch), parent_head)
        self.assertEqual(gw.head_sha(child_root), child_head)
        self.assertEqual(child.state, "In progress")

        gw.git(parent_root, "rebase", "--abort")
        self.assertEqual(self.dispatch("finish", child.id)["integrated_head"], child_head)
        self.assertEqual(gw.head_sha(parent_root), child_head)

    def test_finish_names_resume_for_a_missing_managed_parent_checkout(self):
        """The child cannot advance the parent until its registered checkout is restored."""
        child = self.child()
        target = Path(self.begin(child.id)["worktree"]["path"])
        self.commit(target, "change", "child work")
        self.validate(child, target)
        parent = Path(self.dispatch("inspect", "7")["worktree"]["path"])
        shutil.rmtree(parent)
        with self.assertRaisesRegex(AgentBoxError, "workflow resume 7"):
            self.dispatch("finish", child.id)
        self.assertEqual(child.state, "In progress")
        self.dispatch("resume", "7")
        self.assertEqual(self.dispatch("finish", child.id)["state"], "Done")

    def test_finish_names_an_unreachable_parent_checkout_for_retry(self):
        """A registered parent whose files are unavailable must keep its original ref until the checkout is reachable."""
        parent_root = self.directory / "user parent"
        gw.git(self.root, "worktree", "add", "--detach", parent_root, "main")
        started = self.dispatch("begin", self.parent.id, cwd=parent_root)
        parent_branch, parent_head = started["branch"], started["task_branch_head"]
        child = self.child()
        child_root = Path(self.begin(child.id)["worktree"]["path"])
        head = self.commit(child_root, "accepted.txt", "accepted\n")
        self.validate(child, child_root)

        hidden = parent_root.rename(self.directory / "hidden parent")
        self.assertEqual(gw.task_worktree(parent_branch, *gw.worktree_inventory(child_root)),
                         (parent_root, "user-owned"))
        with self.assertRaisesRegex(AgentBoxError, "Retry from the host or a session that can access") as blocked:
            self.dispatch("finish", child.id, cwd=child_root)
        self.assertIn(str(parent_root), str(blocked.exception))
        self.assertEqual(gw.local_branch_head(child_root, parent_branch), parent_head)
        self.assertEqual(child.state, "In progress")

        hidden.rename(parent_root)
        self.assertEqual(self.dispatch("finish", child.id, cwd=child_root)["integrated_head"], head)
        self.assertEqual(gw.head_sha(parent_root), head)

    def test_finish_advances_an_unoccupied_parent_ref_without_switching(self):
        """The parent can receive accepted work by a guarded ref update when it has no checkout."""
        child = self.child()
        child_root = Path(self.begin(child.id)["worktree"]["path"])
        parent_branch = gw.branch_name(self.parent)
        parent_root, _ = gw.task_worktree(parent_branch, *gw.worktree_inventory(self.root))
        gw.git(self.root, "worktree", "remove", parent_root)
        head = self.commit(child_root, "accepted.txt", "accepted\n")
        self.validate(child, child_root)
        # Existing task worktrees stay usable after the opt-in for new checkouts is turned off.
        self.config.workflow.worktrees = False

        self.assertEqual(self.dispatch("finish", child.id, cwd=child_root)["integrated_head"], head)
        self.assertEqual(gw.local_branch_head(self.root, parent_branch), head)
        self.assertEqual(gw.current_branch(self.root), "main")
        self.assertEqual(gw.current_branch(child_root), gw.branch_name(child))
        self.assertIsNone(gw.task_worktree(parent_branch, *gw.worktree_inventory(self.root))[0])

    def test_interrupted_github_child_finish_reuses_integration_and_publication(self):
        """An outage at Done preserves staged acceptance and resumes after the confirmed parent push."""
        self._check_interrupted_github_child_finish(managed_child=True)

    def test_plain_github_child_finishes_with_parent_in_another_worktree(self):
        """A child started plainly publishes the verified parent tip and retries without switching."""
        self._check_interrupted_github_child_finish(managed_child=False)

    def _check_interrupted_github_child_finish(self, *, managed_child):
        self.config.workflow.merge_mode = "github"
        self.config.credentials.github.token = True
        settings = self.config.workflow.review
        settings.policy = "always"
        settings.final_review = True
        settings.final_reviewer = candidate("claude", "m", "high")
        settings.models = [settings.final_reviewer]
        child = self.child()
        if managed_child:
            child_root = Path(self.begin(child.id)["worktree"]["path"])
        else:
            self.begin()
            self.dispatch("begin", child.id)
            child_root = self.root
        parent_branch = gw.branch_name(self.parent)
        parent_root, ownership = gw.task_worktree(parent_branch, *gw.worktree_inventory(child_root))
        self.assertEqual(ownership, "managed")
        head = self.commit(child_root, "accepted.txt", "accepted\n")
        self.validate(child, child_root)
        self.dispatch("approve", child.id, "--reason", "Reviewed this implementation", cwd=child_root)

        self.adapter.set_state.side_effect = AgentBoxError("tracker unavailable")
        with (
            patch.object(gw, "github_origin", return_value="owner/repository"),
            patch.object(gw, "fast_forward_worktree", wraps=gw.fast_forward_worktree) as integrate,
            patch.object(gw, "git", wraps=gw.git) as git,
        ):
            with self.assertRaisesRegex(AgentBoxError, "tracker unavailable"):
                self.dispatch("finish", child.id, cwd=child_root)
            self.assertEqual(child.state, "In progress")
            self.assertEqual(gw.head_sha(parent_root), head)
            self.assertEqual(gw.remote_branch_head(child_root, parent_branch), head)
            self.adapter.set_state.reset_mock()
            self.adapter.set_state.side_effect = lambda task, state: self.update(task, {"state": state})
            result = self.dispatch("finish", child.id, cwd=child_root)

            integrate.assert_called_once()
            self.assertEqual(sum("push" in call.args[1:] for call in git.call_args_list), 1)
        self.adapter.set_state.assert_called_once_with(child, "Done")
        self.assertEqual((result["state"], result["integrated_head"]), ("Done", head))
        self.assertEqual(result["push"], {"branch": parent_branch, "head": head, "pushed": False})
        self.assertEqual(gw.current_branch(child_root), gw.branch_name(child))
        self.assertEqual(gw.current_branch(parent_root), parent_branch)
        if managed_child:
            self.assertEqual(gw.current_branch(self.root), "main")

    def test_native_delegates_receive_the_managed_checkout_in_the_handoff_and_assignment(self):
        """A native child that starts in the coordinator's workspace can locate the task files."""
        target = Path(self.begin()["worktree"]["path"])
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
                                           cwd=self.root)
                    self.assertEqual(result["launch"], "native")
                    self.assertEqual(result["checkout"], str(target))
                    assignment = Path(result["input"]["path"]).with_name("source.txt").read_text(encoding="utf-8")
                    self.assertIn(f"{instruction} `{target}`.", assignment)

    def test_native_review_from_main_names_the_task_checkout_in_the_assignment(self):
        """The reviewer's session may inherit a different working directory from the coordinator."""
        target = Path(self.begin()["worktree"]["path"])
        self.commit(target, "task-only.txt", "task implementation")
        self.config._session_container = False
        self.config.workflow.review.policy = "always"
        self.config.workflow.review.models = [candidate("codex", "task-model", "high")]
        patch_agent_homes(self, self.directory)
        install_profiles(self.config)
        with routing_session("codex"), patch.object(text_delivery, "WORKFLOW_TEXTS", self.state / "texts"):
            result = self.dispatch("review", "7", "--native", cwd=self.root)
        assignment = Path(result["input"]["path"]).with_name("source.txt").read_text(encoding="utf-8")
        self.assertIn(f"Read the task checkout at `{target}`.", assignment)

    def test_delegates_from_main_launch_and_archive_in_the_managed_checkout(self):
        """Both managed roles use the task checkout instead of the coordinator's files and storage."""
        target = Path(self.begin()["worktree"]["path"])
        self.config.workflow.worktrees = False
        brief = self.directory / "brief.md"
        brief.write_text("Inspect the project files.")
        route = candidate("codex", "task-model", "high")
        for role in ("worker", "scout"):
            self.config.workflow.role(role).models = [route]
        reply = {"report": "Delegated work", "route": route, "failures": [], "diagnostics": {"usage": None}}
        with (
            patch.object(provider_runner, "WORKFLOW_STATE", self.state),
            patch.object(workflow, "candidates", return_value={**route, "fallbacks": []}),
            patch.object(workflow, "execute", return_value=reply) as execute,
        ):
            for role in ("worker", "scout"):
                with self.subTest(role=role):
                    result = self.dispatch("delegate", "7", "--role", role, "--managed", "--brief", str(brief))
                    self.assertEqual(result["checkout"], str(target))
                    self.assertEqual(execute.call_args.args[3], target)
                    archive = Path(result["response_path"])
                    storage = self.state / workflow_state.checkout_directory(workflow_state.managed_storage_key(target))
                    self.assertEqual(archive.parent, storage / "delegate-responses")
                    self.assertEqual(archive.read_text(), "Delegated work")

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

    def test_exploratory_checkout_cannot_replace_plain_task_acceptance(self):
        """Validation and review must use the occupied task branch even without managed worktrees."""
        self.dispatch("begin", "7")
        head = self.commit(self.root, "task.txt", "accepted work\n")
        marker = self.directory / "validation-cwd"
        validate = ("validate", "7", "--", sys.executable, "-c",
                    "import os, pathlib, sys; pathlib.Path(sys.argv[1]).write_text(os.getcwd())", str(marker))
        self.dispatch(*validate)
        marker.unlink()
        self.dispatch("review", "7")
        self.dispatch("approve", "7", "--reason", "User accepted this head")
        accepted = workflow.read_evidence(self.root, self.parent)
        other = self.directory / "exploration"
        gw.git(self.root, "worktree", "add", "-b", "explore", other, "main")
        self.assertNotEqual(gw.head_sha(other), head)

        for command in (validate, ("review", "7")):
            with self.subTest(command=command):
                result = self.dispatch(*command, cwd=other)
                self.assertEqual(workflow.read_evidence(other, self.parent), accepted)
                self.assertEqual((result["checkout"], result["head"]), (str(self.root), head))
        self.assertEqual(marker.read_text(), str(self.root))
        self.assertEqual(gw.current_branch(other), "explore")

    def test_printed_reconcile_command_from_main_follows_the_user_task_checkout(self):
        """A dirty user checkout must not force another review after the caller clears it."""
        self.dispatch("begin", "7")
        gw.git(self.root, "switch", "main")
        target = self.directory / "user-checkout"
        gw.git(self.root, "worktree", "add", str(target), "ab/7-parent")
        self.commit(target, "task.txt", "reviewed")
        draft = target / "draft"

        def reviewer(*args, **kwargs):
            draft.touch()
            return answer()

        self.use_managed_reviewer(reviewer)
        saved = self.dispatch("review", "7", "--managed")
        self.assertEqual(saved["reconciliation"]["status"], "blocked")
        draft.unlink()
        applied = self.dispatch(*shlex.split(saved["next_step"])[2:])
        self.assertEqual(applied["reconciliation"]["status"], "applied")
        self.assertEqual(applied["checkout"], str(target))
        self.assertEqual(applied["review_budget"]["used"], 1)

    def test_occupied_task_branch_names_the_checkout_holding_it(self):
        """Git refuses to switch to a branch checked out elsewhere, so the hint must point there instead."""
        self.dispatch("begin", "7")
        gw.git(self.root, "switch", "main")
        holder = self.directory / "user-checkout"
        gw.git(self.root, "worktree", "add", str(holder), "ab/7-parent")
        hint = self.dispatch("inspect", "7")["next_step"]
        self.assertIn(str(holder), hint)
        self.assertNotIn("git switch", hint)

    def test_untracked_draft_does_not_hold_back_a_start(self):
        """Begin carries unrelated untracked files, so inspect must not ask to move them first."""
        (self.root / "draft").write_text("keep")
        self.assertIn("workflow begin 7", self.dispatch("inspect", "7")["next_step"])
        self.commit(self.root, "tracked", "original")
        (self.root / "tracked").write_text("local change")
        self.assertIn("Commit intended changes", self.dispatch("inspect", "7")["next_step"])

    def test_inspect_from_a_busy_sibling_checkout_still_offers_begin(self):
        """Begin isolates a start made from another task's managed checkout, so its worker's edits need not move."""
        target = Path(self.begin(self.child().id)["worktree"]["path"])
        self.commit(target, "sibling.txt", "committed")
        (target / "sibling.txt").write_text("worker edit")
        other = self.child("9", "Other")
        self.assertIn("workflow begin 9", self.dispatch("inspect", other.id, cwd=target)["next_step"])
        self.config.workflow.worktrees = False
        self.assertIn("Commit intended changes", self.dispatch("inspect", other.id, cwd=target)["next_step"])

    def test_unoccupied_task_branch_names_the_switch_before_execution(self):
        """A clean unrelated checkout cannot supply evidence when the task branch is free."""
        self.dispatch("begin", "7")
        self.commit(self.root, "task.txt", "accepted work\n")
        self.validate(self.parent, self.root)
        accepted = workflow.read_evidence(self.root, self.parent)
        gw.git(self.root, "switch", "main")
        marker = self.directory / "validation-ran"
        command = (sys.executable, "-c", "import pathlib, sys; pathlib.Path(sys.argv[1]).touch()", str(marker))
        self.assertIn("git switch --no-overwrite-ignore ab/7-parent", self.dispatch("inspect", "7")["next_step"])
        for args in (("validate", "7", "--", *command), ("review", "7"), ("approve", "7", "--reason", "Accepted"),
                     ("finish", "7"), ("land", "7", "inspect"), ("pr", "7", "--title", "Work", "--body-file", "body")):
            self.config.workflow.merge_mode = "github" if args[0] == "pr" else "local"
            self.config.credentials.github.token = args[0] == "pr"
            with (self.subTest(args=args),
                  self.assertRaisesRegex(AgentBoxError, "git switch --no-overwrite-ignore ab/7-parent")):
                self.dispatch(*args)
        self.assertFalse(marker.exists())
        self.assertEqual(workflow.read_evidence(self.root, self.parent), accepted)

    def test_inspect_switch_preserves_an_ignored_file_tracked_on_the_task_branch(self):
        """Following the suggested command must not replace a user's ignored local configuration."""
        self.dispatch("begin", "7")
        self.commit(self.root, "local.cfg", "task defaults")
        gw.git(self.root, "switch", "main")
        (self.root / ".git/info/exclude").write_text("local.cfg\n")
        local = self.root / "local.cfg"
        local.write_text("user settings")

        hint = self.dispatch("inspect", "7")["next_step"]
        command = shlex.split(hint.removeprefix("Run ").partition(",")[0])
        self.assertEqual(command[:2], ["git", "switch"])
        with self.assertRaisesRegex(AgentBoxError, "local.cfg"):
            gw.git(self.root, *command[1:])
        self.assertEqual(local.read_text(), "user settings")
        self.assertEqual(gw.current_branch(self.root), "main")

    def test_free_child_branch_hints_preserve_the_managed_parent_checkout(self):
        """Switching the parent worktree to the child would break routing for both tasks."""
        child = self.child()
        parent = Path(self.begin()["worktree"]["path"])
        branch = self.dispatch("begin", child.id)["branch"]
        self.commit(self.root, "child.txt", "work")
        gw.git(self.root, "switch", "main")

        hints = [self.dispatch("inspect", child.id, cwd=parent)["next_step"]]
        for command in (("validate", child.id, "--", "true"), ("finish", child.id),
                        ("pause", child.id, "--reason", "Interrupted", "--resume-when", "Ready")):
            with self.assertRaises(AgentBoxError) as blocked:
                self.dispatch(*command, cwd=parent)
            hints.append(str(blocked.exception))
        for hint in hints:
            with self.subTest(hint=hint):
                self.assertIn("ordinary checkout", hint)
                self.assertIn(branch, hint)
                self.assertNotIn("git switch", hint)
        self.assertEqual(gw.current_branch(parent), gw.branch_name(self.parent))

        gw.git(parent, "switch", "--detach")
        hint = self.dispatch("inspect", self.parent.id, cwd=parent)["next_step"]
        self.assertIn("git switch --no-overwrite-ignore ab/7-parent", hint)

    def test_managed_worktree_excludes_family_credentials_from_reads_history_and_review(self):
        """A separate checkout must not expose a configured login or its deleted contents."""
        self.commit(self.root, "integration", "synthetic kube login\n")
        before = self.commit(self.root, "account", "synthetic provider login\n")
        sibling = self.directory / "other checkout"
        gw.git(self.root, "worktree", "add", "--detach", sibling, before)
        target = Path(self.begin()["worktree"]["path"])
        self.config.box.env.set = {"KUBECONFIG": str(self.root / "integration"),
                                   "AWS_SHARED_CREDENTIALS_FILE": str(sibling / "account")}

        role_tools.server({}, "reviewer", self.directory, target, [], config=self.config)
        scope = json.loads((self.directory / "scope.json").read_bytes())
        protected = scope["protected"]
        for name in ("integration", "account"):
            with self.subTest(entry=name, source="live"), self.assertRaises(role_tools.ScopeRejection):
                role_tools.file_tool(target, [], "inspect_path", {"path": name}, protected=protected)
            with self.subTest(entry=name, source="recorded"), self.assertRaises(role_tools.ScopeRejection):
                role_tools.history(target, {"entry": name}, scope["git"], review_head=before, protected=protected)

        gw.git(target, "rm", "integration", "account")
        head = self.commit(target, "ordinary", "public change\n")
        diff = role_tools.history(target, {"commit": head}, scope["git"], protected=protected)
        self.assertIn("+public change", diff)
        self.assertNotIn("synthetic", diff)
        reviewer = Mock(return_value=answer())
        self.use_managed_reviewer(reviewer)
        with self.assertRaisesRegex(AgentBoxError, "private integration path"):
            self.dispatch("review", "7", "--managed")
        reviewer.assert_not_called()

    def test_removed_login_in_a_nested_task_checkout_stays_private_in_main(self):
        """The managed directory prefix is not part of the login's name in Git history."""
        head = self.commit(self.root, "login", "synthetic login\n")
        target = Path(self.begin()["worktree"]["path"])
        (target / "login").unlink()
        self.config.workflow.worktrees = False
        self.config.box.env.set = {"KUBECONFIG": str(target / "login"),
                                   "CODEX_AUTH_PATH": str(self.directory / "ordinary")}
        (self.root / "ordinary").write_text("public\n")
        private = workflow.private_inputs(self.root, self.config)
        with self.assertRaises(role_tools.ScopeRejection):
            role_tools.history(self.root, {"entry": "login"}, review_head=head, protected=private)
        visible = role_tools.file_tool(self.root, [], "inspect_path", {"path": "ordinary"}, protected=private)
        self.assertIn("public", visible)

    def test_validation_review_and_budget_use_the_managed_checkout_from_main(self):
        """Validation cwd, reviewed head and budget follow the task even when new worktrees are disabled."""
        target = Path(self.begin()["worktree"]["path"])
        self.config.workflow.worktrees = False
        head = self.commit(target, "task-only.txt", "committed in the task checkout")
        with patch.object(workflow, "effective_config", return_value=self.config) as settings:
            checked = self.dispatch("validate", "7", "--", sys.executable, "-c",
                                    "from pathlib import Path; assert Path('task-only.txt').is_file()")
            settings.assert_called_once_with(project_root=target)
        self.assertEqual((checked["checkout"], checked["head"]), (str(target), head))

        reviewed = self.dispatch("review", "7")
        self.assertEqual(reviewed["checkout"], str(target))
        self.assertEqual(reviewed["review"]["verdict"], "SKIPPED")
        for checkout in (self.root, target):
            saved = workflow.read_evidence(checkout, self.parent)
            self.assertEqual(saved["review"], reviewed["review"])
            self.assertEqual(saved["validation"], checked["validation"])

        budget = self.dispatch("review-budget", "7", "--limit", "9", "--reason", "user decision")
        self.assertEqual(budget["checkout"], str(target))
        self.assertEqual(workflow.read_review_budget(target, BINDING, self.parent, 3)["limit"], 9)
        self.assertEqual(workflow.read_review_budget(self.root, BINDING, self.parent, 3)["limit"], 9)

    def test_native_result_and_reconciliation_from_main_keep_the_moved_rounds_identity(self):
        """A native round has one input and one receipt across checkouts and applies only to the reviewed scope."""
        self.dispatch("begin", "7")
        self.commit(self.root, "task-only.txt", "first task tip")
        self.config.workflow.review.policy = "always"
        self.config.workflow.review.models = [candidate("codex", "task-model", "high")]
        patch_agent_homes(self, self.directory)
        install_profiles(self.config)
        answer_path = self.directory / "answer.md"
        answer_path.write_text("Verdict: PASS\n\nReviewed the task scope.\n")
        with routing_session("codex"), patch.object(text_delivery, "WORKFLOW_TEXTS", self.state / "texts"):
            opened = self.dispatch("review", "7", "--native")
            package = workflow.review_evidence_path(self.root, "7", opened["round"])
            gw.git(self.root, "switch", "main")
            self.config.workflow.worktrees = True
            target = Path(self.dispatch("begin", "7", "--resume", "--worktree")["worktree"]["path"])
            self.assertEqual(workflow.review_evidence_path(target, "7", opened["round"]), package)
            gw.git(target, "commit", "--allow-empty", "-m", "move past the round head")

            result = self.dispatch("review", "7", "--result", str(answer_path), f"--round={opened['round']}",
                                   "--provider", "codex", "--model", "task-model", "--effort", "high")

        self.assertEqual(result["checkout"], str(target))
        self.assertEqual(result["reconciliation"]["status"], "stale")
        saved = self.dispatch("review-result", "7", f"--round={opened['round']}")
        self.assertEqual(saved["checkout"], str(target))
        self.assertEqual(saved["reconciliation"]["status"], "stale")
        self.assertNotIn("review", workflow.read_evidence(target, self.parent))
        self.assertEqual(saved["review_budget"]["used"], 1)
        self.assertEqual(saved["result_path"], result["result_path"])
        self.assertEqual(workflow.read_review_state(self.root, BINDING, self.parent),
                         workflow.read_review_state(target, BINDING, self.parent))

        self.validate(self.parent, target)
        with routing_session("codex"), patch.object(text_delivery, "WORKFLOW_TEXTS", self.state / "texts"):
            fresh = self.dispatch("review", "7", "--native")
            self.assertEqual(fresh["checkout"], str(target))
            exact = self.dispatch("review", "7", "--result", str(answer_path), f"--round={fresh['round']}",
                                  "--provider", "codex", "--model", "task-model", "--effort", "high")
        self.assertEqual((exact["checkout"], exact["reconciliation"]["status"]), (str(target), "applied"))
        for checkout in (self.root, target):
            evidence = workflow.read_evidence(checkout, self.parent)
            self.assertEqual(evidence["validation"]["exit"], 0)
            self.assertEqual(evidence["review"]["verdict"], "PASS")
            self.assertEqual(workflow.read_review_budget(checkout, BINDING, self.parent, 3)["used"], 2)

    def test_sibling_managed_reviews_keep_active_streams_over_retention_limit(self):
        """Allocation by a sibling review preserves in-flight output and still prunes expired completed captures."""
        first = Path(self.begin()["worktree"]["path"])
        self.commit(first, "first.txt", "first review")
        other = Task("9", "1", "Other parent", state="Ready")
        self.tasks[other.id] = other
        sibling = Path(self.begin(other.id)["worktree"]["path"])
        self.commit(sibling, "other.txt", "sibling review")
        finished = review_results.stream_run(self.state, self.root, "99", "finished")

        def reviewer(route, role, root, prompt, *, streams, work_fds, **kwargs):
            self.assertTrue(work_fds)
            run = streams()
            (run / "stdout").write_text("review in progress\n")
            if root == first:
                os.utime(run, (0, 0))
                os.utime(finished, (0, 0))
                overlapped = self.dispatch("review", other.id, "--managed")
                self.assertEqual((overlapped["checkout"], overlapped["verdict"]), (str(sibling), "PASS"))
                self.assertFalse(finished.exists())
                self.assertEqual((run / "stdout").read_text(), "review in progress\n")
            return answer()

        self.use_managed_reviewer(reviewer)
        with patch.object(review_results, "MAX_FILES", 2):
            result = self.dispatch("review", self.parent.id, "--managed")
        self.assertEqual((result["checkout"], result["verdict"]), (str(first), "PASS"))
        self.assertEqual((Path(result["stream_path"]) / "1" / "stdout").read_text(), "review in progress\n")

    def test_read_review_receipt_from_main_when_managed_worktree_is_missing(self):
        """The family receipt stays readable while applying it still needs the task checkout."""
        target = Path(self.begin()["worktree"]["path"])
        self.commit(target, "task-only.txt", "reviewed work")
        self.config.workflow.review.policy = "always"
        self.config.workflow.review.models = [candidate("codex", "task-model", "high")]
        patch_agent_homes(self, self.directory)
        install_profiles(self.config)
        answer_path = self.directory / "answer.md"
        answer_path.write_text("Verdict: PASS\n\nReviewed the task scope.\n")
        with routing_session("codex"), patch.object(text_delivery, "WORKFLOW_TEXTS", self.state / "texts"):
            opened = self.dispatch("review", "7", "--native")
            receipt = self.dispatch("review", "7", "--result", str(answer_path), f"--round={opened['round']}",
                                    "--provider", "codex", "--model", "task-model", "--effort", "high")

        shutil.rmtree(target)
        with patch.object(self.adapter, "get", side_effect=AssertionError("receipt lookup reads the tracker")):
            saved = self.dispatch("review-result", "7", f"--round={opened['round']}")
        self.assertEqual((saved["result_path"], saved["verdict"]), (receipt["result_path"], "PASS"))
        with self.assertRaisesRegex(AgentBoxError, r"missing.*on the host.*resume 7$"):
            self.dispatch("review-result", "7", f"--round={opened['round']}", "--reconcile")

    def test_approve_from_main_checks_the_managed_checkout_and_reports_it(self):
        """Human acceptance needs the validated task head and its checkout's work lock."""
        target = Path(self.begin()["worktree"]["path"])
        head = self.commit(target, "approved.txt", "managed task work")
        self.validate(self.parent, target)
        command = ("approve", self.parent.id, "--reason", "User accepted the task head")

        with workflow_state.lock(target, "work"), self.assertRaisesRegex(AgentBoxError, "Another local work"):
            self.dispatch(*command)
        with workflow_state.lock(self.root, "work"):
            result = self.dispatch(*command)

        self.assertEqual(result["checkout"], str(target))
        self.assertEqual(result["human_acceptance"]["head"], head)
        self.assertEqual(workflow.read_evidence(self.root, self.parent)["human_acceptance"],
                         result["human_acceptance"])
        self.assertEqual(gw.current_branch(self.root), "main")

    def test_sync_from_main_pins_the_task_commit_and_reports_the_checkout(self):
        """The native sync handoff points to the managed checkout and its committed files."""
        target = Path(self.begin()["worktree"]["path"])
        head = self.commit(target, "task-only.txt", "managed sync input")
        self.config.workflow.sync.policy = "always"
        self.config.workflow.sync.models = [candidate("codex", "task-model", "high")]
        patch_agent_homes(self, self.directory)
        install_profiles(self.config)
        with routing_session("codex"), patch.object(text_delivery, "WORKFLOW_TEXTS", self.state / "texts"):
            result = self.dispatch("sync", "7", "--native")
        self.assertEqual((result["checkout"], result["head"], result["launch"]), (str(target), head, "native"))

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
        self.assertEqual(workflow.read_evidence(self.root, self.parent)["validation"]["exit"], 0)

    def test_conflicted_rebase_keeps_the_managed_checkout_and_its_work_lock(self):
        """A detached rebase stays visible to inspection and task commands from main."""
        self.commit(self.root, "conflict.txt", "base\n")
        target = Path(self.begin()["worktree"]["path"])
        self.commit(target, "conflict.txt", "task\n")
        self.commit(self.root, "conflict.txt", "main\n")

        with workflow_state.lock(target, "work", operation="test worker"):
            with self.assertRaises(AgentBoxError):
                gw.git(target, "rebase", "main")
            self.assertIsNone(gw.current_branch(target))
            result = self.dispatch("inspect", self.parent.id)
            self.assertEqual(result["worktree"]["path"], str(target))
            entry, = result["worktrees"]
            self.assertEqual((entry["task"], entry["branch"], entry["status"]), ("7", None, "dirty"))
            self.assertEqual(entry["git_operation"], "rebase in progress")
            self.assertTrue(entry["work_locked"])
            self.assertEqual(entry["work_lock_holder"]["operation"], "test worker")

        with self.assertRaises(AgentBoxError) as blocked:
            self.validate(self.parent, self.root)
        self.assertIn(str(target), str(blocked.exception))
        self.assertIn("rebase in progress", str(blocked.exception))
        with patch("agent_box.plan_sync.run", return_value={}) as sync:
            result = self.dispatch("sync", self.parent.id)
        self.assertEqual(sync.call_args.args[0], target)
        self.assertEqual(result["checkout"], str(target))
        self.assertEqual(gw.current_branch(self.root), "main")

    def test_conflicting_worktree_path_and_branch_refuse_routing_for_both_tasks(self):
        """Neither the checkout's original task nor the new branch may claim a mismatched worktree."""
        target = Path(self.begin()["worktree"]["path"])
        gw.git(target, "switch", "-c", "ab/9-other")
        for ident in ("7", "9"):
            with self.subTest(task=ident), self.assertRaises(AgentBoxError) as blocked:
                self.dispatch("review-budget", ident, "--reason", "user decision")
            self.assertIn(f"{target} names task 7 but holds branch ab/9-other", str(blocked.exception))

    def test_pause_from_base_warns_about_worker_in_user_owned_task_checkout(self):
        """The base's lock says nothing about edits a worker can still make on the task branch."""
        branch = self.dispatch("begin", "7")["branch"]
        gw.git(self.root, "switch", "main")
        other = self.directory / "user checkout"
        gw.git(self.root, "worktree", "add", other, branch)
        command = ("pause", "7", "--reason", "Interrupted", "--resume-when", "Ready")
        with workflow_state.lock(other, "work", handoff=True, operation="delegate worker", work_task="7"):
            result = self.dispatch(*command)
        warning, = result["warnings"]
        self.assertIn(str(other), warning)
        self.assertIn("uncommitted edits", warning)
        self.assertEqual(gw.current_branch(other), branch)
        self.assertFalse(self.dispatch(*command)["warnings"])

    def test_pausing_parent_warns_about_a_worker_in_a_grandchild_checkout(self):
        """The parent checkpoint excludes uncommitted edits at every depth of the task tree."""
        grandchild = self.child("9", "Grandchild", parent=self.child())
        target = Path(self.begin(grandchild.id)["worktree"]["path"])
        with workflow_state.lock(target, "work", operation="delegate worker", work_task=grandchild.id):
            paused = self.dispatch("pause", "7", "--reason", "Interrupted", "--resume-when", "Ready")
        warning, = paused["warnings"]
        self.assertIn(str(target), warning)
        self.assertIn("uncommitted edits", warning)
        self.assertEqual([item["task"] for item in paused["branches"]], ["7"])

    def test_pause_warns_about_parent_worker_and_preserves_own_checkout_lock(self):
        """Only committed work is checkpointed while a related checkout has an independent writer."""
        child = self.child()
        target = Path(self.begin(child.id)["worktree"]["path"])
        parent, _ = gw.task_worktree(gw.branch_name(self.parent), *gw.worktree_inventory(self.root))
        command = ("pause", child.id, "--reason", "Interrupted", "--resume-when", "Ready", "--no-push")
        with workflow_state.lock(target, "work", operation="delegate worker", work_task=child.id):
            with self.assertRaisesRegex(workflow_state.BusyWorkflowLock, "uncommitted edits"):
                self.dispatch(*command)
        self.adapter.comment.assert_not_called()
        with workflow_state.lock(parent, "work", operation="delegate worker", work_task=self.parent.id):
            result = self.dispatch(*command)
        warning, = result["warnings"]
        self.assertIn(str(parent), warning)
        self.assertIn("uncommitted edits", warning)
        self.assertIn("inspect", warning)
        self.assertEqual(result["preservation"], "local-only")

    def test_pause_and_plain_resume_route_to_the_child_even_after_disabling_creation(self):
        """An occupied base and parent stay checked out while the child is paused and resumed."""
        child = self.child()
        target = Path(self.begin(child.id)["worktree"]["path"])
        parent, _ = gw.task_worktree(gw.branch_name(self.parent), *gw.worktree_inventory(self.root))
        head = self.commit(target, "checkpoint", "committed work")
        other = self.child("9", "Unstarted sibling")
        self.config.workflow.worktrees = False

        paused = self.dispatch("pause", child.id, "--reason", "Interrupted", "--resume-when", "Ready")
        self.assertEqual(paused["checkout"], str(target))
        self.assertIn("Kept the managed checkout", self.adapter.comment.call_args.args[1])
        self.assertEqual(child.state, "In progress")

        for flags in ((), ("--worktree",)):
            resumed = self.dispatch("resume", child.id, *flags)
            self.assertEqual((resumed["checkout"], resumed["task_branch_head"]), (str(target), head))
        with self.assertRaisesRegex(AgentBoxError, "Enable.*Git worktrees"):
            self.dispatch("begin", other.id, "--worktree")
        self.assertEqual(gw.current_branch(self.root), "main")
        self.assertEqual(gw.current_branch(parent), gw.branch_name(self.parent))
        self.assertEqual(gw.current_branch(target), gw.branch_name(child))

    def test_plain_resume_recreates_a_missing_managed_checkout_only_when_enabled(self):
        """The registration identifies where to restore committed work without switching the caller."""
        target = Path(self.begin()["worktree"]["path"])
        tip = self.commit(target, "checkpoint", "committed work")
        shutil.rmtree(target)
        self.config.workflow.worktrees = False
        with self.assertRaisesRegex(AgentBoxError, "Enable.*Git worktrees"):
            self.dispatch("resume", "7")
        self.assertFalse(target.exists())

        self.config.workflow.worktrees = True
        resumed = self.dispatch("resume", "7")
        self.assertEqual(resumed["checkout"], str(target))
        self.assertEqual(gw.head_sha(target), tip)
        self.assertEqual(gw.current_branch(self.root), "main")

    def test_missing_registration_recovery_leaves_unrelated_stale_worktrees_alone(self):
        """Recovery reopens the verified head without a repository-wide prune or new evidence store."""
        target = Path(self.begin()["worktree"]["path"])
        tip = self.commit(target, "checkpoint", "committed work")
        self.validate(self.parent, target)
        evidence = workflow.read_evidence(target, self.parent)
        user_tree = self.directory / "missing user worktree"
        gw.git(self.root, "worktree", "add", "--detach", user_tree, "main")
        shutil.rmtree(user_tree)

        for command, retain_index in ((("resume", "7", "--worktree"), True),
                                      (("begin", "7", "--resume", "--worktree"), False)):
            with self.subTest(command=command, retain_index=retain_index):
                if not retain_index:
                    (git_dir(target) / "index").unlink()
                shutil.rmtree(target)
                inspection = self.dispatch("inspect", "7")
                self.assertEqual(inspection["worktrees"], [
                    {"task": "7", "branch": gw.branch_name(self.parent), "path": str(target),
                     "status": "missing", "work_locked": False}
                ])
                self.assertTrue(inspection["next_step"].endswith("agent-box workflow resume 7"))
                self.assertEqual(self.dispatch(*command)["worktree"]["path"], str(target))
                self.assertEqual(gw.head_sha(target), tip)
                self.assertEqual(workflow.read_evidence(target, self.parent), evidence)
                self.assertIn(user_tree, gw.worktree_inventory(self.root)[1])

    def test_done_worktree_does_not_redirect_inspection_to_released_work(self):
        """A busy checkout may survive cleanup, but the coordinator should still move on."""
        child = self.child()
        self.begin(child.id)
        child.state = "Done"
        self.assertIn("workflow inspect 7", self.dispatch("inspect", "8")["next_step"])
        self.parent.state = "Done"
        self.assertIn("tracker ready", self.dispatch("inspect", "7")["next_step"])

    def test_missing_active_checkout_requires_recovery_before_finish_or_merge(self):
        """Only Done cleanup can fall back to the caller when the registered directory disappeared."""
        self.config.workflow.merge_mode = "local"
        target = Path(self.begin()["worktree"]["path"])
        self.commit(target, "work", "accepted")
        self.validate(self.parent, target)
        self.dispatch("finish", "7")
        shutil.rmtree(target)
        for args in (("finish", "7"), ("land", "7", "merge")):
            with self.subTest(args=args), self.assertRaisesRegex(AgentBoxError, "workflow resume 7"):
                self.dispatch(*args)
        self.assertEqual(self.parent.state, "In review")
        self.assertEqual(self.dispatch("resume", "7")["checkout"], str(target))

    def test_parent_inspection_follows_open_child_and_reopens_review_for_its_start(self):
        """A new child needs a resumed parent before paying for the parent review."""
        self.config.workflow.review.policy = "always"
        parent = Path(self.begin()["worktree"]["path"])
        self.parent.state = "In review"
        child = self.child()
        for cwd in (self.root, parent):
            step = self.dispatch("inspect", "7", cwd=cwd)["next_step"]
            self.assertIn("workflow inspect 8", step)
            self.assertNotIn("workflow review 7", step)
            self.assertNotIn("workflow validate 7", step)
        step = self.dispatch("inspect", child.id)["next_step"]
        self.assertIn("workflow begin 8 --resume", step)
        self.dispatch("begin", child.id, "--resume", "--worktree")
        self.assertEqual((self.parent.state, child.state), ("In progress", "In progress"))

    def test_missing_worktree_of_a_done_task_points_to_cleanup_not_resume(self):
        """A Done task cannot resume, so the hint must name the registration cleanup instead."""
        target = Path(self.begin()["worktree"]["path"])
        self.parent.state = "Done"
        shutil.rmtree(target)
        step = self.dispatch("inspect", "7")["next_step"]
        self.assertNotIn("resume", step)
        # Removal advice belongs to cleanup, which checks host visibility and a retained index first.
        self.assertNotIn("git worktree remove", step)
        self.assertIn("From the host, run agent-box workflow land 7 cleanup", step)

    def test_container_retries_missing_worktree_recovery_on_the_host(self):
        """A missing mount in a container cannot authorize deleting the checkout registration."""
        target = Path(self.begin()["worktree"]["path"])
        tip = self.commit(target, "checkpoint", "committed work")
        index = git_dir(target) / "index"
        original = index.read_bytes()
        shutil.rmtree(target)

        command = ("resume", self.parent.id, "--worktree")
        self.config._session_container = True
        with self.assertRaisesRegex(AgentBoxError, "Retry the same command on the host"):
            self.dispatch(*command)
        self.assertEqual(index.read_bytes(), original)
        self.assertEqual(gw.worktree_inventory(self.root)[1][target], gw.branch_name(self.parent))
        self.assertFalse(target.exists())

        self.config._session_container = False
        self.assertEqual(self.dispatch(*command)["worktree"]["path"], str(target))
        self.assertEqual(gw.head_sha(target), tip)

    def test_recovery_keeps_the_index_of_a_missing_managed_worktree_with_staged_changes(self):
        """A surviving branch cannot recover staged edits held only in Git's worktree index."""
        sibling = self.directory / "user" / "7-parent"
        sibling.parent.mkdir()
        gw.git(self.root, "worktree", "add", "--detach", sibling, "main")
        target = Path(self.begin()["worktree"]["path"])
        (target / "draft").write_text("staged work")
        gw.git(target, "add", "draft")
        index = git_dir(target) / "index"
        staged = index.read_bytes()
        shutil.rmtree(target)

        for flags in ((), ("--worktree",)):
            with self.subTest(flags=flags), self.assertRaisesRegex(
                    AgentBoxError, r"had staged changes.*git worktree repair.*git worktree remove --force"):
                self.dispatch("resume", "7", *flags)

        self.assertEqual(index.read_bytes(), staged)
        self.assertEqual(gw.worktree_inventory(self.root)[1][target], gw.branch_name(self.parent))
        self.assertTrue(sibling.is_dir())
        self.assertFalse(target.exists())

    def test_begin_names_the_other_task_holding_its_checkout(self):
        """A competing begin identifies the worker using the checkout, including scoped handoffs."""
        contender = Task("8", "1", "Unrelated", state="Ready")
        self.tasks[contender.id] = contender
        workflow_state.prepare_checkout(self.state, self.root)
        key = workflow_state.repository_key(self.root)
        with patch.object(workflow_state, "checkout_key", return_value=key):
            for handoff in (False, True):
                with self.subTest(handoff=handoff), workflow_state.lock(
                        self.root, "work", handoff=handoff, operation="delegate worker", work_task=self.parent.id):
                    with self.assertRaises(AgentBoxError) as blocked:
                        self.dispatch("begin", contender.id)
                    message = str(blocked.exception)
                    self.assertIn(f"task {self.parent.id} running delegate worker", message)
                    self.assertIn(f"launcher PID {os.getpid()}", message)
                    self.assertIn("Wait for its command or managed worker to finish", message)
                    self.assertIn("inspect the checkout", message)
        self.assertEqual(contender.state, "Ready")

    def test_inspect_reports_the_work_lock_holder_until_it_is_released(self):
        """Inspect shows the task, operation and launcher while a reservation is live."""
        target = Path(self.begin()["worktree"]["path"])
        with workflow_state.lock(target, "work", operation="finish", work_task=self.parent.id):
            entry, = self.dispatch("inspect", "7")["worktrees"]
            self.assertTrue(entry["work_locked"])
            holder = entry["work_lock_holder"]
            self.assertEqual((holder["task"], holder["pid"], holder["operation"]),
                             (self.parent.id, os.getpid(), "finish"))
            self.assertTrue(holder["started"])
        entry, = self.dispatch("inspect", "7")["worktrees"]
        self.assertFalse(entry["work_locked"])
        self.assertNotIn("work_lock_holder", entry)
        with patch.object(workflow_state, "_write_work_note"), workflow_state.lock(target, "work"):
            entry, = self.dispatch("inspect", "7")["worktrees"]
            self.assertEqual((entry["work_locked"], entry["work_lock_holder"]), (True, "unknown"))
            with self.assertRaisesRegex(AgentBoxError, "Wait for the original execution"):
                with workflow_state.lock(target, "work"):
                    self.fail("A work lock without a note must still exclude other writers")

    def test_resume_preserves_a_missing_registration_held_by_a_surviving_worker(self):
        """An inherited work lock fences recreation even after the launcher closes its descriptor."""
        target = Path(self.begin()["worktree"]["path"])
        with workflow_state.lock(target, "work", operation="delegate worker", work_task=self.parent.id) as fds:
            worker = subprocess.Popen([sys.executable, "-c", "import sys; sys.stdin.read()"],
                                      stdin=subprocess.PIPE, pass_fds=fds)
            workflow_state.note_work_child(worker.pid)
        with worker:
            try:
                shutil.rmtree(target)
                entry, = self.dispatch("inspect", "7")["worktrees"]
                self.assertEqual(entry["status"], "missing")
                self.assertTrue(entry["work_locked"])
                holder = entry["work_lock_holder"]
                self.assertEqual((holder["pid"], holder["child_pid"], holder["operation"]),
                                 (os.getpid(), worker.pid, "delegate worker"))
                with self.assertRaises(AgentBoxError) as blocked:
                    self.dispatch("resume", "7", "--worktree")
                message = str(blocked.exception)
                self.assertIn(f"task {self.parent.id} running delegate worker", message)
                self.assertIn(f"launcher PID {os.getpid()}, child PID {worker.pid}", message)
                self.assertIn("Codex worker normally exits within seconds", message)
                self.assertIn(f"If the launcher has exited and child PID {worker.pid} is still running, "
                              "wait for it or stop it", message)
                self.assertIn("inspect the checkout", message)
                self.assertIn(target, gw.worktree_inventory(self.root)[1])
            finally:
                worker.communicate(timeout=10)
        self.assertEqual(self.dispatch("resume", "7", "--worktree")["worktree"]["path"], str(target))

    def test_contention_with_a_box_worker_does_not_offer_host_pids_as_local(self):
        """A box PID read on the host may name an unrelated process; recovery must point to its own session."""
        target = Path(self.begin()["worktree"]["path"])
        with patch.object(workflow_state, "_pid_namespace", return_value="pid:[4026531836]"):
            holding = workflow_state.lock(target, "work", operation="delegate worker", work_task=self.parent.id)
            holding.__enter__()
            workflow_state.note_work_child(4242)
        try:
            with patch.object(workflow_state, "_pid_namespace", return_value="pid:[4026532999]"):
                with self.assertRaises(AgentBoxError) as blocked:
                    with workflow_state.lock(target, "work"):
                        self.fail("A box worker's lock must exclude host writers")
            message = str(blocked.exception)
            self.assertIn("in another PID namespace", message)
            self.assertIn("stop it from the session that launched it", message)
        finally:
            holding.__exit__(None, None, None)

    def test_parent_inspection_lists_startable_subtasks_up_to_an_advisory_limit(self):
        """A coordinator must see which subtasks can run now, and the limit must never stop an explicit start."""
        first, second = self.child(), self.child("9", "Second")
        blocked = self.child("10", "Blocked")
        blocked.blockers = [first.id]
        self.begin(first.id)
        self.config.workflow.parallel_tasks = 2
        result = self.dispatch("inspect", self.parent.id)
        self.assertEqual(result["configuration"]["parallel_tasks"], 2)
        self.assertIn("fewer than 2 tasks are in progress across all your work", result["parallel"].pop("next_step"))
        self.assertEqual(result["parallel"], {"limit": 2, "in_progress": ["8"], "can_start": ["9"]})

        self.config.workflow.parallel_tasks = 1
        self.assertEqual(self.dispatch("inspect", self.parent.id)["parallel"],
                         {"limit": 1, "in_progress": ["8"], "can_start": ["9"]})
        self.assertTrue(Path(self.begin(second.id)["worktree"]["path"]).is_dir())
        self.assertNotIn("parallel", self.dispatch("inspect", second.id))

        self.config.workflow.worktrees = False
        result = self.dispatch("inspect", self.parent.id)
        self.assertNotIn("parallel", result)
        self.assertEqual(result["configuration"]["parallel_tasks"], 1)

    def test_independent_tasks_say_how_to_start_others_and_who_implements_them(self):
        """Only a parent's report offered more work, so independent tasks queued behind one session."""
        settings = self.config.workflow
        settings.worktrees, settings.parallel_tasks = True, 2
        report = self.dispatch("inspect", self.parent.id)["parallel"]
        self.assertEqual(report["limit"], 2)
        self.assertIn("workflow begin ID --worktree", report["next_step"])

        settings.parallel_tasks = 1
        self.assertNotIn("parallel", self.dispatch("inspect", self.parent.id))
        settings.parallel_tasks, settings.worktrees = 2, False
        self.assertNotIn("parallel", self.dispatch("inspect", self.parent.id))

        settings.parallel_tasks, settings.worktrees = 2, True
        report = self.begin()["parallel"]
        # Another task may have its own tier or project file, so this one's settings cannot answer for it.
        self.assertIn("each task's own execution.worker", report["next_step"])
        # Delegate refuses a task without a route, and a task that already delegates stays with its worker.
        self.assertIn("with mode delegate, delegate it; with mode self, implement it yourself, or delegate it by its "
                      "parallel route, if it has one, while you implement another task", report["next_step"])

        # Its last subtask is done, so the parent only waits for its own validation and review.
        child = self.child()
        report = self.dispatch("inspect", self.parent.id)["parallel"]["next_step"]
        self.assertIn("can_start tasks", report)
        self.assertIn("other unblocked tasks the user requested", report)
        child.state = "Done"
        report = self.dispatch("inspect", self.parent.id)["parallel"]
        self.assertEqual(report["can_start"], [])
        self.assertIn("other unblocked tasks the user requested", report["next_step"])

    def test_inspect_from_main_shows_the_route_delegate_will_use(self):
        """A task branch may carry another project file, so main's settings would advertise a refused command."""
        settings = self.config.workflow
        settings.parallel_tasks, settings.worker.delegate = 3, False
        settings.worker.models = [{"provider": "codex", "model": "worker", "effort": "high"}]
        target = Path(self.begin()["worktree"]["path"])
        brief = self.root.parent / "brief.md"
        brief.write_text("Change one file\n")
        document = binding_document(target, BINDING)
        with patch.object(workflow, "effective_config",
                          side_effect=lambda **kwargs: effective_config(self.config, **kwargs)):
            self.assertIn("parallel", self.dispatch("inspect", self.parent.id)["execution"]["worker"])
            document["workflow"] = {"parallel_tasks": 1}
            project_config.save(target / BINDING_FILE, document)
            self.assertNotIn("parallel", self.dispatch("inspect", self.parent.id)["execution"]["worker"])
            with self.assertRaisesRegex(AgentBoxError, "workflow.parallel_tasks is 1"):
                self.dispatch("delegate", self.parent.id, "--role", "worker", "--brief", str(brief))
            path = target / BINDING_FILE
            path.write_text(path.read_text().replace('"parallel_tasks": 1', '"parallel_tasks": 99'))
            for route in ("worker", "scout"):
                shown = self.dispatch("inspect", self.parent.id)["execution"][route]
                self.assertEqual(shown["mode"], "unavailable")
                self.assertIn("parallel_tasks", shown["reason"])
            with patch.object(gw, "verify_task_worktree", side_effect=PermissionError("no access")):
                shown = self.dispatch("inspect", self.parent.id)
            self.assertEqual(shown["execution"]["worker"], {"mode": "unavailable", "reason": "no access"})
            self.assertEqual(shown["worktrees"][0]["error"], "no access")
            shutil.rmtree(target)
            # Delegate refuses until recovery, so a worker or scout command would only fail.
            for state, recovery in (("In progress", "workflow resume 7"), ("Done", "workflow land 7 cleanup")):
                self.parent.state = state
                shown = self.dispatch("inspect", self.parent.id)
                self.assertIn(recovery, shown["next_step"])
                for route in ("worker", "scout"):
                    self.assertEqual(shown["execution"][route]["mode"], "unavailable")
                    self.assertIn("is missing. Follow next_step", shown["execution"][route]["reason"])

    def test_subtasks_of_a_backlog_root_are_not_offered(self):
        """Nobody chose this deliverable yet, so only an explicit begin of the subtask starts it."""
        child = self.child()
        self.config.workflow.worktrees = True
        self.parent.state = "Backlog"
        self.assertEqual(self.dispatch("inspect", self.parent.id)["parallel"]["can_start"], [])
        self.parent.state = "Ready"
        self.assertEqual(self.dispatch("inspect", self.parent.id)["parallel"]["can_start"], [child.id])
        for state in ("In review", "Done"):
            self.parent.state = state
            self.assertEqual(self.dispatch("inspect", self.parent.id)["parallel"]["can_start"], [])

    def test_parallel_report_covers_every_depth(self):
        """Begin claims only the root, so a running middle task and its nested subtask were each started."""
        middle = self.child()
        nested = self.child("9", "Nested", parent=middle)
        self.begin(middle.id)
        report = self.dispatch("inspect", self.parent.id)["parallel"]
        self.assertEqual((report["in_progress"], report["can_start"]), ([middle.id], [nested.id]))
        self.adapter.get.reset_mock()
        self.assertEqual(self.dispatch("inspect", middle.id)["parallel"]["can_start"], [nested.id])
        # Branch discovery and the nested readiness check share the same ancestor.
        self.assertEqual(sum(call.args == (self.parent.id,) for call in self.adapter.get.call_args_list), 1)
        self.begin(nested.id)
        report = self.dispatch("inspect", self.parent.id)["parallel"]
        self.assertEqual((report["in_progress"], report["can_start"]), ([middle.id, nested.id], []))

    def test_unassigned_ready_worktree_names_a_claim_that_reuses_its_checkout(self):
        """Resume alone needs an owner, and plain begin from main would collide with the occupied branch."""
        child = self.child()
        checkout = self.begin(child.id)["worktree"]["path"]
        child.state, child.assignees = "Ready", []
        hint = self.dispatch("inspect", child.id)["next_step"]
        self.assertIn("workflow begin 8 --resume --worktree", hint)
        result = self.dispatch("begin", "8", "--resume", "--worktree")
        self.assertEqual(result["worktree"]["path"], checkout)
        self.assertEqual(child.assignees, ["1"])
        # The same claim restores a checkout that disappeared; resume would refuse the missing owner.
        child.state, child.assignees = "Ready", []
        shutil.rmtree(checkout)
        self.assertRegex(self.dispatch("inspect", child.id)["next_step"],
                         "workflow.worktrees on, run agent-box workflow begin 8 --resume --worktree")
        self.assertEqual(self.dispatch("begin", "8", "--resume", "--worktree")["worktree"]["path"], checkout)
        self.assertTrue(Path(checkout).is_dir())

    def test_ready_subtask_with_earlier_work_is_offered_for_inspection_not_a_fresh_start(self):
        """Existing work, local or only on origin, needs inspection before it continues, not a fresh start."""
        cases = {"8": "assigned", "9": "unassigned", "10": "origin only"}
        for ident, case in cases.items():
            with self.subTest(case=case):
                child = self.child(ident, case)
                started = self.begin(child.id)
                child.state = "Ready"
                if case != "assigned":
                    child.assignees = []
                if case == "origin only":
                    branch = gw.task_branch(self.root, child)
                    head = gw.local_branch_head(self.root, branch)
                    gw.git(self.root, "worktree", "remove", started["worktree"]["path"])
                    gw.git(self.root, "update-ref", f"refs/remotes/origin/{branch}", head)
                    gw.git(self.root, "branch", "-D", branch)
                report = self.dispatch("inspect", self.parent.id)["parallel"]
                self.assertEqual((report["can_start"], report["can_resume"]), ([], [child.id]))
                self.assertIn("after agent-box workflow inspect ID", report["next_step"])
                self.assertNotIn("workflow begin", report["next_step"])
                self.parent.state = "In review"
                self.assertEqual(self.dispatch("inspect", self.parent.id)["parallel"]["can_resume"], [child.id])
                self.parent.state = "In progress"
                self.dispatch("begin", child.id, "--worktree", "--resume")
                self.assertEqual((child.state, child.assignees), ("In progress", ["1"]))

    def test_subtasks_outside_the_binding_are_not_offered(self):
        """Foreign GitHub subissues have no project and other projects stay readable, but neither can be claimed."""
        self.child().project = ""
        self.child("10", "Elsewhere").project = "99"
        own = self.child("9", "Own")
        self.config.workflow.worktrees = True
        self.assertEqual(self.dispatch("inspect", self.parent.id)["parallel"]["can_start"], [own.id])
        self.parent.project = "99"
        self.assertEqual(self.dispatch("inspect", self.parent.id)["parallel"]["can_start"], [])

    def finish_child_with_blocked_sibling(self):
        child, sibling = self.child(), self.child("9", "Sibling")
        sibling.blockers = [child.id]
        target = Path(self.begin(child.id)["worktree"]["path"])
        self.commit(target, "child.py", "value = 1\n")
        self.validate(child, target)
        return child

    def test_finish_reports_the_sibling_it_unblocked(self):
        """The moment a blocker closes is when the coordinator should start the next task."""
        child = self.finish_child_with_blocked_sibling()

        def ready(*args):
            # A sibling's finish needs the same integration target while this report is read.
            with workflow_state.target_lock(self.root, gw.task_branch(self.root, self.parent), "9", "finish"):
                return original(*args)

        original = workflow.ready_tasks
        with patch.object(workflow, "ready_tasks", side_effect=ready):
            result = self.dispatch("finish", child.id)
        self.assertEqual(result["state"], "Done")
        self.assertEqual((result["parallel"]["in_progress"], result["parallel"]["can_start"]), ([], ["9"]))
        self.assertEqual(self.dispatch("finish", child.id)["parallel"], result["parallel"])

    def test_failed_parallel_lookup_keeps_a_completed_finish_successful(self):
        """The work is already integrated, so malformed tracker data in the hint must not stop cleanup."""
        child = self.finish_child_with_blocked_sibling()
        target = Path(self.dispatch("inspect", child.id)["worktree"]["path"])
        with patch.object(workflow, "ready_tasks", side_effect=KeyError("id")):
            result = self.dispatch("finish", child.id)
        self.assertEqual((result["state"], child.state), ("Done", "Done"))
        self.assertIn("KeyError", result["parallel"]["error"])
        self.assertFalse(target.exists())

    def test_failed_inventory_for_the_parallel_report_does_not_stop_finish(self):
        """Only the hint needs the main checkout, so losing it must not refuse integration."""
        child = self.finish_child_with_blocked_sibling()
        inventory = gw.worktree_inventory

        def fail_for_the_report(root, **options):
            if sys._getframe(1).f_code.co_name == "finish":
                raise AgentBoxError("Git operation failed: TimeoutExpired")
            return inventory(root, **options)

        with patch.object(gw, "worktree_inventory", fail_for_the_report):
            result = self.dispatch("finish", child.id)
        self.assertEqual((result["state"], child.state), ("Done", "Done"))
        self.assertIn("parallel", result)

    def test_work_claimed_by_someone_else_leaves_the_parallel_limit_to_the_coordinator(self):
        """A teammate's claim used to suppress the advice for a coordinator with nothing in progress."""
        taken, free = self.child("8"), self.child("9")
        self.config.workflow.worktrees = True
        self.config.workflow.parallel_tasks = 1
        self.parent.state, taken.state, taken.assignees = "Ready", "In progress", ["someone-else"]
        report = self.dispatch("inspect", self.parent.id)["parallel"]
        self.assertEqual((report["in_progress"], report["can_start"]), ([taken.id], [free.id]))
        self.assertIn("next_step", report)
        taken.assignees = [str(self.adapter.identity()["id"])]
        self.assertNotIn("next_step", self.dispatch("inspect", self.parent.id)["parallel"])

    def test_a_task_waiting_for_its_subtasks_leaves_room_for_them(self):
        """With a limit of 1 a running middle task hid the start of the subtask it was waiting for."""
        middle = self.child("8")
        nested = self.child("9", parent=middle)
        user = str(self.adapter.identity()["id"])
        self.config.workflow.worktrees = True
        self.config.workflow.parallel_tasks = 1
        self.parent.state = middle.state = "In progress"
        self.parent.assignees = middle.assignees = [user]
        report = self.dispatch("inspect", self.parent.id)["parallel"]
        self.assertEqual((report["in_progress"], report["can_start"]), ([middle.id], [nested.id]))
        self.assertIn("next_step", report)
        sibling = self.child("10")
        nested.state, nested.assignees = "In progress", [user]
        report = self.dispatch("inspect", self.parent.id)["parallel"]
        self.assertEqual(report["can_start"], [sibling.id])
        self.assertNotIn("next_step", report)

    def test_parallel_report_offers_only_what_begin_accepts_but_shows_all_running_work(self):
        """Begin refuses under a running parent nobody owns, and a subtask outside the binding still runs."""
        foreign, free = self.child("8"), self.child("9")
        self.config.workflow.worktrees = True
        self.parent.state, self.parent.assignees = "In progress", []
        foreign.state, foreign.project = "In progress", ""
        report = self.dispatch("inspect", self.parent.id)["parallel"]
        self.assertEqual((report["in_progress"], report["can_start"]), ([foreign.id], []))
        with self.assertRaises(AgentBoxError):
            self.begin(free.id)
        self.parent.assignees = [str(self.adapter.identity()["id"])]
        self.config.workflow.parallel_tasks = 1
        report = self.dispatch("inspect", self.parent.id)["parallel"]
        self.assertEqual(report["can_start"], [free.id])
        # Nobody claimed the foreign subtask, so it takes no room from the coordinator either.
        self.assertIn("next_step", report)

    def test_finish_from_main_removes_the_worktree_before_optional_branch_cleanup(self):
        """An integrated child releases its worktree and branch even after creation is disabled."""
        self.config.workflow.merge_mode = "local"
        self.config.workflow.cleanup_local_branches = True
        child = self.child()
        target = Path(self.begin(child.id)["worktree"]["path"])
        head = self.commit(target, "integrated", "accepted work")
        self.validate(child, target)
        self.config.workflow.worktrees = False

        result = self.dispatch("finish", child.id)

        self.assertEqual((result["checkout"], result["state"]), (str(target), "Done"))
        self.assertEqual(result["cleanup"]["worktree"]["status"], "removed")
        self.assertEqual(result["cleanup"]["local"]["status"], "deleted")
        self.assertFalse(target.exists())
        self.assertEqual(gw.local_branch_head(self.root, gw.branch_name(self.parent)), head)

    def test_finish_removes_a_worktree_with_only_ignored_caches(self):
        """Test runs leave ignored caches in every worktree; keeping them would make cleanup never happen."""
        self.config.workflow.merge_mode = "local"
        child = self.child()
        target = Path(self.begin(child.id)["worktree"]["path"])
        self.commit(target, ".gitignore", "__pycache__/\n*.pyc\n")
        self.commit(target, "integrated", "accepted work")
        (target / "__pycache__").mkdir()
        (target / "__pycache__" / "module.cpython.pyc").write_bytes(b"cache")
        (target / "module.pyc").write_bytes(b"cache")
        self.validate(child, target)

        result = self.dispatch("finish", child.id)

        self.assertEqual(result["cleanup"]["worktree"]["status"], "removed")
        self.assertFalse(target.exists())

    def test_finish_preserves_ignored_build_output(self):
        """General output directories can hold a one-off capture, so they keep the worktree."""
        self.config.workflow.merge_mode = "local"
        child = self.child()
        target = Path(self.begin(child.id)["worktree"]["path"])
        self.commit(target, ".gitignore", "build/\n")
        self.commit(target, "integrated", "accepted work")
        (target / "build" / "diagnostics").mkdir(parents=True)
        (target / "build" / "diagnostics" / "capture.log").write_text("only copy")
        self.validate(child, target)

        result = self.dispatch("finish", child.id)

        self.assertEqual(result["cleanup"]["worktree"]["status"], "preserved")
        self.assertTrue((target / "build" / "diagnostics" / "capture.log").exists())

    def test_finish_preserves_ignored_config_unique_to_the_worktree(self):
        """Even a clean Git status can hide local configuration that removal would erase."""
        self.config.workflow.merge_mode = "local"
        child = self.child()
        target = Path(self.begin(child.id)["worktree"]["path"])
        self.commit(target, ".gitignore", ".env\n")
        (target / ".env").write_bytes(b"LOCAL_SETTING=worktree\n")
        self.validate(child, target)

        result = self.dispatch("finish", child.id)

        cleanup = result["cleanup"]["worktree"]
        self.assertEqual(cleanup["status"], "preserved")
        self.assertIn("Ignored paths may contain local data: .env", cleanup["reason"])
        self.assertIn(f"git worktree remove --force -- {shlex.quote(str(target))}", cleanup["reason"])
        self.assertEqual((target / ".env").read_bytes(), b"LOCAL_SETTING=worktree\n")

    def test_finish_removes_ignored_config_identical_to_the_main_checkout(self):
        """An identical regular file in main lets cleanup remove the redundant local copy."""
        self.config.workflow.merge_mode = "local"
        self.commit(self.root, ".gitignore", ".env\n")
        (self.root / ".env").write_bytes(b"LOCAL_SETTING=shared\n")
        child = self.child()
        target = Path(self.begin(child.id)["worktree"]["path"])
        self.commit(target, "integrated", "accepted work")
        shutil.copyfile(self.root / ".env", target / ".env")
        self.validate(child, target)

        result = self.dispatch("finish", child.id)

        self.assertEqual(result["cleanup"]["worktree"]["status"], "removed")
        self.assertFalse(target.exists())
        self.assertEqual((self.root / ".env").read_bytes(), b"LOCAL_SETTING=shared\n")

    def test_finish_preserves_worktree_until_all_scout_slots_are_free(self):
        """A private-directory scout can keep a checkout in use beyond the current configured scout limit."""
        self.config.workflow.merge_mode = "local"
        child = self.child()
        target = Path(self.begin(child.id)["worktree"]["path"])
        self.commit(target, "integrated", "accepted work")
        self.validate(child, target)
        slot = f"scout-{ScoutConfig.MAX_LIMIT - 1}"

        with workflow_state.lock(target, slot, handoff=True):
            cleanup = self.dispatch("finish", child.id)["cleanup"]["worktree"]
            self.assertEqual(cleanup["status"], "preserved")
            self.assertIn(slot, cleanup["reason"])
            self.assertIn("Wait for the scout", cleanup["reason"])
            self.assertTrue(target.is_dir())

        self.assertEqual(self.dispatch("finish", child.id)["cleanup"]["worktree"]["status"], "removed")
        self.assertFalse(target.exists())

    def test_finish_preserves_worktree_while_a_managed_review_holds_its_lock(self):
        """A managed reviewer runs from a private directory and reads the checkout until it answers."""
        self.config.workflow.merge_mode = "local"
        child = self.child()
        target = Path(self.begin(child.id)["worktree"]["path"])
        self.commit(target, "integrated", "accepted work")
        self.validate(child, target)

        with workflow_state.lock(target, "review", task=child.id):
            cleanup = self.dispatch("finish", child.id)["cleanup"]["worktree"]
            self.assertEqual(cleanup["status"], "preserved")
            self.assertIn("Wait for the review", cleanup["reason"])
            self.assertTrue(target.is_dir())

        self.assertEqual(self.dispatch("finish", child.id)["cleanup"]["worktree"]["status"], "removed")
        self.assertFalse(target.exists())

    def finished_child(self, ignored=None):
        """A validated child whose integrated checkout is ready for finish to remove."""
        self.config.workflow.merge_mode = "local"
        child = self.child()
        target = Path(self.begin(child.id)["worktree"]["path"])
        if ignored:
            self.commit(target, ".gitignore", ignored)
        self.commit(target, "integrated", "accepted work")
        self.validate(child, target)
        return child, target

    def finish_in_box(self, child):
        """Finish through the CLI with the snapshot and project overlay a workspace box uses."""
        snapshot = self.directory / "runtime.json"
        snapshot.write_text(json.dumps(self.config.to_dict() | {"container": True}), encoding="utf-8")
        output = StringIO()
        with (chdir(self.root), patch.dict(os.environ, {"AGENT_BOX_RUNTIME_CONFIG": str(snapshot)}),
              patch.object(workflow, "effective_config", effective_config), redirect_stdout(output)):
            status = workflow.main(["finish", child.id])
        result = json.loads(output.getvalue())
        self.assertEqual((status, result.get("state")), (0, "Done"), result)
        return result["cleanup"]["worktree"]

    def test_finish_in_a_box_removes_the_integrated_worktree(self):
        """Deferring to the host left a checkout behind after every subtask finished in a box."""
        child, target = self.finished_child()

        self.assertEqual(self.finish_in_box(child)["status"], "removed")
        self.assertFalse(target.exists())
        self.assertNotIn(target, gw.worktree_inventory(self.root)[1])

    def test_finish_in_a_box_preserves_a_worktree_in_use(self):
        """A box still sees its own processes and the locks it shares with the host."""
        child, target = self.finished_child()
        with workflow_state.lock(target, "review", task=child.id):
            self.assertIn("Wait for the review", self.finish_in_box(child)["reason"])
        process = subprocess.Popen(["sleep", "60"], cwd=target)
        try:
            cleanup = self.finish_in_box(child)
        finally:
            process.kill()
            process.wait()
        self.assertEqual(cleanup["status"], "preserved")
        self.assertIn(f"Process {process.pid} is using the checkout", cleanup["reason"])
        self.assertTrue(target.is_dir())

        self.assertEqual(self.finish_in_box(child)["status"], "removed")

    def test_finish_in_a_box_keeps_the_registration_of_a_missing_worktree(self):
        """The directory may only be outside the box's mounts, with work still in it."""
        child, target = self.finished_child()
        with workflow_state.lock(target, "review", task=child.id):
            self.finish_in_box(child)
        moved = self.directory / "unmounted"
        target.rename(moved)

        cleanup = self.finish_in_box(child)

        self.assertEqual(cleanup["status"], "preserved")
        self.assertIn("Registered directory is missing", cleanup["reason"])
        self.assertIn(target, gw.worktree_inventory(self.root)[1])

    def test_finish_removes_only_ignored_output_the_project_declared_regenerable(self):
        """A project knows its build output; one undeclared file must still keep the whole checkout."""
        self.config.workflow.cleanup_ignored_paths = ["target/**"]
        child, target = self.finished_child(ignored="target/\n.env\n")
        (target / "target" / "debug").mkdir(parents=True)
        (target / "target" / "debug" / "artifact").write_text("regenerable")
        gw.git(target, "init", "-q", "target/advisory-db")
        (target / ".env").write_text("LOCAL=1\n")

        reason = self.dispatch("finish", child.id)["cleanup"]["worktree"]["reason"]
        self.assertIn("local data: .env. ", reason)
        self.assertIn("workflow.cleanup_ignored_paths", reason)
        self.assertTrue((target / "target" / "debug" / "artifact").exists())

        (target / ".env").unlink()
        self.assertEqual(self.dispatch("finish", child.id)["cleanup"]["worktree"]["status"], "removed")
        self.assertFalse(target.exists())

    def test_malformed_cleanup_globs_stop_finish_before_anything_changes(self):
        """The list authorizes deletion, so a hand edit is reported instead of partly applied."""
        child, target = self.finished_child()
        for value in (["target/**", 1], "target/**", [""]):
            self.config.workflow.cleanup_ignored_paths = value
            snapshot = self.directory / "runtime.json"
            snapshot.write_text(json.dumps(self.config.to_dict()), encoding="utf-8")
            output = StringIO()
            with self.subTest(value=value):
                with (chdir(self.root), redirect_stdout(output),
                      patch.dict(os.environ, {"AGENT_BOX_RUNTIME_CONFIG": str(snapshot)}),
                      patch.object(workflow, "effective_config", effective_config)):
                    status = workflow.main(["finish", child.id])
                self.assertNotEqual(status, 0)
                self.assertIn("workflow.cleanup_ignored_paths must be a list", output.getvalue())
                self.assertTrue(target.is_dir())
                self.assertEqual(self.tasks[child.id].state, "In progress")

    def project_settings(self, checkout, **settings):
        """Write project workflow settings to one checkout and read them as the CLI does."""
        document = binding_document(checkout, BINDING)
        document["workflow"] = {"merge_mode": "local", **settings}
        project_config.save(checkout / BINDING_FILE, document)

    def real_settings(self):
        return patch.object(workflow, "effective_config",
                            side_effect=lambda **kwargs: effective_config(self.config, **kwargs))

    def child_older_than_main_settings(self, *, child=None, main):
        """A validated child whose branch carries its own, older project settings."""
        self.config.workflow.merge_mode = "local"
        task = self.child()
        target = Path(self.begin(task.id)["worktree"]["path"])
        self.commit(target, ".gitignore", "target/\n")
        self.project_settings(target, **(child or {}))
        gw.git(target, "add", BINDING_FILE)
        gw.git(target, "commit", "-m", "older project settings")
        self.validate(task, target)
        (target / "target").mkdir()
        (target / "target" / "artifact").write_text("regenerable")
        self.project_settings(self.root, **main)
        return task, target

    def test_finish_uses_cleanup_settings_newer_than_the_task_branch(self):
        """A branch started before the project declared its output kept the checkout forever."""
        child, target = self.child_older_than_main_settings(
            main={"cleanup_ignored_paths": ["target/**"], "cleanup_local_branches": True})
        with self.real_settings():
            shown = self.dispatch("inspect", child.id)["configuration"]
            cleanup = self.dispatch("finish", child.id)["cleanup"]

        self.assertEqual(shown["cleanup_ignored_paths"], ["target/**"])
        self.assertTrue(shown["cleanup_local_branches"])
        self.assertEqual(cleanup["worktree"]["status"], "removed")
        self.assertEqual(cleanup["local"]["status"], "deleted")
        self.assertFalse(target.exists())

    def test_finish_ignores_deletion_the_main_checkout_no_longer_allows(self):
        """An old branch must not delete files or refs the project has since chosen to keep."""
        child, target = self.child_older_than_main_settings(
            child={"cleanup_ignored_paths": ["target/**"], "cleanup_local_branches": True}, main={})
        with self.real_settings():
            cleanup = self.dispatch("finish", child.id)["cleanup"]

        self.assertEqual(cleanup["worktree"]["status"], "preserved")
        self.assertIn("reads it from the main checkout", cleanup["worktree"]["reason"])
        self.assertEqual(cleanup["local"]["status"], "disabled")
        self.assertTrue((target / "target" / "artifact").exists())

    def test_landing_cleanup_reads_the_main_checkout_settings(self):
        """Landing removes finished subtasks too, so it needs the same source as finish."""
        child, target = self.child_older_than_main_settings(main={})
        with self.real_settings():
            self.assertEqual(self.dispatch("finish", child.id)["cleanup"]["worktree"]["status"], "preserved")
            (self.root / BINDING_FILE).unlink()
            gw.git(self.root, "switch", "main")
            gw.git(self.root, "merge", "--ff-only", gw.branch_name(child))
            self.parent.state = "Done"
            # The command starts in a checkout that still has the older settings.
            sibling = self.directory / "older checkout"
            gw.git(self.root, "worktree", "add", "--detach", sibling, "main")
            self.project_settings(self.root, cleanup_ignored_paths=["target/**"])
            result = self.dispatch("land", self.parent.id, "cleanup", cwd=sibling)
        row, = result["cleanup"]["descendants"]
        self.assertEqual((row["task"], row["worktree"]["status"]), (child.id, "removed"), row)
        self.assertFalse(target.exists())

    def test_main_settings_a_box_cannot_see_preserve_branches(self):
        """A box on a linked checkout sees main's Git directory, not its files; absent must not mean stale."""
        child, target = self.child_older_than_main_settings(
            child={"cleanup_ignored_paths": ["target/**"], "cleanup_local_branches": True}, main={})
        gw.git(self.root, "branch", "integrated", gw.branch_name(child))
        (self.root / BINDING_FILE).unlink()
        config = effective_config(self.config, project_root=target)
        self.assertTrue(config.workflow.cleanup_local_branches)

        def release():
            with self.real_settings():
                result = workflow.release_branch(target, config, child, gw.branch_name(child), "integrated")
            self.assertIsNotNone(gw.local_branch_head(self.root, gw.branch_name(child)), result)
            self.assertIn("not visible here", result["worktree"]["reason"])

        with (self.subTest("untracked file, only .git mounted"),
              patch("agent_box.agy.mount_entries", return_value=[(self.root / ".git", {b"rw"})])):
            release()
        with self.subTest("tracked file missing from disk"):
            self.project_settings(self.root)
            gw.git(self.root, "add", BINDING_FILE)
            (self.root / BINDING_FILE).unlink()
            release()

    def test_invalid_main_settings_preserve_the_worktree_and_keep_done(self):
        """Unreadable permission to delete is no permission, but the integration already happened."""
        child, target = self.child_older_than_main_settings(child={"cleanup_ignored_paths": ["target/**"]}, main={})
        (self.root / BINDING_FILE).write_text("{")
        with self.real_settings():
            shown = self.dispatch("inspect", child.id, cwd=target)["configuration"]
            result = self.dispatch("finish", child.id, cwd=target)

        self.assertIn("Invalid project configuration", shown["cleanup_error"])
        self.assertEqual(result["state"], "Done")
        self.assertEqual(result["cleanup"]["worktree"]["status"], "preserved")
        self.assertIn("Invalid project configuration", result["cleanup"]["worktree"]["reason"])
        self.assertTrue(target.is_dir())

    def test_finish_keeps_a_nested_repository_not_covered_by_the_glob(self):
        """Git lists it as one entry, so a name match would delete files the glob never covered."""
        child, target = self.finished_child(ignored="target/\n")
        gw.git(target, "init", "-q", "target/advisory-db")
        notes = target / "target" / "advisory-db" / "notes.txt"
        notes.write_text("only copy")

        for pattern in ("target/*-db", "target/*-db/", "target/*-db?", "target/*-db[/]"):
            with self.subTest(pattern=pattern):
                self.config.workflow.cleanup_ignored_paths = [pattern]
                cleanup = self.dispatch("finish", child.id)["cleanup"]["worktree"]
                self.assertEqual(cleanup["status"], "preserved")
                self.assertIn("target/advisory-db", cleanup["reason"])
                self.assertTrue(notes.exists())

        self.config.workflow.cleanup_ignored_paths = ["target/*-db/**"]
        self.assertEqual(self.dispatch("finish", child.id)["cleanup"]["worktree"]["status"], "removed")

    def test_child_after_sync_opens_from_main_after_finish_removes_its_checkout(self):
        """A finished child's source stays readable from main while its parent holds the integrated branch."""
        self.config.workflow.merge_mode = "local"
        self.config.workflow.cleanup_local_branches = True
        self.commit(self.root, "AGENTS.md", "Main branch instructions.\n")
        child = self.child()
        target = Path(self.begin(child.id)["worktree"]["path"])
        self.commit(target, "rules.md", "Child import.\n")
        head = self.commit(target, "AGENTS.md", "Child instructions.\n@rules.md\n")
        self.validate(child, target)
        self.config.workflow.sync.policy = "always"
        self.config.workflow.sync.models = [candidate("codex", "task-model", "high")]
        patch_agent_homes(self, self.directory)
        install_profiles(self.config)
        base_head = gw.head_sha(self.root)

        finished = self.dispatch("finish", child.id)

        self.assertEqual(finished["plan_sync"]["head"], head)
        self.assertEqual(finished["cleanup"]["worktree"]["status"], "removed")
        self.assertEqual(finished["cleanup"]["local"]["status"], "deleted")
        self.assertFalse(gw._is_ancestor(self.root, head, base_head))
        with routing_session("codex"), patch.object(text_delivery, "WORKFLOW_TEXTS", self.state / "texts"):
            result = self.dispatch("sync", child.id, "--event", "after", "--native")
            prompt = Path(result["input"]["path"]).with_name("source.txt").read_text(encoding="utf-8")
            self.assertIn("----- AGENTS.md -----\nChild instructions.", prompt)
            self.assertIn("----- rules.md -----\nChild import.", prompt)
            self.assertNotIn("Main branch instructions.", prompt)
            answer_path = self.directory / "sync.md"
            answer_path.write_text("Sync: UNCHANGED\n")
            completed = self.dispatch("sync", child.id, "--result", str(answer_path))
        self.assertEqual((result["launch"], result["head"], completed["status"]), ("native", head, "UNCHANGED"))
        self.assertEqual(gw.head_sha(self.root), base_head)

    def test_finish_preserves_files_that_appear_after_integration(self):
        """Cleanup checks the working tree again after the completion write, and finish can retry."""
        self.config.workflow.merge_mode = "local"
        child = self.child()
        target = Path(self.begin(child.id)["worktree"]["path"])
        self.commit(target, "integrated", "accepted work")
        self.validate(child, target)
        draft = target / "draft"

        def complete(task, state):
            self.update(task, {"state": state})
            draft.write_text("keep this local change")

        with patch.object(self.adapter, "set_state", side_effect=complete):
            result = self.dispatch("finish", child.id)
        cleanup = result["cleanup"]["worktree"]
        self.assertEqual((result["state"], cleanup["status"]), ("Done", "preserved"))
        self.assertIn("draft", cleanup["reason"])
        self.assertIn(f"agent-box workflow finish {child.id}", cleanup["retry"])
        self.assertEqual(draft.read_text(), "keep this local change")
        entry = next(item for item in self.dispatch("inspect", child.id)["worktrees"] if item["task"] == child.id)
        self.assertEqual(entry["status"], "dirty")

        draft.rename(self.directory / "saved draft")
        self.assertEqual(self.dispatch("finish", child.id)["cleanup"]["worktree"]["status"], "removed")

    def test_land_cleanup_from_sibling_retries_a_live_child_and_preserves_a_user_worktree(self):
        """A worker lock and live cwd defer cleanup, but neither prevents completing the parent."""
        self.config.workflow.merge_mode = "local"
        self.config.workflow.auto_push = False
        child = self.child()
        target = Path(self.begin(child.id)["worktree"]["path"])
        parent, _ = gw.task_worktree(gw.branch_name(self.parent), *gw.worktree_inventory(self.root))
        head = self.commit(target, "integrated", "accepted work")
        self.validate(child, target)
        finished = self.dispatch("finish", child.id, cwd=target)
        self.assertIn("Leave the task checkout", finished["cleanup"]["worktree"]["reason"])

        user_task = self.child("9", "User owned")
        user_task.state = "Done"
        user_tree = self.directory / "user worktree"
        gw.git(self.root, "worktree", "add", "-b", gw.branch_name(user_task), user_tree, head)
        sibling = self.directory / "sibling checkout"
        gw.git(self.root, "worktree", "add", "--detach", sibling, "main")
        self.validate(self.parent, parent)
        self.dispatch("finish", self.parent.id)
        self.config.workflow.worktrees = False
        self.config.workflow.cleanup_local_branches = True

        with workflow_state.lock(target, "work"):
            landed = self.dispatch("land", "7", "merge")
            self.assertEqual(landed["checkout"], str(parent))
            self.assertEqual(landed["cleanup"]["worktree"]["status"], "removed")
            kept = next(item for item in landed["cleanup"]["descendants"] if item["task"] == child.id)
            self.assertIn("Another local work operation", kept["worktree"]["reason"])
            self.assertIn("agent-box workflow land 7 cleanup", kept["worktree"]["retry"])
        self.assertTrue(target.is_dir())
        with subprocess.Popen([sys.executable, "-c", "import sys; sys.stdin.read()"],
                              cwd=target, stdin=subprocess.PIPE) as active:
            try:
                retry = self.dispatch("land", "7", "cleanup", cwd=sibling)
                kept = next(item for item in retry["cleanup"]["descendants"] if item["task"] == child.id)
                self.assertIn(f"Process {active.pid} is using the checkout", kept["worktree"]["reason"])
            finally:
                active.communicate(timeout=10)
        retry = self.dispatch("land", "7", "cleanup", cwd=sibling)
        cleared = next(item for item in retry["cleanup"]["descendants"] if item["task"] == child.id)
        self.assertEqual(cleared["worktree"]["status"], "removed")
        self.assertFalse(target.exists())
        self.assertEqual(gw.head_sha(self.root), head)
        self.assertEqual(gw.current_branch(user_tree), gw.branch_name(user_task))

    def test_local_land_routes_to_a_user_owned_task_checkout(self):
        """A user worktree can land from main and keep its own branch and directory."""
        self.config.workflow.merge_mode = "local"
        self.config.workflow.auto_push = False
        self.config.workflow.cleanup_local_branches = True
        branch = gw.branch_name(self.parent)
        task_root = self.directory / "user task checkout"
        gw.git(self.root, "worktree", "add", "-b", branch, task_root, "main")
        self.dispatch("begin", self.parent.id, cwd=task_root)
        accepted = self.commit(task_root, "accepted.txt", "accepted work\n")
        self.validate(self.parent, task_root)
        self.dispatch("finish", self.parent.id, cwd=task_root)
        self.assertEqual(self.dispatch("land", self.parent.id, "inspect", cwd=task_root)["blockers"], [])

        landed = self.dispatch("land", self.parent.id, "merge")
        self.assertEqual(landed["checkout"], str(task_root))
        self.assertEqual(landed["state"], "Done")
        self.assertEqual(gw.current_branch(self.root), "main")
        self.assertEqual(gw.head_sha(self.root), accepted)
        self.assertEqual((self.root / "accepted.txt").read_text(), "accepted work\n")
        self.assertEqual(gw.current_branch(task_root), branch)
        self.assertEqual(gw.head_sha(task_root), accepted)
        self.assertIn("used by a worktree", landed["cleanup"]["local"]["reason"])

    def test_local_land_preserves_the_base_ref_during_a_detached_rebase(self):
        """Landing cannot advance an apparently free base that a rebase is still using."""
        self.config.workflow.merge_mode = "local"
        self.config.workflow.auto_push = False
        original = gw.head_sha(self.root)
        old = self.commit(self.root, "conflict.txt", "base work\n")
        alternate = self.directory / "alternate checkout"
        gw.git(self.root, "worktree", "add", "--detach", alternate, original)
        onto = self.commit(alternate, "conflict.txt", "different base work\n")
        target = Path(self.begin()["worktree"]["path"])
        accepted = self.commit(target, "accepted.txt", "accepted work\n")
        self.validate(self.parent, target)
        self.dispatch("finish", self.parent.id)

        with self.assertRaises(AgentBoxError):
            gw.git(self.root, "rebase", "--merge", onto)
        self.assertIsNone(gw.current_branch(self.root))
        self.assertTrue((git_dir(self.root) / "rebase-merge" / "head-name").is_file())
        with self.assertRaisesRegex(AgentBoxError, "rebase in progress.*Finish the Git operation"):
            gw.advance_local_base(target, "main", accepted, old)
        with self.assertRaisesRegex(AgentBoxError, "rebase in progress.*Finish the Git operation"):
            self.dispatch("land", self.parent.id, "merge")
        self.assertEqual(gw.local_branch_head(target, "main"), old)
        self.assertEqual(self.parent.state, "In review")

        gw.git(self.root, "rebase", "--abort")
        self.assertEqual(self.dispatch("land", self.parent.id, "merge")["integrated_head"], accepted)
        self.assertEqual(gw.head_sha(self.root), accepted)

    def test_parent_cleanup_preserves_a_done_child_during_plan_sync(self):
        """A running task operation retains the child checkout even without its work lock."""
        self.config.workflow.merge_mode = "local"
        self.config.workflow.auto_push = False
        self.config.workflow.cleanup_local_branches = True
        child = self.child()
        target = Path(self.begin(child.id)["worktree"]["path"])
        accepted = self.commit(target, "integrated.txt", "accepted work\n")
        self.validate(child, target)
        self.dispatch("finish", child.id, cwd=target)
        self.validate(self.parent, self.root)
        self.dispatch("finish", self.parent.id)

        with workflow_state.task_lock(target, child.id, "plan sync"):
            landed = self.dispatch("land", self.parent.id, "merge")
            kept, = landed["cleanup"]["descendants"]
            self.assertEqual(landed["state"], "Done")
            self.assertEqual(kept["worktree"]["status"], "preserved")
            self.assertIn("task 8 (plan sync)", kept["worktree"]["reason"])
            self.assertIn("workflow land 7 cleanup", kept["worktree"]["retry"])
            self.assertEqual(gw.head_sha(target), accepted)

            retried = self.dispatch("land", self.parent.id, "cleanup")
            self.assertEqual(retried["cleanup"]["descendants"][0]["worktree"]["status"], "preserved")

        retried = self.dispatch("land", self.parent.id, "cleanup")
        released, = retried["cleanup"]["descendants"]
        self.assertEqual(released["worktree"]["status"], "removed")
        self.assertEqual(released["local"]["status"], "deleted")
        self.assertFalse(target.exists())
        self.assertEqual(gw.head_sha(self.root), accepted)

    def test_land_cleanup_retries_failed_git_removal_without_a_new_merge(self):
        """A Git worktree lock preserves the integrated checkout until explicitly released."""
        self.config.workflow.merge_mode = "local"
        self.config.workflow.auto_push = False
        target = Path(self.begin()["worktree"]["path"])
        head = self.commit(target, "integrated", "accepted work")
        self.validate(self.parent, target)
        self.dispatch("finish", "7")
        gw.git(self.root, "worktree", "lock", "--reason", "hold checkout", target)

        landed = self.dispatch("land", "7", "merge")
        self.assertIn("locked", landed["cleanup"]["worktree"]["reason"])
        self.assertTrue(target.is_dir())
        gw.git(self.root, "worktree", "unlock", target)
        self.adapter.set_state.reset_mock()
        retried = self.dispatch("land", "7", "cleanup")
        self.assertEqual(retried["cleanup"]["worktree"]["status"], "removed")
        self.assertEqual(gw.head_sha(self.root), head)
        self.adapter.set_state.assert_not_called()

    def test_done_without_integration_keeps_the_managed_worktree(self):
        """A tracker Done state alone cannot authorize removal of a branch with unique commits."""
        self.config.workflow.merge_mode = "local"
        target = Path(self.begin()["worktree"]["path"])
        head = self.commit(target, "unmerged", "still only on the task branch")
        self.parent.state = "Done"

        result = self.dispatch("land", "7", "cleanup")

        outcome = result["cleanup"]["worktree"]
        self.assertEqual(outcome["status"], "preserved")
        self.assertIn("not integrated", outcome["reason"])
        self.assertIn("agent-box workflow land 7 cleanup", outcome["retry"])
        self.assertEqual(gw.head_sha(target), head)

    def test_main_git_add_never_stages_managed_worktree_as_a_gitlink(self):
        """Ordinary staging from the main checkout leaves the locally ignored worktree tree out of the index."""
        target = Path(self.begin()["worktree"]["path"])
        self.commit(target, "worktree-only", "belongs only to the task branch")
        (self.root / "intended").write_text("stage this file")

        gw.git(self.root, "add", "-A")

        self.assertEqual(gw.git(self.root, "diff", "--cached", "--name-only"), "intended")
        self.assertNotIn("160000", gw.git(self.root, "ls-files", "--stage"))
