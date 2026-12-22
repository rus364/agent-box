"""Projects lazily adopt owned package guidance without overwriting user instructions."""
from codecs import BOM_UTF8
from contextlib import chdir
import errno
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from agent_box import (atomicio, config, git_workflow as gw, herdr, project_commit, project_config,
                       repo_binding, runtime, upgrades, workflow_behavior)
from agent_box.errors import AgentBoxError
from agent_box.launch_options import LaunchOptions
from agent_box.workspace import Workspace
from workflow_fixtures import clone, origin_path, repository


class RepositoryGuidanceTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = repository(self.tmp.name)
        self.path = self.root / "AGENTS.md"
        self.settings = config.Config()
        self.settings.workflow.enabled = True
        self.settings.workflow.merge_mode = "local"
        binding = repo_binding.Binding("github", "https://api.github.com", "fixture/1")
        self.root.joinpath(".agent-box.json").write_text(json.dumps(repo_binding.binding_document(self.root, binding)))
        p = patch.object(upgrades, "in_session", return_value=False)
        p.start()
        self.addCleanup(p.stop)

    def commit_instructions(self, *, push=True):
        gw.git(self.root, "add", "AGENTS.md", ".agent-box.json")
        gw.git(self.root, "commit", "-m", "Old guidance")
        if push:
            gw.git(self.root, "push", "origin", "main")
        return gw.head_sha(self.root)

    def test_launch_commits_leftover_block_and_publishes_no_user_changes(self):
        """A previous package's worktree-only refresh is recovered without staging project edits."""
        old = repo_binding.block_text("Old guidance\n", "workflow").encode()
        current = repo_binding.block_text(repo_binding.AGENT_RULES, "workflow").encode()
        self.path.write_bytes(BOM_UTF8 + old + b"Project rules\n")
        self.path.chmod(0o750)
        base = self.commit_instructions()
        working = BOM_UTF8 + current + b"Project rules edited\r\n"
        self.path.write_bytes(working)
        other = self.root / "staged"
        other.write_bytes(b"staged\n")
        gw.git(self.root, "add", "staged")
        other.write_bytes(b"unstaged\n")
        staged = gw.git(self.root, "ls-files", "--stage", "--", "staged")

        result = upgrades.repository_guidance(self.settings, self.root)

        self.assertEqual(result["status"], "updated")
        self.assertEqual(gw.git(self.root, "rev-parse", "HEAD^"), base)
        self.assertEqual(gw.git(self.root, "show", "-s", "--format=%s"),
                         "docs: sync agent-box workflow instructions")
        self.assertEqual(gw.git(self.root, "diff", "--name-only", base, "HEAD"), "AGENTS.md")
        self.assertEqual(gw.git(self.root, "show", "HEAD:AGENTS.md", raw=True),
                         BOM_UTF8 + current + b"Project rules\n")
        self.assertEqual(gw.git(self.root, "ls-tree", "HEAD", "AGENTS.md").split()[0], "100755")
        self.assertEqual(gw.head_sha(origin_path(self.tmp.name)), gw.head_sha(self.root))
        self.assertEqual(self.path.read_bytes(), working)
        self.assertEqual(self.path.stat().st_mode & 0o777, 0o750)
        self.assertEqual(gw.git(self.root, "ls-files", "--stage", "--", "staged"), staged)
        self.assertEqual(gw.git(self.root, "diff", "--cached", "--name-only"), "staged")
        self.assertEqual(other.read_bytes(), b"unstaged\n")

    def test_old_intact_block_updates_once_preserving_user_bytes_and_permissions(self):
        """A project first opened after global package apply still needs its own refresh."""
        self.path.write_bytes(b"User prefix\n" + repo_binding.block_text("Old package instructions\n", "workflow").encode()
                              + b"\nUser suffix\r\n")
        self.path.chmod(0o640)
        self.commit_instructions()
        result = upgrades.repository_guidance(self.settings, self.root)
        self.assertEqual(result["status"], "updated")
        self.assertIn("installed package", result["message"])
        data = self.path.read_bytes()
        self.assertIn(b"implementation or opening a review round", data)
        self.assertIn(b"workflow behavior --role coordinator", data)
        self.assertIn(b"Delegates follow their own role's behavior", data)
        self.assertTrue(data.startswith(b"User prefix\n"))
        self.assertTrue(data.endswith(b"\nUser suffix\r\n"))
        self.assertEqual(self.path.stat().st_mode & 0o777, 0o640)
        self.assertEqual(gw.git(self.root, "status", "--porcelain"), "")
        with patch.object(project_commit, "write_shared_text") as write, patch.object(gw, "_query_origin") as query:
            self.assertEqual(upgrades.repository_guidance(self.settings, self.root)["status"], "current")
        write.assert_not_called()
        query.assert_not_called()

    def test_refresh_recognizes_the_first_workflow_marker_after_a_utf8_bom(self):
        """An encoding signature must not strand old guidance or move into the project text."""
        tail = b"\r\nProject rules\r\n"
        self.path.write_bytes(BOM_UTF8 + repo_binding.block_text("Old rules\n", "workflow").encode() + tail)
        self.commit_instructions()
        result = upgrades.repository_guidance(self.settings, self.root)
        self.assertEqual(result["status"], "updated")
        current = repo_binding.block_text(repo_binding.AGENT_RULES, "workflow").encode()
        self.assertEqual(self.path.read_bytes(), BOM_UTF8 + current + tail)

    def test_setup_keeps_the_bom_before_existing_and_new_instruction_blocks(self):
        """Setup must leave the signature at byte zero across insertion and repeated verification."""
        claude = self.root / "CLAUDE.md"
        tail = b"Local rules\r\n"
        self.path.write_bytes(BOM_UTF8 + repo_binding.block_text("Old rules\n", "workflow").encode() + tail)
        claude.write_bytes(BOM_UTF8 + tail)
        binding = repo_binding.Binding.load(self.root)
        workflow = repo_binding.block_text(repo_binding.AGENT_RULES, "workflow").encode()
        include = repo_binding.block_text("@AGENTS.md\n", "instructions").encode()
        for _ in range(2):
            repo_binding.write_setup(self.root, binding, instructions_only=True)
            self.assertEqual(self.path.read_bytes(), BOM_UTF8 + workflow + tail)
            self.assertEqual(claude.read_bytes(), BOM_UTF8 + include + b"\n" + tail)

    def test_missing_block_is_restored_without_rewriting_binding_or_claude(self):
        """Only AGENTS guidance belongs to this lazy upgrade, not all repository setup."""
        self.path.write_text(repo_binding.block_text(repo_binding.AGENT_RULES, "workflow"))
        self.commit_instructions()
        self.path.write_text("User instructions\n")
        self.commit_instructions()
        binding = self.root.joinpath(".agent-box.json").read_bytes()
        result = upgrades.repository_guidance(self.settings, self.root)
        self.assertEqual(result["status"], "restored")
        self.assertTrue(self.path.read_text().endswith("User instructions\n"))
        self.assertEqual(self.root.joinpath(".agent-box.json").read_bytes(), binding)
        self.assertFalse(self.root.joinpath("CLAUDE.md").exists())

    def test_older_package_launch_keeps_the_guidance_published_by_a_newer_clone(self):
        """After both clones see the new base, an older package cannot publish its block again."""
        older_rules = "Previous package\n"
        self.path.write_text(repo_binding.block_text(older_rules, "workflow") + "Project rules\n")
        base = self.commit_instructions()
        newer = clone(self.tmp.name, "newer")
        older = clone(self.tmp.name, "older")

        runtime.prepare_repository_guidance(self.settings, Workspace(newer, newer), "codex", [])
        published = gw.head_sha(newer)
        self.assertEqual(gw.git(newer, "rev-parse", "HEAD^"), base)
        gw.git(older, "pull", "--ff-only")
        index = (older / ".git/index").read_bytes()
        with patch.object(repo_binding, "AGENT_RULES", older_rules), patch.object(runtime, "warn") as warn:
            runtime.prepare_repository_guidance(self.settings, Workspace(older, older), "codex", [])

        result = workflow_behavior.describe(self.settings, "coordinator")["startup_guidance"]
        self.assertEqual(result["status"], "warning")
        self.assertIn("newer workflow guidance. Update agent-box", result["message"])
        warn.assert_called_once_with(result["message"])
        self.assertEqual((older / ".git/index").read_bytes(), index)
        self.assertEqual((older / "AGENTS.md").read_bytes(), (newer / "AGENTS.md").read_bytes())
        self.assertEqual(gw.git(older, "status", "--porcelain"), "")
        self.assertEqual(gw.head_sha(older), published)
        self.assertEqual(gw.head_sha(origin_path(self.tmp.name)), published)

    def test_failed_history_read_defers_launch_without_publishing(self):
        """A history error cannot establish that the installed block is safe to commit."""
        old = repo_binding.block_text("Old rules\n", "workflow")
        self.path.write_text(old)
        base = self.commit_instructions()
        run = gw._run

        def failed_history(args, *positional, **kwargs):
            if args[:2] == ["git", "log"]:
                return subprocess.CompletedProcess(args, 128, "", "fatal: history is unavailable")
            return run(args, *positional, **kwargs)

        with patch.object(gw, "_run", side_effect=failed_history):
            result = upgrades.repository_guidance(self.settings, self.root)
        self.assertIn("Cannot read AGENTS.md history", result["message"])
        self.assertIn("history is unavailable", result["message"])
        self.assertEqual(gw.head_sha(self.root), base)
        self.assertEqual(gw.head_sha(origin_path(self.tmp.name)), base)
        self.assertEqual(self.path.read_text(), old)

    def test_edited_malformed_duplicate_and_symlinked_instructions_are_preserved(self):
        """Package updates cannot decide which manually changed instructions to discard."""
        block = repo_binding.block_text("old\n", "workflow")
        self.path.write_text(block)
        self.commit_instructions()
        for text in (block.replace("old\n", "user edit\n"), block + block,
                     "<!-- BEGIN AGENT-BOX workflow -->\nIncomplete\n"):
            self.path.write_text(text)
            report = upgrades.repository_guidance(self.settings, self.root)
            self.assertEqual(report["status"], "warning")
            self.assertEqual(self.path.read_text(), text)
        self.path.unlink()
        target = self.root / "outside.md"
        target.write_text("Keep me\n")
        self.path.symlink_to(target)
        self.assertEqual(upgrades.repository_guidance(self.settings, self.root)["status"], "warning")
        self.assertEqual(target.read_text(), "Keep me\n")

    def test_read_only_failure_returns_diagnostic_without_destroying_old_block(self):
        """A launch may continue, but neither user nor agent should assume guidance was refreshed."""
        old = repo_binding.block_text("old\n", "workflow")
        self.path.write_text(old)
        head = self.commit_instructions()
        mktemp = tempfile.TemporaryDirectory

        def read_only(*args, **kwargs):
            if kwargs.get("dir") == self.root:
                raise OSError(errno.EROFS, "Read-only file system")
            return mktemp(*args, **kwargs)

        with patch.object(project_commit.tempfile, "TemporaryDirectory", side_effect=read_only):
            result = upgrades.repository_guidance(self.settings, self.root)
        self.assertEqual(result["status"], "warning")
        self.assertEqual(gw.head_sha(self.root), head)
        self.assertEqual(gw.head_sha(origin_path(self.tmp.name)), head)
        self.assertEqual(self.path.read_text(), old)

    def test_disabled_unbound_and_immutable_sessions_never_refresh(self):
        """Old rendered runtimes must not downgrade a newer host's repository guidance."""
        with patch.object(repo_binding, "refresh_guidance") as refresh:
            self.settings.workflow.enabled = False
            self.assertIsNone(upgrades.repository_guidance(self.settings, self.root))
            self.settings.workflow.enabled = True
            with patch.object(upgrades, "in_session", return_value=True):
                self.assertIsNone(upgrades.repository_guidance(self.settings, self.root))
            self.root.joinpath(".agent-box.json").unlink()
            self.assertIsNone(upgrades.repository_guidance(self.settings, self.root))
        refresh.assert_not_called()

    def test_changed_file_between_read_and_write_is_not_overwritten(self):
        """An editor saving during refresh must not lose its content."""
        self.path.write_text(repo_binding.block_text("old\n", "workflow"))
        head = self.commit_instructions()
        build = project_commit._build_commit

        def changed(*args, **kwargs):
            self.path.write_text("Concurrent edit\n")
            return build(*args, **kwargs)

        with patch.object(project_commit, "_build_commit", side_effect=changed):
            with self.assertRaisesRegex(AgentBoxError, "changed during"):
                repo_binding.refresh_guidance(self.root, auto_push=True)
        self.assertEqual(self.path.read_text(), "Concurrent edit\n")
        self.assertEqual(gw.head_sha(self.root), head)
        self.assertEqual(gw.head_sha(origin_path(self.tmp.name)), head)

    def test_startup_notice_reaches_host_and_container_snapshots_and_policy_discovery(self):
        """A terminal warning alone cannot tell the agent why AGENTS changed."""
        self.path.write_text("Repository rules\n")
        self.commit_instructions()
        workspace = Workspace(self.root, self.root)
        with patch.object(repo_binding, "repository_root", return_value=self.root), patch.object(runtime, "warn"):
            runtime.prepare_repository_guidance(self.settings, workspace, "codex", [])
        for container in (False, True):
            destination = self.root / str(container)
            runtime.sync_tracker_runtime(self.settings, destination, container=container)
            with patch.dict(os.environ, {"AGENT_BOX_RUNTIME_CONFIG": str(destination / "config.json")}), \
                    patch.object(project_config, "load", return_value={}):
                report = workflow_behavior.describe(config.effective_config(), "coordinator")
            self.assertEqual(report["startup_guidance"]["status"], "restored")
            self.assertNotIn("workflow_guidance", self.settings.to_dict())

    def test_disposable_clone_is_clean_when_the_host_launch_reaches_the_agent(self):
        """Exercise the host launch before a stand-in executable observes the checkout."""
        self.path.write_text(repo_binding.block_text("Previous package\n", "workflow") + "Project rules\n")
        base = self.commit_instructions()
        target = clone(self.tmp.name)
        bin_dir = Path(self.tmp.name) / "bin"
        bin_dir.mkdir()
        provider = bin_dir / "claude"
        provider.write_text('#!/bin/sh\ntest -z "$(git status --porcelain)" && '
                            'test "$(git log -1 --format=%s)" = "docs: sync agent-box workflow instructions"\n')
        provider.chmod(0o755)
        with (chdir(target), patch.dict(os.environ, {"PATH": str(bin_dir) + os.pathsep + os.environ["PATH"]}),
              patch.object(runtime, "launch_config", return_value=self.settings),
              patch.object(runtime, "TRACKER_RUNTIME_DIR", Path(self.tmp.name) / "sessions")):
            self.assertEqual(runtime.host_main("claude", ["-p", "Fixture"], LaunchOptions(tmux=False)), 0)
        self.assertEqual(gw.git(target, "rev-parse", "HEAD^"), base)
        self.assertEqual(gw.head_sha(target), gw.head_sha(origin_path(self.tmp.name)))

    def test_staged_instructions_defer_without_changing_any_refs_or_index_bytes(self):
        """Staging the instruction file is a user's intent even when its block is outdated."""
        self.path.write_bytes(b"Original\n")
        base = self.commit_instructions()
        self.path.write_bytes(b"User changes\n")
        gw.git(self.root, "add", "AGENTS.md")
        index = self.root / ".git/index"
        before = index.read_bytes()
        self.assertIn("Staged changes", upgrades.repository_guidance(self.settings, self.root)["message"])
        self.assertEqual(index.read_bytes(), before)
        self.assertEqual(self.path.read_bytes(), b"User changes\n")
        self.assertEqual(gw.head_sha(self.root), base)
        self.assertEqual(gw.head_sha(origin_path(self.tmp.name)), base)

    def test_missing_git_identity_defers_and_uses_the_configured_identity_on_retry(self):
        """A background launch must neither guess an identity nor require interaction."""
        self.path.write_bytes(b"Original\n")
        base = self.commit_instructions()
        gw.git(self.root, "config", "--unset", "user.name")
        gw.git(self.root, "config", "--unset", "user.email")
        result = upgrades.repository_guidance(self.settings, self.root)
        self.assertIn("identity", result["message"].lower())
        self.assertEqual(self.path.read_bytes(), b"Original\n")
        self.assertEqual(gw.head_sha(self.root), base)
        self.assertEqual(gw.head_sha(origin_path(self.tmp.name)), base)
        gw.git(self.root, "config", "user.name", "Operator")
        gw.git(self.root, "config", "user.email", "operator@example.invalid")
        self.assertEqual(upgrades.repository_guidance(self.settings, self.root)["status"], "restored")
        self.assertEqual(gw.git(self.root, "show", "-s", "--format=%an <%ae>"), "Operator <operator@example.invalid>")

    def test_unpublished_local_commit_and_unreachable_origin_both_defer(self):
        """Publication must establish an equal live base without pushing prior local work."""
        self.path.write_bytes(b"Original\n")
        base = self.commit_instructions(push=False)
        origin = origin_path(self.tmp.name)
        live = gw.head_sha(origin)
        index = self.root / ".git/index"
        before = index.read_bytes()
        self.assertIn("live base differs", upgrades.repository_guidance(self.settings, self.root)["message"])
        gw.git(self.root, "remote", "set-url", "origin", str(self.root / "absent.git"))
        self.assertIn("Cannot establish origin", upgrades.repository_guidance(self.settings, self.root)["message"])
        self.assertEqual(index.read_bytes(), before)
        self.assertEqual(self.path.read_bytes(), b"Original\n")
        self.assertEqual(gw.head_sha(self.root), base)
        self.assertEqual(gw.head_sha(origin), live)

    def test_origin_ahead_and_server_rejection_preserve_the_checkout(self):
        """A live read or the push lease can stop publication before installing any local output."""
        self.path.write_bytes(b"Original\n")
        base = self.commit_instructions()
        origin = origin_path(self.tmp.name)
        index = self.root / ".git/index"
        before = index.read_bytes()
        other = clone(self.tmp.name)
        gw.git(other, "commit", "--allow-empty", "-m", "Origin advanced")
        gw.git(other, "push", "origin", "main")
        self.assertIn("live base differs", upgrades.repository_guidance(self.settings, self.root)["message"])
        gw.git(origin, "update-ref", "refs/heads/main", base)
        hook = origin / "hooks/pre-receive"
        hook.write_text("#!/bin/sh\nprintf '%s\\n' 'Rejected by https://fixture-user:fixture-secret@example.invalid/path' >&2\nexit 1\n")
        hook.chmod(0o755)
        rejection = upgrades.repository_guidance(self.settings, self.root)["message"]
        self.assertIn("pre-receive hook declined", rejection)
        self.assertIn("Rejected by <URL>", rejection)
        self.assertNotIn("fixture-user", rejection)
        self.assertNotIn("fixture-secret", rejection)
        self.assertEqual(index.read_bytes(), before)
        self.assertEqual(self.path.read_bytes(), b"Original\n")
        self.assertEqual(gw.head_sha(self.root), base)
        self.assertEqual(gw.head_sha(origin), base)

    def test_linked_base_worktree_skips_hooks_signing_and_updates_only_its_index(self):
        """A linked base has an independent index and must also support unattended refresh."""
        self.path.write_bytes(b"Original\n")
        base = self.commit_instructions()
        gw.git(self.root, "switch", "-c", "ab/1-task")
        linked = Path(self.tmp.name) / "base"
        gw.git(self.root, "worktree", "add", linked, "main")
        home_hooks = Path(self.tmp.name) / "hooks"
        home_hooks.mkdir()
        for name in ("pre-commit", "prepare-commit-msg", "reference-transaction", "pre-push", "gpg"):
            path = home_hooks / name
            path.write_text('#!/bin/sh\ntouch "$(dirname "$0")/ran"\nexit 1\n')
            path.chmod(0o755)
        gw.git(linked, "config", "core.hooksPath", home_hooks)
        gw.git(linked, "config", "commit.gpgSign", "true")
        gw.git(linked, "config", "push.gpgSign", "true")
        gw.git(linked, "config", "gpg.program", home_hooks / "gpg")
        task_index = self.root / ".git/index"
        before = task_index.read_bytes()
        self.assertEqual(upgrades.repository_guidance(self.settings, linked)["status"], "restored")
        self.assertEqual(gw.git(linked, "status", "--porcelain"), "")
        self.assertEqual(gw.head_sha(linked), gw.head_sha(origin_path(self.tmp.name)))
        self.assertEqual(gw.git(linked, "rev-parse", "refs/remotes/origin/main"), gw.head_sha(linked))
        self.assertFalse((home_hooks / "ran").exists())
        self.assertEqual(gw.head_sha(self.root), base)
        self.assertEqual(task_index.read_bytes(), before)
        self.assertEqual(self.path.read_bytes(), b"Original\n")

    def test_no_publication_or_origin_keeps_the_commit_local(self):
        """A configured local-only workflow can refresh an isolated repository as well."""
        self.path.write_bytes(b"Original\n")
        base = self.commit_instructions()
        self.settings.workflow.auto_push = False
        with patch.object(gw, "_query_origin") as query:
            self.assertEqual(upgrades.repository_guidance(self.settings, self.root)["status"], "restored")
        query.assert_not_called()
        self.assertEqual(gw.head_sha(origin_path(self.tmp.name)), base)
        gw.git(self.root, "remote", "remove", "origin")
        gw.git(self.root, "reset", "--hard", base)
        self.settings.workflow.auto_push = True
        self.assertEqual(upgrades.repository_guidance(self.settings, self.root)["status"], "restored")
        self.assertEqual(gw.git(self.root, "status", "--porcelain"), "")
        self.assertEqual(gw.head_sha(origin_path(self.tmp.name)), base)

    def test_moved_ref_wins_and_prevents_publication(self):
        """An independent move of the branch cannot be overwritten by the prepared commit."""
        self.path.write_bytes(b"Original\n")
        base = self.commit_instructions()
        tree = gw.git(self.root, "rev-parse", "HEAD^{tree}")
        moved = gw.git(self.root, "commit-tree", tree, "-p", base, "-m", "Concurrent update")
        transaction = gw._update_direct_ref

        def race(root, target, new, old, **kwargs):
            gw.git(root, "update-ref", target, moved, old)
            return transaction(root, target, new, old, **kwargs)

        with patch.object(gw, "_update_direct_ref", side_effect=race):
            self.assertIn("ref changed", upgrades.repository_guidance(self.settings, self.root)["message"])
        self.assertEqual(gw.head_sha(self.root), moved)
        self.assertEqual(gw.head_sha(origin_path(self.tmp.name)), base)
        self.assertEqual(self.path.read_bytes(), b"Original\n")

    def test_editor_save_at_exchange_is_preserved_and_reported_after_commit(self):
        """Even an atomic save after the last preflight should survive checkout reconciliation."""
        self.path.write_bytes(b"Original\n")
        base = self.commit_instructions()
        exchange = atomicio._exchange_files

        def race(staged, path):
            edit = path.with_name("edit.tmp")
            edit.write_bytes(b"Concurrent editor save\n")
            edit.replace(path)
            return exchange(staged, path)

        with patch.object(atomicio, "_exchange_files", side_effect=race):
            result = upgrades.repository_guidance(self.settings, self.root)
        self.assertIn("checkout reconciliation failed", result["message"])
        self.assertEqual(self.path.read_bytes(), b"Concurrent editor save\n")
        self.assertEqual(gw.git(self.root, "rev-parse", "HEAD^"), base)
        self.assertEqual(gw.git(self.root, "diff", "--cached", "--name-only"), "")

    def test_launch_retries_checkout_reconciliation_after_the_guidance_commit(self):
        """A failed checkout write can be retried without repeating the commit or losing user edits."""
        old = repo_binding.block_text("Old guidance\n", "workflow").encode()
        current = repo_binding.block_text(repo_binding.AGENT_RULES, "workflow").encode()
        self.path.write_bytes(old + b"Project rules\n")
        base = self.commit_instructions()
        self.settings.workflow.auto_push = True
        tail = b"Edited project rules\r\n"
        self.path.write_bytes(old + tail)
        with patch.object(project_commit, "write_shared_text", side_effect=OSError("Checkout write failed")):
            failure = upgrades.repository_guidance(self.settings, self.root)
        self.assertIn("checkout reconciliation failed", failure["message"])
        head = gw.head_sha(self.root)
        origin = origin_path(self.tmp.name)
        self.assertNotEqual(head, base)
        self.assertEqual(gw.head_sha(origin), head)
        self.assertEqual(self.path.read_bytes(), old + tail)
        index = self.root / ".git/index"
        staged = index.read_bytes()

        marker = self.root / ".git/MERGE_HEAD"
        marker.write_text(head + "\n")
        self.assertEqual(upgrades.repository_guidance(self.settings, self.root)["status"], "current")
        self.assertEqual(self.path.read_bytes(), old + tail)
        marker.unlink()
        with patch.object(project_commit, "write_shared_text", side_effect=OSError("Checkout write failed")):
            failure = upgrades.repository_guidance(self.settings, self.root)
        self.assertIn("reconciliation deferred: Checkout write failed", failure["message"])
        with patch.object(gw, "_query_origin") as query:
            runtime.prepare_repository_guidance(self.settings, Workspace(self.root, self.root), "codex", [])
        query.assert_not_called()

        report = workflow_behavior.describe(self.settings, "coordinator")["startup_guidance"]
        self.assertEqual(report["status"], "reconciled")
        self.assertIn("reconciled", report["message"])
        self.assertEqual(self.path.read_bytes(), current + tail)
        self.assertEqual(gw.head_sha(self.root), head)
        self.assertEqual(gw.head_sha(origin), head)
        self.assertEqual(index.read_bytes(), staged)
        self.assertEqual(upgrades.repository_guidance(self.settings, self.root)["status"], "current")

    def test_launch_finishes_an_interrupted_first_block_insertion(self):
        """A file that never had the block must not stay dirty after its commit succeeded without it."""
        self.path.write_text("Project rules\n")
        self.commit_instructions()
        with patch.object(project_commit, "write_shared_text", side_effect=OSError("Checkout write failed")):
            upgrades.repository_guidance(self.settings, self.root)
        self.assertEqual(self.path.read_text(), "Project rules\n")
        self.assertEqual(upgrades.repository_guidance(self.settings, self.root)["status"], "reconciled")
        self.assertEqual(gw.git(self.root, "status", "--porcelain", "--", "AGENTS.md"), "")

        self.path.write_text("Project rules\n")
        alternate = self.root / ".git/alternate-index"
        alternate.write_bytes((self.root / ".git/index").read_bytes())
        gw.git(self.root, "add", "AGENTS.md")
        for env in ({}, {"GIT_INDEX_FILE": str(alternate)}):
            with self.subTest(env=env), patch.dict(os.environ, env):
                self.assertEqual(upgrades.repository_guidance(self.settings, self.root)["status"], "current")
                self.assertEqual(self.path.read_text(), "Project rules\n", "a staged removal belongs to the user")

    def test_detached_task_busy_and_github_launches_leave_guidance_unchanged(self):
        """Only an idle, checked-out local base receives launch-time commits."""
        self.path.write_bytes(b"Original\n")
        base = self.commit_instructions()
        gw.git(self.root, "switch", "--detach")
        self.assertIn("local base checkout", upgrades.repository_guidance(self.settings, self.root)["message"])
        gw.git(self.root, "switch", "-c", "ab/1-task")
        self.assertIn("local base checkout", upgrades.repository_guidance(self.settings, self.root)["message"])
        gw.git(self.root, "switch", "main")
        marker = self.root / ".git/MERGE_HEAD"
        marker.write_text(base + "\n")
        self.assertIn("merge in progress", upgrades.repository_guidance(self.settings, self.root)["message"])
        marker.unlink()
        self.settings.workflow.merge_mode = "github"
        with patch.object(gw, "_query_origin") as query:
            self.assertIsNone(upgrades.repository_guidance(self.settings, self.root))
        query.assert_not_called()
        self.assertEqual(gw.head_sha(self.root), base)
        self.assertEqual(gw.head_sha(origin_path(self.tmp.name)), base)
        self.assertEqual(self.path.read_bytes(), b"Original\n")

    def test_untracked_guidance_ignored_binding_and_non_git_directory_stay_untouched(self):
        """A launch never starts tracking guidance or uses an ignored local binding."""
        base = gw.head_sha(self.root)
        self.path.write_bytes(b"Untracked\n")
        self.assertIsNone(upgrades.repository_guidance(self.settings, self.root))
        self.assertEqual(self.path.read_bytes(), b"Untracked\n")
        gw.git(self.root, "add", "AGENTS.md")
        gw.git(self.root, "commit", "-m", "Track guidance only")
        (self.root / ".git/info/exclude").write_text(".agent-box.json\n")
        self.assertIsNone(upgrades.repository_guidance(self.settings, self.root))
        non_git = Path(self.tmp.name) / "nongit"
        non_git.mkdir()
        (non_git / ".agent-box.json").write_bytes((self.root / ".agent-box.json").read_bytes())
        self.assertIsNone(upgrades.repository_guidance(self.settings, non_git))
        self.assertFalse((non_git / "AGENTS.md").exists())
        self.assertEqual(gw.head_sha(origin_path(self.tmp.name)), base)

    def test_help_doctor_and_shell_do_not_repair_repository_files(self):
        """Read-only management invocations must not turn into implicit setup."""
        with patch.object(upgrades, "repository_guidance") as refresh:
            for agent, rest in (("codex", ["--help"]), ("claude", ["--version"]), ("doctor", []), ("shell", [])):
                runtime.prepare_repository_guidance(self.settings, Workspace(self.root, self.root), agent, rest)
        refresh.assert_not_called()

    def test_desktop_provider_recovery_does_not_apply_repository_guidance(self):
        """An automatic replacement resumes its interaction even when setup was skipped initially."""
        with (patch.object(herdr, "recovering", return_value=True),
              patch.object(upgrades, "repository_guidance") as refresh):
            runtime.prepare_repository_guidance(self.settings, Workspace(self.root, self.root), "codex",
                                                ["resume", "12345678-abcd-1234-abcd-123456789012"])
        refresh.assert_not_called()
