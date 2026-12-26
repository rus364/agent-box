"""Refreshing managed instructions must not silently narrow a repository's tracker scope."""
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

from agent_box import completion, git_workflow as gw, project_commit, project_config, repo_binding
from agent_box.config import Config, TrackerConnection
from agent_box.errors import AgentBoxError
from agent_box.repo_binding import Binding, block_text, write_setup
from agent_box.tracker import cli
from workflow_fixtures import clone, origin_path, repository


class SetupScopeTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.directory = temp.name
        self.root = repository(self.directory)
        self.path = self.root / ".agent-box.json"
        self.config = Config()
        self.config.tracker.enabled = True
        self.config.workflow.enabled = True
        self.config.tracker.provider = "vikunja"
        self.config.tracker.connections["vikunja"] = TrackerConnection("https://tasks.example", "fixture")
        self.adapter = Mock()
        self.adapter.project.side_effect = lambda reference: {"id": int(reference)}
        self.adapter.lifecycle_report.return_value = []
        for patcher in (patch.object(cli, "effective_config", return_value=self.config),
                        patch.object(cli, "make_adapter", return_value=self.adapter),
                        patch.object(cli, "repository_root", return_value=self.root)):
            patcher.start()
            self.addCleanup(patcher.stop)

    def setup(self, *flags, project="12"):
        return cli.dispatch(cli.parser().parse_args(["setup", "--project", project, *flags]))

    def bind(self, recursive=True, server="https://tasks.example"):
        write_setup(self.root, Binding("vikunja", server, "12", recursive))

    def test_setup_checks_the_board_of_the_project_it_just_resolved(self):
        """Creating a second adapter for lifecycle checks used to repeat the project request."""
        from agent_box.tracker.github import GitHubAdapter
        from agent_box.tracker.jira import JiraAdapter
        from github_fixtures import FakeGitHub
        from test_tracker_jira import Fixture

        for provider, reference, adapter, client, method in (
                ("github", "octo/2", GitHubAdapter, FakeGitHub(), "graphql"),
                ("jira", "TEST", JiraAdapter, Fixture(), "request")):
            self.config.tracker.provider = provider
            self.config.tracker.connections[provider] = TrackerConnection(client.url, "fixture")

            def make(binding=None, provider=None):
                return adapter(client.url, "fixture", binding, client)

            with (self.subTest(provider=provider), patch.object(cli, "make_adapter", side_effect=make),
                  patch.object(client, method, wraps=getattr(client, method)) as calls):
                self.assertFalse(self.setup(project=reference)["lifecycle"][0]["problems"])
                self.assertEqual(calls.call_count, 1 if provider == "github" else 2)

    def test_tracker_only_setup_writes_the_binding_without_workflow_instructions(self):
        """Tracker-only users cannot follow workflow commands or use its uninstalled skills."""
        self.config.workflow.enabled = False
        claude = self.root / "CLAUDE.md"
        claude.write_bytes(b"Project rules\r\n")
        result = self.setup("--apply")
        self.assertEqual(result["written"], [str(self.path)])
        self.assertEqual(Binding.load(self.root).project, "12")
        self.assertFalse((self.root / "AGENTS.md").exists())
        self.assertEqual(claude.read_bytes(), b"Project rules\r\n")

    def test_local_setup_commits_only_binding_and_managed_blocks_and_leaves_origin_alone(self):
        """Explicit setup can start tracking the binding while preserving project and staged edits."""
        self.config.workflow.merge_mode = "local"
        agents = self.root / "AGENTS.md"
        claude = self.root / "CLAUDE.md"
        agents.write_bytes(b"Committed agent rules\n")
        claude.write_bytes(b"Committed Claude rules\n")
        gw.git(self.root, "add", "AGENTS.md", "CLAUDE.md")
        gw.git(self.root, "commit", "-m", "Project rules")
        gw.git(self.root, "push", "origin", "main")
        base = gw.head_sha(self.root)
        agents.write_bytes(b"Unstaged agent edits\r\n")
        (self.root / "unrelated").write_text("Staged\n")
        gw.git(self.root, "add", "unrelated")

        result = self.setup("--apply")

        self.assertEqual(result["commit"], gw.head_sha(self.root))
        self.assertFalse(result["published"])
        self.assertEqual(gw.git(self.root, "rev-parse", "HEAD^"), base)
        self.assertEqual(gw.git(self.root, "show", "-s", "--format=%s"), "chore: bind the project to agent-box")
        self.assertEqual(gw.changed_paths(self.root, base, "HEAD"), [".agent-box.json", "AGENTS.md", "CLAUDE.md"])
        self.assertEqual(gw.head_sha(origin_path(self.directory)), base)
        self.assertTrue(gw.git(self.root, "show", "HEAD:AGENTS.md", raw=True).endswith(b"Committed agent rules\n"))
        self.assertTrue(agents.read_bytes().endswith(b"Unstaged agent edits\r\n"))
        self.assertEqual(gw.git(self.root, "diff", "--cached", "--name-only"), "unrelated")
        self.assertIsNone(self.setup("--apply")["commit"])
        self.assertEqual(gw.head_sha(self.root), result["commit"])

    def test_github_setup_names_the_files_to_commit_on_a_branch(self):
        """Setup in GitHub mode leaves integration into the base to the project's PR workflow."""
        base = gw.head_sha(self.root)
        result = self.setup("--apply")
        self.assertEqual(result["commit_on_branch"], [str(self.path), str(self.root / "AGENTS.md")])
        self.assertEqual(gw.head_sha(self.root), base)

    def test_setup_preserves_an_editor_save_after_planning_and_rolls_back(self):
        """An edit after setup reads instructions must survive, with earlier setup writes rolled back."""
        self.config.workflow.merge_mode = "github"
        agents = self.root / "AGENTS.md"
        agents.write_bytes(b"Agent rules\r\n")
        claude = self.root / "CLAUDE.md"
        claude.write_bytes(b"Claude rules\n")
        plan = repo_binding.setup_content

        def save_after_planning(*args):
            content = plan(*args)
            claude.write_bytes(b"Concurrent editor save\r\n")
            return content

        with patch.object(repo_binding, "setup_content", side_effect=save_after_planning):
            with self.assertRaisesRegex(AgentBoxError, r"CLAUDE\.md changed.*retry"):
                self.setup("--apply")

        self.assertEqual(claude.read_bytes(), b"Concurrent editor save\r\n")
        self.assertEqual(agents.read_bytes(), b"Agent rules\r\n")
        self.assertFalse(self.path.exists())

    def test_setup_rollback_keeps_an_editor_save_made_after_the_write(self):
        """Undoing setup must not undo the user's later edit of a file that setup already wrote."""
        self.config.workflow.merge_mode = "github"
        agents = self.root / "AGENTS.md"
        agents.write_text("Agent rules\n")
        (self.root / "CLAUDE.md").write_text("Claude rules\n")
        write = repo_binding.atomic_write_text

        def fail_on_claude(path, *args):
            if path.name == "CLAUDE.md":
                raise OSError("No space left on device")
            rollback = path.read_text() != "Agent rules\n"
            write(path, *args)
            if not rollback:
                path.write_text("Saved after setup\n")

        with patch.object(repo_binding, "atomic_write_text", side_effect=fail_on_claude):
            with self.assertRaisesRegex(OSError, "No space left"):
                self.setup("--apply")
        self.assertEqual(agents.read_text(), "Saved after setup\n")
        self.assertFalse(self.path.exists())

    def test_new_local_setup_leaves_a_clean_checkout(self):
        """New generated project files are tracked together without a separate staging step."""
        self.config.workflow.merge_mode = "local"
        base = gw.head_sha(self.root)
        result = self.setup("--apply")
        self.assertEqual(result["commit"], gw.head_sha(self.root))
        self.assertEqual(gw.changed_paths(self.root, base, "HEAD"), [".agent-box.json", "AGENTS.md"])
        self.assertEqual(gw.git(self.root, "status", "--porcelain"), "")
        self.assertEqual(gw.head_sha(origin_path(self.directory)), base)

    def test_local_setup_writes_files_when_git_cannot_commit_them(self):
        """Git preconditions defer the commit while preserving setup, the index and every ref."""
        self.config.workflow.merge_mode = "local"
        origin = origin_path(self.directory)
        live = gw.head_sha(origin)
        cases = {
            "unborn": "no committed HEAD",
            "detached": "HEAD is detached",
            "task": "is a task branch",
            "staged": "Staged changes",
            "ignored": "Git ignores AGENTS.md",
            "identity": "identity",
            "merge": "merge in progress",
        }
        for case, reason in cases.items():
            with self.subTest(case=case):
                if case == "unborn":
                    root = Path(self.directory) / case
                    gw.git(None, "init", "-b", "main", root)
                    gw.git(root, "remote", "add", "origin", origin)
                else:
                    root = clone(self.directory, case)
                agents, claude = root / "AGENTS.md", root / "CLAUDE.md"
                agents.write_text("Project rules\n")
                claude.write_text("Claude rules\n")
                if case == "detached":
                    gw.git(root, "switch", "--detach")
                elif case == "task":
                    gw.git(root, "switch", "-c", "ab/12-task")
                elif case == "staged":
                    gw.git(root, "add", "AGENTS.md")
                elif case == "ignored":
                    (root / ".git/info/exclude").write_text("/AGENTS.md\n")
                elif case == "identity":
                    gw.git(root, "config", "--unset", "user.name")
                    gw.git(root, "config", "--unset", "user.email")
                elif case == "merge":
                    gw.git(root, "switch", "-c", "side")
                    gw.git(root, "commit", "--allow-empty", "-m", "Side change")
                    gw.git(root, "switch", "main")
                    gw.git(root, "merge", "--no-ff", "--no-commit", "side")
                head = gw.head_sha(root)
                refs = gw.git(root, "for-each-ref")
                index = root / ".git/index"
                before = index.read_bytes() if index.exists() else None

                with patch.object(cli, "repository_root", return_value=root):
                    result = self.setup("--apply")

                self.assertEqual(result["commit_on_branch"], result["written"])
                self.assertIn(reason, result["commit_deferred"])
                self.assertEqual(Binding.load(root).project, "12")
                self.assertEqual(agents.read_text(), block_text(repo_binding.AGENT_RULES, "workflow") + "\nProject rules\n")
                self.assertEqual(claude.read_text(), block_text("@AGENTS.md\n", "instructions") + "\nClaude rules\n")
                self.assertEqual(gw.head_sha(root), head)
                self.assertEqual(gw.git(root, "for-each-ref"), refs)
                self.assertEqual(index.read_bytes() if index.exists() else None, before)
                self.assertEqual(gw.head_sha(origin), live)

    def test_tracker_only_local_setup_falls_back_to_binding_only(self):
        """A deferred tracker-only setup must work without creating workflow instructions."""
        self.config.workflow.merge_mode = "local"
        self.config.workflow.enabled = False
        gw.git(self.root, "switch", "--detach")

        result = self.setup("--apply")

        self.assertEqual(result["commit_on_branch"], [str(self.path)])
        self.assertIn("detached", result["commit_deferred"])
        self.assertEqual(Binding.load(self.root).project, "12")
        self.assertFalse((self.root / "AGENTS.md").exists())

    def test_local_setup_fallback_still_refuses_unsafe_instruction_files(self):
        """A blocked commit gives setup no license to overwrite edits, malformed blocks or links."""
        self.config.workflow.merge_mode = "local"
        root = Path(self.directory) / "fresh"
        gw.git(None, "init", "-b", "main", root)
        agents = root / "AGENTS.md"
        malformed = "<!-- BEGIN AGENT-BOX workflow -->\n"
        edited = block_text("Old\n", "workflow").replace("Old", "User edit")
        with patch.object(cli, "repository_root", return_value=root):
            for reason, data in (("Malformed", malformed), ("User-edited", edited)):
                with self.subTest(reason=reason):
                    agents.write_text(data)
                    with self.assertRaisesRegex(AgentBoxError, reason):
                        self.setup("--apply")
                    self.assertEqual(agents.read_text(), data)
                    self.assertFalse((root / ".agent-box.json").exists())
            agents.unlink()
            agents.symlink_to("missing.md")
            with self.assertRaisesRegex(AgentBoxError, "Refusing to replace"):
                self.setup("--apply")
            self.assertTrue(agents.is_symlink())
            self.assertFalse((root / ".agent-box.json").exists())

    def test_local_setup_raises_reconciliation_failure_after_the_ref_advances(self):
        """Once the commit exists, setup must report partial reconciliation instead of rewriting files."""
        self.config.workflow.merge_mode = "local"
        base = gw.head_sha(self.root)
        with patch.object(project_commit, "write_shared_text", side_effect=OSError("Checkout write failed")):
            with self.assertRaisesRegex(AgentBoxError, "checkout reconciliation failed: Checkout write failed"):
                self.setup("--apply")
        self.assertEqual(gw.git(self.root, "rev-parse", "HEAD^"), base)
        self.assertFalse(self.path.exists())

    def test_explicit_local_setup_can_reinstall_an_older_guidance_block(self):
        """The automatic rollback guard must allow an explicit setup to select the installed version."""
        self.config.workflow.merge_mode = "local"
        agents = self.root / "AGENTS.md"
        older = "Old rules\n"
        for body in (older, "New rules\n"):
            agents.write_text(block_text(body, "workflow"))
            gw.git(self.root, "add", "AGENTS.md")
            gw.git(self.root, "commit", "-m", "Project guidance")

        with patch.object(repo_binding, "AGENT_RULES", older):
            result = self.setup("--apply")

        self.assertEqual(result["commit"], gw.head_sha(self.root))
        self.assertEqual(agents.read_text(), block_text(older, "workflow"))

    def test_setup_inside_a_session_names_the_settings_it_was_checked_against(self):
        """The host may use another tracker by now, so its next launch can reject this binding."""
        self.assertNotIn("note", self.setup("--apply"))
        with patch("agent_box.config.effective_config_source", return_value={"kind": "runtime"}):
            self.assertIn("this session's settings", self.setup("--apply")["note"])

    def test_setup_in_a_worktree_starts_from_the_inherited_project_file(self):
        """The new local file hides the main checkout's, so losing its scope or overrides would go unnoticed."""
        self.bind()
        data = project_config.load(self.path)
        data["workflow"] = {"sync": {"events": ["after"]}}
        project_config.save(self.path, data)
        task = self.root / "task"
        task.mkdir()
        with (patch.object(cli, "repository_root", return_value=task),
              patch("agent_box.workflow_state.managed_main_checkout", return_value=self.root)):
            self.setup("--apply")
        self.assertEqual(project_config.load(task / ".agent-box.json"), data)

    def test_refresh_preserves_recursive_scope_and_overrides_in_preview_and_apply(self):
        """Refreshing an old AGENTS block must keep access to child projects and their tasks."""
        self.bind()
        data = project_config.load(self.path)
        data["workflow"] = {"sync": {"events": ["after"]}}
        project_config.save(self.path, data)
        instructions = block_text("Old workflow instructions\n", "workflow") + "Project rules\n"
        (self.root / "AGENTS.md").write_text(instructions)
        self.assertTrue(self.setup()["binding"]["recursive"])
        self.assertEqual((self.root / "AGENTS.md").read_text(), instructions)
        self.assertTrue(self.setup("--apply")["binding"]["recursive"])
        self.assertTrue(Binding.load(self.root).recursive)
        self.assertEqual(project_config.load(self.path)["workflow"], data["workflow"])
        self.assertIn("ab-sync", (self.root / "AGENTS.md").read_text())
        self.assertTrue((self.root / "AGENTS.md").read_text().endswith("Project rules\n"))

    def test_explicit_flags_can_narrow_and_expand_the_same_binding(self):
        """Preserving omission must still allow the user to change scope deliberately."""
        self.bind()
        self.assertFalse(self.setup("--no-recursive", "--apply")["binding"]["recursive"])
        self.assertFalse(self.setup()["binding"]["recursive"])
        self.assertTrue(self.setup("--recursive", "--apply")["binding"]["recursive"])
        self.assertTrue(Binding.load(self.root).recursive)

    def test_new_or_different_binding_starts_at_the_root_only(self):
        """Recursion belongs to one tracker project, not whichever project setup selects next."""
        self.assertFalse(self.setup()["binding"]["recursive"])
        self.assertFalse(self.path.exists())
        self.bind()
        self.assertFalse(self.setup(project="13")["binding"]["recursive"])
        self.config.tracker.connections["vikunja"].url = "https://other.example"
        self.assertFalse(self.setup()["binding"]["recursive"])
        self.assertTrue(self.setup("--recursive")["binding"]["recursive"])
        self.assertEqual(Binding.load(self.root).server, "https://tasks.example")

    def test_equivalent_server_spelling_preserves_the_same_project_scope(self):
        """A hostname's casing or trailing slash is not a different tracker identity."""
        self.bind(server="https://TASKS.example/")
        self.assertTrue(self.setup()["binding"]["recursive"])

    def test_project_policy_without_a_binding_still_allows_initial_setup(self):
        """An existing project configuration need not already name a tracker."""
        self.path.write_text(json.dumps({"version": 2, "workflow": {"auto_push": False}}))
        self.assertFalse(self.setup("--apply")["binding"]["recursive"])
        self.assertFalse(project_config.load(self.path)["workflow"]["auto_push"])

    def test_invalid_existing_binding_is_not_silently_replaced(self):
        """An unreadable scope is not evidence that the user chose a root-only binding."""
        self.path.write_text('{"version":2,"tracker":{"project":"12","recursive":true}}')
        before = self.path.read_bytes()
        with self.assertRaisesRegex(AgentBoxError, "Incomplete repository binding"):
            self.setup("--apply")
        self.assertEqual(self.path.read_bytes(), before)

    def test_completion_offers_the_explicit_scope_flags(self):
        """The safe narrowing option must be discoverable through the same parser as setup."""
        _, choices = completion.COMMANDS["tracker"](["setup", "--"])
        self.assertTrue({"--recursive", "--no-recursive"} <= {name for name, _ in choices})

    def test_setup_leaves_absent_and_deliberately_removed_claude_file_absent(self):
        """A project may use AGENTS.md alone; refreshing setup must respect that choice."""
        claude = self.root / "CLAUDE.md"
        result = self.setup("--apply")
        self.assertNotIn(str(claude), result["written"])
        self.assertFalse(claude.exists())
        claude.write_text(block_text("@AGENTS.md\n", "instructions"))
        claude.unlink()
        self.setup("--apply")
        self.assertFalse(claude.exists())
        binding = Binding.load(self.root)
        before = self.path.read_bytes()
        binding.project = "13"
        written = write_setup(self.root, binding, instructions_only=True)
        self.assertNotIn(str(claude), written)
        self.assertFalse(claude.exists())
        self.assertEqual(self.path.read_bytes(), before)
        self.assertIn("ab-sync", (self.root / "AGENTS.md").read_text())

    def test_setup_keeps_existing_claude_import_and_user_text(self):
        """Projects that keep CLAUDE.md still receive the import without duplicate or lost text."""
        claude = self.root / "CLAUDE.md"
        original = b"Project Claude rules\r\n"
        claude.write_bytes(original)
        self.setup("--apply")
        maintained = claude.read_bytes()
        self.assertTrue(maintained.endswith(original))
        self.assertEqual(maintained.count(b"@AGENTS.md"), 1)
        self.setup("--apply")
        self.assertEqual(claude.read_bytes(), maintained)
        imported = b"@AGENTS.md\r\n" + original
        claude.write_bytes(imported)
        self.setup("--apply")
        self.assertEqual(claude.read_bytes(), imported)

    def test_setup_refuses_edited_claude_block_before_writing_other_files(self):
        """Skipping an absent Claude file must not weaken ownership checks on an existing one."""
        claude = self.root / "CLAUDE.md"
        modified = block_text("@AGENTS.md\n", "instructions").replace("@AGENTS.md", "Custom rule")
        claude.write_text(modified)
        with self.assertRaisesRegex(AgentBoxError, "User-edited block"):
            self.setup("--apply")
        self.assertEqual(claude.read_text(), modified)
        self.assertFalse(self.path.exists())
        self.assertFalse((self.root / "AGENTS.md").exists())

    def test_setup_refuses_dangling_claude_symlink_before_writing_other_files(self):
        """A dangling symlink is owned, not an absent file that setup may ignore or recreate."""
        claude = self.root / "CLAUDE.md"
        target = self.root / "absent-target"
        claude.symlink_to(target)
        with self.assertRaisesRegex(AgentBoxError, "Refusing to replace"):
            self.setup("--apply")
        self.assertTrue(claude.is_symlink())
        self.assertFalse(target.exists())
        self.assertFalse(self.path.exists())
        self.assertFalse((self.root / "AGENTS.md").exists())
