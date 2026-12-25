"""Review rounds: one neutral input, attempts spent only by verdicts, and results bound to their round."""
import copy
import errno
import fcntl
import hashlib
import json
import os
import re
import signal
import shlex
import shutil
import stat
import subprocess
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier, Event
from unittest.mock import patch

from agent_box import git_workflow as gw
from agent_box import project_config, provider_runner
from agent_box import runtime, workflow
from agent_box import workflow_state
from agent_box.config import BalanceConfig, WorkflowConfig
from agent_box.errors import AgentBoxError
from agent_box.repo_binding import Binding
from agent_box.review_navigation import reconstruct_patch, unescape_bytes
from agent_box.tracker.core import Task
from test_workflow_text_delivery import required_reading
from workflow_fixtures import (BINDING, WorkflowCase, answer, candidate, install_profiles, managed_runner, repository,
                               routing_session, selected_route)

LUNA_SPAWN_FLAGS = ("--project-native", "gpt-6-luna", "max")


def package(payload):
    """A round's manifest and every file it names, as a reviewer would reach them from the handoff."""
    manifest_path = Path(payload["manifest"]["path"])
    manifest = json.loads(manifest_path.read_text())
    return manifest, [manifest_path, *(Path(item["path"]) for item in manifest["artifacts"].values()),
                      *(Path(item["artifact_path"]) for item in manifest["repository_instructions"])]


def assert_bounded_page(test, data):
    lines = data.splitlines(keepends=True)
    test.assertLessEqual(len(data), 8192)
    test.assertLessEqual(len(lines), 150)
    test.assertLessEqual(max(map(len, lines)), 1000)
    test.assertRegex(data, rb"(?m)^(?:[0-9]+\t)?--- END PAGE \(lines 1\.\.[0-9]+\) ---\n")
    data.decode("utf-8")


def bounded_entry(test, navigation):
    entry = Path(navigation["entry"])
    pages = sorted(entry.parent.glob("*.txt"))
    test.assertIn(entry, pages)
    test.assertEqual(len(pages), navigation["pages"])
    for page in pages:
        with test.subTest(page=page.name):
            assert_bounded_page(test, page.read_bytes())
            test.assertEqual(stat.S_IMODE(page.stat().st_mode), 0o400)
    return entry


def join_fragments(test, pages, label):
    prefix = label + b":"
    fragments = [row.removeprefix(prefix).split(b"\t", 1)
                 for page in pages for row in page.read_bytes().splitlines() if row.startswith(prefix)]
    test.assertGreater(len(fragments), 1)
    display = bytearray()
    for index, (offset, data) in enumerate(fragments):
        expected = str(len(display)).encode()
        if index < len(fragments) - 1:
            expected += b"+"
        test.assertEqual(offset, expected)
        data.decode("utf-8")
        display.extend(data)
    return bytes(display)


def payload_of(prompt):
    return json.JSONDecoder().raw_decode(prompt.split("Delegation handoff:\n", 1)[1])[0]


def committed_scope(root):
    return {"head": gw.head_sha(root), "base_head": gw.base_commit(root, "main")}


def timeout(*args, **kwargs):
    raise provider_runner.ProviderFailure("mock timeout", "timeout")


class ReviewWorkflowTests(WorkflowCase):

    def setUp(self):
        super().setUp()
        self.config.workflow.review.policy = "always"

    def test_local_replacements_cannot_change_review_evidence_or_its_recorded_fork(self):
        """A local alternate tree must not earn acceptance for the original commit at the same ID."""
        from agent_box import role_tools
        base = gw.head_sha(self.root)
        (self.root / "actual").write_text("original change\n")
        gw.git(self.root, "add", "actual")
        gw.git(self.root, "commit", "-m", "Task")
        head = gw.head_sha(self.root)
        empty = gw.git(self.root, "commit-tree", base + "^{tree}", "-p", base, "-m", "Hidden change")
        gw.git(self.root, "replace", head, empty)
        self.assertEqual(subprocess.check_output(["git", "diff", base, head], cwd=self.root), b"")
        self.run_workflow("validate", "1", "--", "git", "cat-file", "-e", "HEAD:actual")
        opened = self.native_round()
        manifest, _ = package(payload_of(self.delegation_input(opened).read_text()))
        artifacts = manifest["artifacts"]
        self.assertIn("actual", Path(artifacts["changed-paths.txt"]["path"]).read_text())
        self.assertIn("+original change", Path(artifacts["full.diff"]["path"]).read_text())
        self.assertIn("original change", role_tools.history(self.root, dict(entry="actual"), review_head=head))
        # Changing local ancestry during the round must not move the recorded fork.
        unrelated = gw.git(self.root, "commit-tree", "HEAD^{tree}", "-m", "No parent")
        gw.git(self.root, "replace", "-f", head, unrelated)
        (self.root / ".git/info").mkdir(exist_ok=True)
        (self.root / ".git/info/grafts").write_text(head + "\n")
        self.assertEqual(gw.base_commit(self.root, "main"), base)
        self.assertEqual(self.native_result()["reconciliation"]["status"], "applied")
        self.assertEqual(gw.git(self.root, "rev-parse", "refs/replace/" + head), unrelated)

    def test_checkout_matching_only_a_replacement_tree_is_dirty_for_review(self):
        """An apparently clean replacement checkout lacks the code being submitted."""
        base = gw.head_sha(self.root)
        (self.root / "actual").write_text("change\n")
        gw.git(self.root, "add", "actual")
        gw.git(self.root, "commit", "-m", "Task")
        empty = gw.git(self.root, "commit-tree", base + "^{tree}", "-p", base, "-m", "Empty")
        gw.git(self.root, "replace", "HEAD", empty)
        subprocess.run(["git", "read-tree", "--reset", "-u", "HEAD"], cwd=self.root, check=True)
        self.assertEqual(subprocess.check_output(["git", "status", "--porcelain"], cwd=self.root), b"")
        with self.assertRaisesRegex(AgentBoxError, "clean working tree"):
            self.native_round()

    def test_private_change_blocks_both_review_backends_before_writing_a_patch(self):
        """A deleted login still appears in a patch, including the old side of a rename."""
        old, new = self.root / "original\nlogin", self.root / "renamed login"
        old.write_text("synthetic-only\n")
        gw.git(self.root, "add", ".")
        gw.git(self.root, "commit", "-m", "Before review")
        gw.git(self.root, "branch", "-f", "main", "HEAD")
        old.rename(new)
        gw.git(self.root, "add", "-A")
        gw.git(self.root, "commit", "-m", "Relocate")
        for operation, credential in (("from", old), ("to", new), ("delete", old)):
            if operation == "delete":
                gw.git(self.root, "rm", new.name)
                gw.git(self.root, "commit", "-m", "Remove")
            for launch in ("--managed", "--native"):
                with (self.subTest(operation=operation, launch=launch), patch.dict(os.environ, CODEX_AUTH_PATH=str(credential)),
                      patch.object(workflow, "atomic_write_file", wraps=workflow.atomic_write_file) as write,
                      patch.object(workflow, "run") as run):
                    with self.assertRaisesRegex(AgentBoxError, "private integration path"):
                        self.run_workflow("review", "1", launch)
                    run.assert_not_called()
                    self.assertFalse(any(call.args[0].name == "full.diff" for call in write.call_args_list))
                    self.assertEqual(self.budget()["used"], 0)
                    self.assertNotIn("pending", workflow.read_review_state(self.root, BINDING, self.task))

    def test_alternate_homes_do_not_expose_default_credentials_or_their_deletions(self):
        """Starting with redirected accounts cannot declassify the inactive defaults in a dotfiles repo."""
        from agent_box import paths, role_tools
        home = self.root
        names = [".codex/auth.json", ".claude/.credentials.json", ".config/agent-box/config.json",
                 "xdg/agent-box/config.json", "data/agent-box/runtime/notify.json",
                 "other-codex/auth.json", "other-claude/.credentials.json",
                 ".freehand/auth.json", "staged-freehand/auth.json", "staged-freehand/sessions/id"]
        for name in names:
            file = home / name
            file.parent.mkdir(parents=True, exist_ok=True)
            file.write_text("synthetic-only " + name)
        gw.git(home, "add", "-f", *names)
        gw.git(home, "commit", "-m", "Profiles")
        gw.git(home, "branch", "-f", "main", "HEAD")
        with (patch.object(paths, "HOST_HOME", home), patch.object(paths, "XDG_CONFIG_HOME", home / "xdg"),
              patch.object(paths, "XDG_DATA_HOME", home / "data"),
              patch.object(paths, "DEFAULT_CODEX_HOME", home / ".codex"),
              patch.object(paths, "DEFAULT_CLAUDE_HOME", home / ".claude"),
              patch.object(paths, "CODEX_HOME", home / "other-codex"),
              patch.object(paths, "CLAUDE_HOME", home / "other-claude"),
              patch.object(paths, "FREEHAND_HOME", home / ".freehand"),
              patch.dict(os.environ, AGENT_BOX_CONFIG_DIR=str(home / "settings"), FREEHAND_HOME="staged-freehand")):
            private = workflow.private_inputs(home, self.config)
            for name in names:
                with self.subTest(path=name), self.assertRaises(ValueError):
                    role_tools.file_tool(home, [], "inspect_path", {"path": name}, protected=private)
            gw.git(home, "rm", *names)
            gw.git(home, "commit", "-m", "Remove profiles")
            private = workflow.private_inputs(home, self.config)
            for name in names:
                self.assertTrue(workflow.private_input(home / name, private), name)
            self.assertNotIn("synthetic-only", role_tools.history(home, {"commit": gw.head_sha(home)}, protected=private))
            with self.assertRaisesRegex(AgentBoxError, "private integration path"):
                self.native_round()

    def test_case_aliases_stay_private_after_the_login_files_disappear(self):
        """Historical aliases can outlive both the account and its case-insensitive mount."""
        from agent_box import role_tools
        names = ("Config.yaml", "КЛЮЧИ/login", "Strasse.yml", "office/login", "Straße.yml.bak")
        self.config.box.env.set = dict(MINIMAX_DATA_DIR=str(self.root).swapcase(), GH_CONFIG_DIR=str(self.root / "oﬃce"),
                                       KUBECONFIG=os.pathsep.join(str(self.root / name) for name in
                                                                 ("ключи/login", "straße.yml", "STRASSE.yml.bak")))
        for name in names:
            file = self.root / name
            file.parent.mkdir(exist_ok=True)
            file.write_text("synthetic-only " + name)
        gw.git(self.root, "add", "-f", *names)
        gw.git(self.root, "commit", "-m", "Logins")
        gw.git(self.root, "branch", "-f", "main", "HEAD")
        head = gw.head_sha(self.root)
        gw.git(self.root, "rm", *names)
        gw.git(self.root, "commit", "-m", "Removed")
        private = workflow.private_inputs(self.root, self.config)
        for name in names:
            with self.subTest(name=name), self.assertRaises(ValueError):
                role_tools.history(self.root, {"entry": name}, review_head=head, protected=private)
        for revision in (head, gw.head_sha(self.root)):
            text = role_tools.history(self.root, {"commit": revision}, protected=private)
            self.assertNotIn("synthetic-only", text)
        with self.assertRaisesRegex(AgentBoxError, "private integration path"):
            self.native_round()

    def test_an_instruction_alias_cannot_read_a_private_inode_or_a_private_directory(self):
        """Simulate lookup aliases whose filesystem spelling differs from Unicode case folding."""
        directory = self.root / "ordinary"
        directory.mkdir()
        file = directory / "readme"
        file.write_text("synthetic-only")
        (self.root / "AGENTS.md").write_text("@ordinary/readme\n")
        private = self.root / "protected"
        original = os.lstat
        for alias in (file, directory):
            def lookup(path, **kwargs):
                return original(alias if path == private else path, **kwargs)
            with (self.subTest(alias=alias), patch.object(os, "lstat", side_effect=lookup),
                  self.assertRaisesRegex(AgentBoxError, "private integration path")):
                workflow.repository_instruction_evidence(self.root, private={private})

    def test_box_only_credentials_cannot_enter_a_review_or_its_instruction_imports(self):
        """A workflow launched from a plain shell must still respect the box's integration paths."""
        login = self.root / "integration"
        login.write_text("synthetic-only\n")
        self.config.box.env.set = {"KUBECONFIG": str(login)}
        gw.git(self.root, "add", "integration")
        gw.git(self.root, "commit", "-m", "Fixture")
        for launch in ("--managed", "--native"):
            with self.subTest(launch=launch), self.assertRaisesRegex(AgentBoxError, "private integration path"):
                self.run_workflow("review", "1", launch)
        gw.git(self.root, "branch", "-f", "main", "HEAD")
        (self.root / "alias").write_bytes(login.read_bytes())
        gw.git(self.root, "add", "alias")
        gw.git(self.root, "commit", "-m", "Copy")
        with self.assertRaisesRegex(AgentBoxError, "private integration content"):
            self.native_round()
        (self.root / "AGENTS.md").write_text("@integration\n")
        with self.assertRaisesRegex(AgentBoxError, "private integration path"):
            workflow.repository_instruction_evidence(self.root, config=self.config)
        self.assertEqual(self.budget()["used"], 0)

    def test_private_blob_on_a_sibling_branch_stays_out_of_history_and_review(self):
        """An unchanged credential copy can cross branches without a rename in either history."""
        from agent_box import role_tools
        login = self.root / "strasse.yml"
        configured = self.root / "straße.yml"
        self.config.box.env.set = {"KUBECONFIG": str(configured)}
        branch = gw.git(self.root, "branch", "--show-current")
        gw.git(self.root, "switch", "-c", "account")
        login.write_text("synthetic-only\n")
        gw.git(self.root, "add", login.name)
        gw.git(self.root, "commit", "-m", "Login")
        data = login.read_bytes()
        gw.git(self.root, "switch", branch)
        (self.root / "alias").write_bytes(data)
        gw.git(self.root, "add", "alias")
        gw.git(self.root, "commit", "-m", "Copy")
        head = gw.head_sha(self.root)
        with self.assertRaisesRegex(AgentBoxError, "private integration content"):
            self.native_round()
        self.assertNotIn("synthetic-only", role_tools.history(self.root, {"commit": head}, protected=[configured]))
        with self.assertRaises(ValueError):
            role_tools.history(self.root, {"entry": "alias"}, review_head=head, protected=[configured])

    def test_removed_profile_is_private_in_review_evidence_and_history_without_a_live_directory(self):
        """A removed native login must not become readable through the patch or the old tree."""
        from agent_box import paths, role_tools
        home = self.root / "home[1]"
        account = home / ".minimax-inactive"
        (account / "auth").mkdir(parents=True)
        login = account / "auth/auth.json"
        login.write_text("synthetic-only")
        gw.git(self.root, "add", ".")
        gw.git(self.root, "commit", "-m", "Initial account")
        gw.git(self.root, "branch", "-f", "main", "HEAD")
        initial = gw.head_sha(self.root)
        gw.git(self.root, "rm", "-r", "--", str(account))
        self.assertFalse(account.exists())
        project = home / "repo/.minimax"
        project.mkdir(parents=True)
        (project / "hooks.json").write_text("project-settings")
        gw.git(self.root, "add", ".")
        gw.git(self.root, "commit", "-m", "Remove profile")
        with patch.object(paths, "MCODE_PROFILES_HOME", home):
            with self.assertRaisesRegex(AgentBoxError, "private integration path"):
                self.native_round()
            self.assertEqual(self.budget()["used"], 0)
            with self.assertRaises(ValueError):
                role_tools.history(self.root, dict(entry=str(login.relative_to(self.root))), review_head=initial)
            for commit in (initial, gw.head_sha(self.root)):
                diff = role_tools.history(self.root, dict(commit=commit))
                self.assertNotIn("synthetic-only", diff)
                self.assertIn(commit, diff)
            self.assertIn("project-settings", diff)
            # A named profile's wildcard can hide the path in log while
            # failing to identify the same blob in a later, unrelated patch.
            gw.git(self.root, "branch", "-f", "main", "HEAD")
            (self.root / "copy").write_text("synthetic-only")
            gw.git(self.root, "add", "copy")
            gw.git(self.root, "commit", "-m", "Restore as ordinary file")
            copied = gw.head_sha(self.root)
            self.assertNotIn("synthetic-only", role_tools.history(self.root, dict(commit=copied)))
            with self.assertRaises(ValueError):
                role_tools.history(self.root, dict(entry="copy"), review_head=copied)
            with self.assertRaisesRegex(AgentBoxError, "private integration content"):
                self.native_round()
            login.parent.mkdir(parents=True)
            login.write_text("new login")
            with self.assertRaises(ValueError):
                role_tools.file_tool(self.root, [], "inspect_path", dict(path=login))
            with self.assertRaises(ValueError):
                role_tools.file_tool(self.root, [], "move_file",
                                     dict(path=project / "hooks.json", destination=account / "new"), ["."])

    def test_instruction_imports_cannot_copy_git_metadata_or_past_workflow_pages(self):
        """Inline roles and paged reviewers must apply the same exclusions as scoped tools."""
        state = workflow.WORKFLOW_STATE / workflow_state.family_directory(self.root) / "review-inputs/earlier"
        state.parent.mkdir(parents=True)
        state.write_text("previous report")
        separate = self.root / "relocated"
        gw.git(self.root, "init", "-q", "--separate-git-dir", str(separate), "nested")
        imported = self.root / "instructions"
        (self.root / "AGENTS.md").write_text("@instructions\n")
        for entry in (".git/config", "nested/.git", "relocated/config", str(state)):
            imported.write_text("@" + entry + "\n")
            for reading in (True, False):
                with self.subTest(entry=entry, reading=reading), self.assertRaisesRegex(AgentBoxError, "private integration path"):
                    workflow.repository_instruction_evidence(self.root, reading=reading)
        alias = self.root / "alias"
        alias.hardlink_to(self.root / ".git/config")
        imported.write_text("@alias\n")
        with self.assertRaisesRegex(AgentBoxError, "hard link"):
            workflow.repository_instructions(self.root)

    def test_private_instructions_cannot_reintroduce_an_unchanged_credential(self):
        """The required instruction pages and inline roles share the same exclusion."""
        login = self.root / "account"
        login.write_text("synthetic-only")
        (self.root / "AGENTS.md").write_text("Read @account\n")
        with patch.dict(os.environ, CODEX_AUTH_PATH=str(login)):
            for reading in (True, False):
                with self.assertRaisesRegex(AgentBoxError, "private integration path"):
                    workflow.repository_instruction_evidence(self.root, reading=reading)

    def test_submodule_patches_show_the_gitlink_without_inlining_private_source(self):
        """Local diff.submodule configuration must not enlarge the assigned repository."""
        from agent_box import role_tools
        sub = self.root / "child"
        gw.git(self.root, "init", "-q", "child")
        gw.git(self.root, "config", "diff.submodule", "diff")
        for value in ("before", "after"):
            (sub / "login").write_text(f"synthetic-{value}\n")
            gw.git(sub, "add", ".")
            gw.git(sub, "-c", "user.name=Test", "-c", "user.email=test@example.org", "commit", "-m", value)
            gw.git(self.root, "add", "child")
            gw.git(self.root, "commit", "-m", "Change gitlink")
            if value == "before":
                gw.git(self.root, "branch", "-f", "main", "HEAD")
        self.assertIn("synthetic-after", gw.git(self.root, "diff", "main...HEAD"))
        gw.git(self.root, "config", "diff.ignoreSubmodules", "all")
        with patch.dict(os.environ, CODEX_AUTH_PATH=str(sub / "login")):
            opened = self.native_round()
            payload = payload_of(self.delegation_input(opened).read_text())
            self.assertIn("1 file changed", payload["change_summary"])
            manifest, _ = package(payload)
            evidence = Path(manifest["artifacts"]["full.diff"]["path"]).read_text()
            history = role_tools.history(self.root, dict(commit=gw.head_sha(self.root)), protected=[sub / "login"])
            for text in (evidence, history):
                self.assertNotIn("synthetic-", text)
                self.assertIn("Subproject commit " + gw.head_sha(sub), text)
            self.native_result()

    def test_receipt_write_refusal_preserves_the_round_and_never_calls_the_reviewer(self):
        """A private stream fallback is useful only when the verdict can be saved."""
        from agent_box import review_results
        for launch in ("--managed", "--native"):
            with self.subTest(launch=launch), patch.object(review_results.tempfile, "NamedTemporaryFile",
                                                          side_effect=PermissionError("receipt unavailable")), \
                    patch.object(workflow, "run") as reviewer, self.assertRaisesRegex(PermissionError, "receipt unavailable"):
                self.run_workflow("review", "1", launch)
            reviewer.assert_not_called()
            self.assertIsNone(workflow.read_review_state(self.root, BINDING, self.task).get("pending"))

    def test_result_lock_refusal_precedes_provider_and_retirement_of_acceptance(self):
        """Writable receipt files alone cannot guarantee result ingestion when its lock is protected."""
        saved = {"head": gw.head_sha(self.root), "review": {"verdict": "PASS"}}
        workflow.save_evidence(self.root, self.task, saved)
        before = workflow.read_evidence(self.root, self.task)
        original = os.open
        def open_lock(path, flags, *args, **kwargs):
            if Path(path).name.startswith("review-result-") and flags & os.O_ACCMODE != os.O_RDONLY:
                raise PermissionError("result lock is read-only")
            return original(path, flags, *args, **kwargs)
        with patch.object(os, "open", side_effect=open_lock), patch.object(workflow, "run") as run, \
                self.assertRaisesRegex(PermissionError, "result lock is read-only"):
            self.run_workflow("review", "1", "--managed")
        run.assert_not_called()
        self.assertEqual(workflow.read_evidence(self.root, self.task), before)
        self.assertIsNone(workflow.read_review_state(self.root, BINDING, self.task).get("pending"))

    def test_budget_denial_keeps_the_previous_pass_without_starting_a_reviewer(self):
        """A host may allow evidence and receipt writes while protecting the review budget."""
        with patch.object(workflow, "run", return_value=answer()):
            self.run_workflow("review", "1", "--managed")
        prior = workflow.read_evidence(self.root, self.task)
        budget = workflow.read_review_state(self.root, BINDING, self.task)
        self.assertEqual(prior["review"]["verdict"], "PASS")
        for mode in ("--native", "--managed"):
            with self.subTest(mode=mode), routing_session("claude"), \
                    patch.object(workflow, "save_review_state", side_effect=OSError(errno.EROFS, "budget is read-only")), \
                    patch.object(workflow, "run") as run, \
                    self.assertRaisesRegex(AgentBoxError, "protected acceptance evidence and budget"):
                self.run_workflow("review", "1", mode)
            self.assertEqual(workflow.read_evidence(self.root, self.task), prior)
            self.assertEqual(workflow.read_review_state(self.root, BINDING, self.task), budget)
            run.assert_not_called()

    def test_interrupted_review_open_preserves_the_verdict_until_the_budget_commits(self):
        """A cancellation after an atomic replace must follow the state actually published."""
        with patch.object(workflow, "run", return_value=answer()):
            self.run_workflow("review", "1", "--managed")
        prior = workflow.read_evidence(self.root, self.task)
        budget = workflow.read_review_state(self.root, BINDING, self.task)
        self.assertEqual(prior["review"]["verdict"], "PASS")
        for target, committed in (("save_evidence", True), ("save_review_state", False), ("save_review_state", True)):
            original = getattr(workflow, target)
            def interrupt_once(*args, **kwargs):
                save.side_effect = original  # Allow rollback after the single interruption.
                if committed:
                    original(*args, **kwargs)
                raise KeyboardInterrupt
            with self.subTest(target=target, committed=committed), \
                    patch.object(workflow, target, side_effect=interrupt_once) as save, \
                    patch.object(workflow, "run") as reviewer, self.assertRaises(KeyboardInterrupt):
                self.run_workflow("review", "1", "--managed")
            reviewer.assert_not_called()
            actual = workflow.read_evidence(self.root, self.task)
            state = workflow.read_review_state(self.root, BINDING, self.task)
            if target == "save_review_state" and committed:
                self.assertTrue(state["pending"])
                self.assertNotIn("review", actual)
            else:
                self.assertEqual(actual, prior)
                self.assertEqual(state, budget)

    def test_relative_workflow_state_opens_and_submits_a_native_review(self):
        """A relative override resolves at open time and keeps its package verifiable from a normal shell."""
        state = workflow.WORKFLOW_STATE
        relative = Path(os.path.relpath(state))
        with patch.object(workflow, "WORKFLOW_STATE", relative):
            launched = self.native_round()
            self.assertTrue(self.delegation_input(launched).is_absolute())
        self.assertEqual(self.native_result(round_id=launched["round"])["verdict"], "PASS")

    def test_native_receipt_accepts_an_alias_of_the_same_protected_store(self):
        """Submissions across a symlinked data home must verify the original package and all pages."""
        canonical = workflow.WORKFLOW_STATE
        alias = self.root.parent / "aliased-data"
        alias.symlink_to(canonical.parent, target_is_directory=True)
        other = alias / canonical.name
        for opening, receiving in ((other, canonical), (canonical, other)):
            with self.subTest(opening=opening), patch.object(workflow, "WORKFLOW_STATE", opening):
                launched = self.native_round()
            with patch.object(workflow, "WORKFLOW_STATE", receiving):
                self.assertEqual(self.native_result(round_id=launched["round"])["verdict"], "PASS")

    def test_inspect_reports_only_the_handoff_directory_for_its_own_checkout(self):
        """A coordinator preparing a brief can use its grant from another working directory."""
        handoff = workflow.WORKFLOW_STATE / "workspaces" / workflow_state.repository_key(self.root)
        handoff.mkdir(parents=True)
        for selected in (handoff, handoff.with_name("sibling")):
            with patch.dict(os.environ, {workflow_state.HANDOFF_DIR_ENV: str(selected)}):
                result = self.run_workflow("inspect", "1")
            self.assertEqual(result.get("handoff_directory"), str(handoff) if selected == handoff else None)

    def test_foreign_child_is_not_packaged_for_parent_review(self):
        """A tracker hierarchy can cross the repository binding; review would send its description."""
        other = Task("2", "unrelated", "Separate project")
        self.task.children = [other.id]
        self.adapter.get.side_effect = {self.task.id: self.task, other.id: other}.__getitem__
        with patch.object(workflow, "run") as run:
            with self.assertRaisesRegex(AgentBoxError, "outside the repository binding"):
                self.run_workflow("review", self.task.id, "--managed")
            run.assert_not_called()
        self.assertEqual(self.budget()["used"], 0)

    def test_review_handoffs_require_a_protected_round_before_native_or_managed_launch(self):
        """Access to assignment files must not authorize retiring evidence or reserving a review."""
        for mode in ("--native", "--managed"):
            with self.subTest(mode=mode), routing_session("claude"), \
                    patch.object(workflow, "save_evidence", side_effect=OSError(errno.EROFS, "read-only")), \
                    patch.object(workflow, "run") as run:
                with self.assertRaisesRegex(AgentBoxError, "protected acceptance evidence and budget"):
                    self.run_workflow("review", "1", mode)
                run.assert_not_called()
                self.assertNotIn("pending", workflow.read_review_state(self.root, BINDING, self.task))

    def budget(self):
        return workflow.read_review_budget(self.root, BINDING, self.task, self.config.workflow.review.max_rounds)

    def set_project_review_models(self, models):
        overlay = {"workflow": {"review": {"models": models}}}
        effective = project_config.apply(copy.deepcopy(self.config), overlay)
        self.config.__dict__.update(vars(effective))
        install_profiles(self.config)

    def test_edited_reviewer_profile_uses_managed_and_records_the_actual_model(self):
        """The review round must not bind a native reviewer whose installed profile was edited."""
        path = runtime.CLAUDE_HOME / "agents/ab-reviewer.md"
        path.write_text(path.read_text().replace('model: "m"', 'model: "edited"'))
        with patch.object(workflow, "run", side_effect=managed_runner(lambda *args, **kwargs: answer())) as run:
            result = self.run_workflow("review", "1")
        self.assertNotIn("launch", result)
        self.assertEqual((run.call_args.args[0]["model"], result["verdict"]), ("m", "PASS"))
        self.assertEqual(json.loads(Path(result["result_path"]).read_text())["backend"], "managed")

    def test_balanced_review_rotates_between_managed_and_a_result_bound_native_round(self):
        """A native pick spends one turn and accepts only the selected provider's profile as the round's reviewer."""
        self.config.workflow.balance = BalanceConfig("weighted", {"claude": 1, "codex": 1})
        self.config.workflow.review.models.append(candidate("codex", "selected", "high"))
        self.config.workflow.review.max_rounds = 3
        install_profiles(self.config)
        with routing_session("codex"), \
                patch.object(workflow, "balance_vendor", wraps=workflow.balance_vendor) as turn, \
                patch.object(workflow, "run", side_effect=managed_runner(lambda *args, **kwargs: answer())) as run:
            first = self.run_workflow("review", "1")
            opened = self.run_workflow("review", "1")
            self.assertEqual(run.call_count, 1)
            self.assertEqual(opened["launch"], "native")
            self.assertEqual(opened["profile"], "ab-reviewer")
            self.assertEqual((opened["route"]["provider"], opened["route"]["model"]), ("codex", "selected"))
            descriptor = json.loads((self.delegation_input(opened).parent / "descriptor.json").read_text())
            self.assertEqual(descriptor["native"], {"provider": "codex", "model": "selected", "effort": "high",
                                                   "profile": "ab-reviewer",
                                                   "managed": "agent-box workflow review 1 --managed"})
            self.assertIn(opened["input"]["path"], opened["message"])
            self.assertTrue(opened["result_command"].endswith("--provider codex --model selected --effort high"))
            with self.assertRaisesRegex(AgentBoxError, "expects profile ab-reviewer on codex selected.*"
                                                       "agent-box workflow review 1 --managed$"):
                self.native_result()
            accepted = self.run_workflow("review", "1", "--result", str(self.report),
                                         "--provider", "codex", "--model", "selected", "--effort", "high")
            self.assertEqual((accepted["verdict"], accepted["reconciliation"]["status"]), ("PASS", "applied"))
            third = self.run_workflow("review", "1", "--brief", str(self.review_brief))
            self.assertEqual(turn.call_count, 3)
            self.assertEqual(run.call_count, 2)
        self.assertEqual((first["route"]["provider"], third["route"]["provider"]), ("claude", "claude"))
        self.assertFalse(self.delegation_input(opened).parent.exists())

    def test_balancing_can_pick_the_session_reviewer_beside_antigravity_and_freehand(self):
        """A managed-only vendor in the rotation keeps its own turns without taking the subagent from the others."""
        self.config.workflow.balance = BalanceConfig("weighted", {"agy": 1, "codex": 1})
        self.config.workflow.review.models = [candidate("agy", "gemini-helium", "high"), candidate("codex", "selected", "high"),
                                              candidate("freehand", "role-model", "high")]
        install_profiles(self.config)
        with routing_session("codex"), patch.object(workflow, "preflight"), \
                patch.object(workflow, "run", side_effect=managed_runner(lambda *args, **kwargs: answer())) as run:
            route = workflow.execution(self.config, "reviewer", None, "1")
            self.assertEqual((route["for_this_session"], route["balanced"]), ("balanced", True))
            self.assertNotIn("native_limitation", route)
            turns = [self.run_workflow("review", "1") for _ in range(2)]
        self.assertCountEqual([(turn["route"]["provider"], turn.get("launch")) for turn in turns],
                              [("agy", None), ("codex", "native")])
        run.assert_called_once()

    def test_sole_weighted_reviewer_can_open_natively_behind_the_list_opener(self):
        """A sole positive weight still changes the opener and must reach launch-time native selection."""
        self.config.workflow.balance = BalanceConfig("weighted", {"codex": 1})
        self.config.workflow.review.models.append(candidate("codex", "selected", "high"))
        install_profiles(self.config)
        with routing_session("codex"), patch.object(workflow, "run") as run, \
                patch.object(workflow, "balance_vendor", side_effect=AssertionError("sole vendor spent a counter")):
            opened = self.run_workflow("review", "1")
        self.assertEqual(opened["launch"], "native")
        self.assertEqual(opened["route"]["model"], "selected")
        run.assert_not_called()

    def test_managed_retry_replaces_a_sole_weighted_native_round_and_records_its_verdict(self):
        """An unstarted native reviewer can retry managed within the failure budget instead of returning another handoff."""
        self.config.workflow.balance = BalanceConfig("weighted", {"codex": 1})
        self.config.workflow.review.models.append(candidate("codex", "selected", "high"))
        install_profiles(self.config)

        def reviewed(*args, **kwargs):
            state = workflow.read_review_state(self.root, BINDING, self.task)
            self.assertEqual(state["pending_backend"], "managed")
            self.assertNotEqual(state["pending"], opened["round"])
            return answer()

        with routing_session("codex"), patch.object(workflow, "run", side_effect=managed_runner(reviewed)) as run:
            opened = self.run_workflow("review", "1")
            self.assertEqual(opened["launch"], "native")
            self.assertEqual(opened["review_budget"]["failures"], 0)
            run.assert_not_called()
            result = self.run_workflow("review", "1", "--managed")
        self.assertEqual((result["route"]["model"], result["verdict"]), ("selected", "PASS"))
        self.assertEqual(result["reconciliation"]["status"], "applied")
        self.assertEqual((result["review_budget"]["used"], result["review_budget"]["failures"]), (1, 0))
        self.assertEqual(json.loads(Path(result["result_path"]).read_text())["backend"], "managed")
        self.assertFalse(self.delegation_input(opened).parent.exists())
        self.assertEqual(run.call_count, 1)

    def test_unavailable_native_reviewer_moves_directly_to_the_remaining_managed_list(self):
        """The failed native pick already consumed a balance turn and cannot run again as its own fallback."""
        self.config.workflow.balance = BalanceConfig("weighted", {"codex": 1})
        self.config.workflow.review.models.append(candidate("codex", "selected", "high"))
        install_profiles(self.config)
        with routing_session("codex"), patch.object(workflow, "run", return_value=answer()) as run:
            opened = self.run_workflow("review", "1")
            self.assertEqual(opened["route"]["provider"], "codex")
            command = shlex.split(opened["fallback_command"])
            self.assertIn(f"--round={opened['round']}", command)
            result = self.run_workflow(*command[2:])
            self.assertEqual(result["route"]["provider"], "claude")
            self.assertEqual((result["review_budget"]["used"], result["review_budget"]["failures"]), (1, 0))
            with self.assertRaisesRegex(AgentBoxError, "No native review round is pending"):
                self.run_workflow(*command[2:])
            run.assert_called_once()

    def test_unbalanced_reserve_fallback_of_the_session_cli_opens_a_round_on_its_native_profile(self):
        """A reserve-skipped Codex opener must hand the Claude fallback to the profile that runs exactly that model.

        Inspection reports managed because only the opener's CLI is native there;
        a managed `claude -p` of the profile's own model wasted the session's
        subagent. The round binds the pick, so only that model's answer records.
        """
        self.config.workflow.review.models = [candidate("codex", "opener", "high"), candidate("claude", "opus", "high"),
                                              candidate("codex", "later", "high")]
        install_profiles(self.config)
        usage = {"codex": {"windows": [{"remaining": 0, "reset_at": 4102444800}]}}
        with routing_session("claude"), \
                patch.object(workflow, "usage_snapshot", side_effect=lambda provider, **_: usage.get(provider, {})), \
                patch.object(workflow, "run") as run:
            self.assertEqual(workflow.execution(self.config, "reviewer", 1, "1")["for_this_session"], "managed")
            opened = self.run_workflow("review", "1")
        run.assert_not_called()
        self.assertEqual((opened["launch"], opened["profile"]), ("native", "ab-reviewer"))
        self.assertEqual((opened["route"]["model"], opened["route"]["native"]), ("opus", {"claude": "ab-reviewer"}))
        self.assertEqual(opened["result_command"],
                         f"agent-box workflow review 1 --result FILE --round={opened['round']} --provider claude --model opus --effort high")
        self.report.write_text("Verdict: PASS\n\nReviewed.\n")
        result = self.run_workflow("review", "1", "--result", str(self.report), "--provider", "claude", "--model", "opus")
        self.assertEqual((result["verdict"], result["reconciliation"]["status"]), ("PASS", "applied"))

    def test_a_started_native_reviewer_offers_no_fallback_in_a_freehand_list(self):
        """Freehand lists switch models only before work starts; that case is managed_retry's."""
        opener = candidate("claude", "opus", "high")
        for other, offered in ((candidate("freehand", "role-model", "high"), False),
                               (candidate("agy", "gemini-helium", "high"), True)):
            self.config.workflow.review.models = [opener, other]
            install_profiles(self.config)
            with self.subTest(other=other["provider"]), routing_session("claude"):
                opened = self.run_workflow("review", "1")
                self.assertEqual(opened["launch"], "native")
                self.assertIn("managed_retry", opened)
                self.assertEqual("fallback_command" in opened, offered)

    def test_claude_overrides_and_safe_mode_keep_the_reviewer_pick_managed(self):
        """A native descriptor needs an available profile that runs the exact reviewer model and effort."""
        opus = candidate("claude", "opus", "high")
        codex = candidate("codex", "opener", "high")
        exhausted = {"windows": [{"remaining": 0, "reset_at": 4102444800}]}
        self.config.workflow.review.max_rounds = 8
        for models in ([opus], [codex, opus]):
            self.config.workflow.review.models = models
            install_profiles(self.config)
            with routing_session("claude"), \
                    patch.object(workflow, "usage_snapshot", side_effect=lambda provider, **_: (
                        exhausted if provider == "codex" else {})), \
                    patch.dict(os.environ, {"CLAUDE_CODE_EFFORT_LEVEL": "", "CLAUDE_CODE_SUBAGENT_MODEL": ""}):
                for name, value, reason in (
                        ("CLAUDE_CODE_EFFORT_LEVEL", "high", "CLAUDE_CODE_EFFORT_LEVEL"),
                        ("CLAUDE_CODE_SUBAGENT_MODEL", "opus", "CLAUDE_CODE_SUBAGENT_MODEL"),
                        (runtime.CLAUDE_SAFE_MODE_ENV, "1", "Claude safe mode hides custom agent profiles")):
                    with self.subTest(opener=models[0]["provider"], override=name), \
                            patch.dict(os.environ, {name: value}), \
                            patch.object(workflow, "run", side_effect=managed_runner(lambda *args, **kwargs: answer())) as run:
                        result = self.run_workflow("review", "1")
                        self.assertEqual((result["route"]["model"], result.get("verdict")), ("opus", "PASS"))
                        self.assertEqual(json.loads(Path(result["result_path"]).read_text())["backend"], "managed")
                        run.assert_called_once()
                        if models == [opus]:
                            route = self.run_workflow("inspect", "1")["execution"]["reviewer"]
                            self.assertEqual(route["for_this_session"], "managed")
                            self.assertIn(reason, route["native_limitation"])
                            with self.assertRaisesRegex(AgentBoxError, reason):
                                self.native_round()
                opened = self.run_workflow("review", "1")
                self.assertEqual(opened["launch"], "native")
                result = self.run_workflow("review", "1", "--result", str(self.report),
                                           "--provider", "claude", "--model", "opus")
                self.assertEqual(result["verdict"], "PASS")

    def test_unbalanced_reserve_fallback_review_stays_managed_unless_the_session_profile_runs_it(self):
        """A later same-CLI reviewer past an exhausted profile model, or another CLI's pick, must not open a native round."""
        exhausted = {"windows": [{"remaining": 0, "reset_at": 4102444800}]}
        self.config.workflow.review.models = [candidate("codex", "opener", "high"), candidate("claude", "opus", "high"),
                                              candidate("claude", "sonnet", "high")]
        install_profiles(self.config)
        self.config.workflow.review.max_rounds = 5
        for session, usage, expected in (
                ("claude", {"codex": exhausted, "claude": {"windows": [{**exhausted["windows"][0], "models": ["opus"]}]}},
                 "sonnet"),
                ("codex", {"codex": exhausted}, "opus")):
            with self.subTest(session=session), routing_session(session), \
                    patch.object(workflow, "usage_snapshot", side_effect=lambda provider, **_: usage.get(provider, {})), \
                    patch.object(workflow, "run", side_effect=managed_runner(lambda *args, **kwargs: answer())) as run:
                result = self.run_workflow("review", "1")
            self.assertNotIn("launch", result)
            self.assertEqual((result["route"]["model"], result["verdict"]), (expected, "PASS"))
            run.assert_called_once()

    def test_managed_flag_keeps_an_unbalanced_review_managed(self):
        """The managed override must still run the session CLI's native-capable opener as a managed reviewer."""
        with patch.object(workflow, "run", side_effect=managed_runner(lambda *args, **kwargs: answer())) as run:
            result = self.run_workflow("review", "1", "--managed")
        self.assertEqual(result["verdict"], "PASS")
        self.assertEqual(json.loads(Path(result["result_path"]).read_text())["backend"], "managed")
        self.assertEqual(run.call_count, 1)

    def test_a_project_claude_reviewer_list_runs_managed_when_the_saved_profile_runs_another_model(self):
        """Without explicit native model and effort overrides, the project's exact pick runs managed."""
        saved = copy.deepcopy(self.config)
        saved.workflow.review.models = [candidate("claude", "global", "medium")]
        self.config._project_base = saved
        install_profiles(self.config)
        with patch.object(workflow, "run", side_effect=managed_runner(lambda *args, **kwargs: answer())) as run:
            result = self.run_workflow("review", "1")
        self.assertNotIn("launch", result)
        self.assertEqual((result["route"]["model"], result["verdict"]), ("m", "PASS"))
        self.assertEqual(run.call_count, 1)

    def test_a_project_codex_reviewer_uses_its_own_model_and_effort_natively(self):
        """Both launch paths bind Luna to the round without reconfiguring another repository's Sol profile."""
        self.config.workflow.review.models = [candidate("codex", "gpt-6.2-sol", "high")]
        self.set_project_review_models([candidate("codex", "gpt-6-luna", "max")])
        with routing_session("codex"), patch.object(workflow, "run") as run:
            saved_route = workflow.execution(self.config._project_base, "reviewer", None, "1")
            self.assertEqual(saved_route["native"], {"codex": "ab-reviewer"})
            route = self.run_workflow("inspect", "1")["execution"]["reviewer"]
            self.assertEqual(route["for_this_session"], "native")
            self.assertEqual(route["native"], {"codex": "ab-reviewer-project"})
            self.assertEqual(route["project_spawn_options"], [{"model": "gpt-6-luna", "reasoning_effort": "max"}])
            for flags in (LUNA_SPAWN_FLAGS, ("--native", *LUNA_SPAWN_FLAGS)):
                with self.subTest(flags=flags):
                    opened = self.run_workflow("review", "1", *flags)
                    self.assertEqual(opened["profile"], "ab-reviewer-project")
                    self.assertEqual(opened["spawn_options"], {"model": "gpt-6-luna", "reasoning_effort": "max"})
                    self.assertIn("--model gpt-6-luna --effort max", opened["result_command"])
                    self.report.write_text("Verdict: PASS\n\nReviewed.\n")
                    result_args = ("review", "1", "--result", str(self.report), "--provider", "codex",
                                   "--model", "gpt-6-luna")
                    with self.assertRaisesRegex(AgentBoxError, "requires --effort"):
                        self.run_workflow(*result_args)
                    with self.assertRaisesRegex(AgentBoxError, "expects profile ab-reviewer-project"):
                        self.run_workflow(*result_args, "--effort", "high")
                    recorded = self.run_workflow(*result_args, "--effort", "max")
                    self.assertEqual((recorded["route"]["model"], recorded["route"]["effort"], recorded["verdict"]),
                                     ("gpt-6-luna", "max", "PASS"))
            run.assert_not_called()

    def test_project_candidates_share_one_profile_check_per_routing_decision(self):
        """All candidate pairs use the same file, but a later inspection must see a changed profile."""
        self.set_project_review_models([candidate("codex", "first", "high"), candidate("codex", "second", "medium")])
        with routing_session("codex"), patch.object(workflow, "installed_project_reviewer",
                                                   side_effect=[True, False]) as verify:
            first = workflow.execution(self.config, "reviewer", None, "1")
            self.assertEqual([pair["model"] for pair in first["project_spawn_options"]], ["first", "second"])
            second = workflow.execution(self.config, "reviewer", None, "1")
            self.assertNotIn("project_spawn_options", second)
            self.assertEqual(verify.call_count, 2)

    def test_a_project_codex_reviewer_keeps_the_reserve_and_the_managed_escape(self):
        """The project profile cannot bypass reserve, and rejecting explicit spawn options keeps the same pick managed."""
        self.set_project_review_models([candidate("codex", "gpt-6-luna", "max"), *self.config.workflow.review.models])
        with routing_session("codex"), patch.object(workflow, "run", side_effect=managed_runner(lambda *a, **k: answer())):
            with patch.object(workflow, "usage_snapshot", side_effect=lambda provider, **_: {
                    "windows": [{"remaining": 5, "reset_at": 4102444800}]} if provider == "codex" else {}):
                with self.assertRaisesRegex(AgentBoxError, "5% usage reserve"):
                    self.native_round(*LUNA_SPAWN_FLAGS)
                self.assertEqual(self.run_workflow("review", "1")["route"]["provider"], "claude")
            opened = self.native_round(*LUNA_SPAWN_FLAGS, "--brief", str(self.review_brief))
            self.assertEqual(opened["profile"], "ab-reviewer-project")
            retry = shlex.split(opened["managed_retry"])
            self.assertEqual(retry[-3:], ["--brief", str(self.review_brief), "--managed"])
            result = self.run_workflow(*retry[2:])
            self.assertEqual((result["route"]["model"], result["route"]["effort"]), ("gpt-6-luna", "max"))
            self.assertEqual(json.loads(Path(result["result_path"]).read_text())["backend"], "managed")

    def test_an_identical_project_list_can_hand_a_model_reserve_fallback_to_the_project_profile(self):
        """List ownership survives equal values, and a matching shared pin still records the configured effort."""
        models = [candidate("codex", "gpt-6.2-sol", "high"), candidate("codex", "gpt-6-luna", "max")]
        self.config.workflow.review.models = models
        self.set_project_review_models(models)
        with routing_session("codex"), patch.object(workflow, "run") as run:
            pinned = self.native_round()
            self.assertEqual(pinned["profile"], "ab-reviewer")
            self.assertTrue(pinned["result_command"].endswith("--model gpt-6.2-sol --effort high"))
            recorded = self.run_workflow("review", "1", "--result", str(self.report), "--provider", "codex",
                                         "--model", "gpt-6.2-sol")
            self.assertEqual(recorded["route"]["effort"], "high")
            with patch.object(workflow, "usage_snapshot", return_value={
                    "windows": [{"remaining": 5, "reset_at": 4102444800, "models": ["gpt-6.2-sol"]}]}):
                fallback = self.run_workflow("review", "1", *LUNA_SPAWN_FLAGS)
            self.assertEqual(fallback["profile"], "ab-reviewer-project")
            self.assertEqual(fallback["spawn_options"], {"model": "gpt-6-luna", "reasoning_effort": "max"})
            run.assert_not_called()

    def test_unsupported_project_spawn_pair_can_still_run_managed_after_a_failure(self):
        """Support for another effort must not open a native round and consume the last allowed retry."""
        self.set_project_review_models([candidate("codex", "gpt-6-luna", "max")])
        with routing_session("codex"), patch.object(workflow, "run", side_effect=managed_runner(lambda *a, **k: answer())) as run:
            self.native_round(*LUNA_SPAWN_FLAGS)
            self.report.write_text("Verdict: MAYBE\n")
            submit = ("review", "1", "--result", str(self.report), "--provider", "codex",
                      "--model", "gpt-6-luna", "--effort", "max")
            self.assertIn("repair", self.run_workflow(*submit))
            with self.assertRaisesRegex(AgentBoxError, "round ended as failure 1"):
                self.run_workflow(*submit)
            other_effort = ("--project-native", "gpt-6-luna", "high")
            for flags in ((), other_effort):
                with self.assertRaisesRegex(AgentBoxError, "Pass --project-native.*review 1 --managed"):
                    self.native_round(*flags)
            self.assertEqual(self.budget()["failures"], 1)
            self.assertNotIn("pending_round", self.run_workflow("inspect", "1")["review"])
            result = self.run_workflow("review", "1", *other_effort)
            self.assertEqual((result["route"]["model"], result["verdict"]), ("gpt-6-luna", "PASS"))
            self.assertEqual(self.budget()["failures"], 0)
            run.assert_called_once()

    def test_balanced_reviewer_without_a_detected_session_runs_managed(self):
        """Unknown session identity must not turn a weighted pick into an arbitrary native profile."""
        self.config.workflow.balance = BalanceConfig("weighted", {"codex": 1})
        self.config.workflow.review.models.append(candidate("codex", "selected", "high"))
        with routing_session(None), \
                patch.object(workflow, "run", side_effect=managed_runner(lambda *args, **kwargs: answer())) as run:
            result = self.run_workflow("review", "1")
        self.assertEqual(result["route"]["model"], "selected")
        self.assertEqual(run.call_count, 1)
        self.assertNotIn("launch", result)

    def test_balanced_review_runs_a_reserve_fallback_managed_instead_of_the_native_profile(self):
        """The installed profile cannot represent a later same-CLI model selected after the reserve check."""
        self.config.workflow.balance = BalanceConfig("weighted", {"codex": 1})
        self.config.workflow.review.models += [candidate("codex", "profile", "high"),
                                               candidate("codex", "reserve", "high")]
        install_profiles(self.config)
        exhausted = {"windows": [{"remaining": 0, "reset_at": 4102444800, "models": ["profile"]}]}
        with routing_session("codex"), patch.object(workflow, "usage_snapshot", return_value=exhausted), \
                patch.object(workflow, "run", side_effect=managed_runner(lambda *args, **kwargs: answer())) as run:
            result = self.run_workflow("review", "1")
        self.assertEqual(result["route"]["model"], "reserve")
        self.assertEqual(run.call_count, 1)

    def test_balanced_review_refuses_explicit_native_before_selection_or_a_round(self):
        """Native must not bypass weighting or leave a pending round when the plain command is required."""
        self.config.workflow.balance = BalanceConfig("weighted", {"claude": 1, "codex": 1})
        self.config.workflow.review.models.append(candidate("codex", "selected", "high"))
        with routing_session(None), patch.object(workflow, "candidates", side_effect=AssertionError("selection consumed")):
            with self.assertRaisesRegex(AgentBoxError, "run agent-box workflow review 1$"):
                self.native_round()
            with self.assertRaisesRegex(AgentBoxError, f"run agent-box workflow review 1 --brief {self.review_brief}$"):
                self.native_round("--brief", str(self.review_brief))
        self.assertNotIn("pending_round", self.run_workflow("inspect", "1")["review"])
        self.assertEqual(self.budget()["used"], 0)

    def test_explicit_native_review_checks_the_reserve_before_opening_a_round(self):
        """Refusing a depleted profile must preserve the review budget and point to managed fallback selection."""
        self.config.workflow.review.models.append(candidate("codex", "fallback", "high"))
        install_profiles(self.config)
        exhausted = {"windows": [{"remaining": 5, "reset_at": 4102444800}]}
        for mode in ("off", "weighted"):
            self.config.workflow.balance = BalanceConfig(mode, {"claude": 1})
            with self.subTest(mode=mode), routing_session("claude"), \
                    patch.object(workflow, "usage_snapshot", return_value=exhausted) as usage, \
                    patch.object(workflow, "balance_vendor", side_effect=AssertionError("turn consumed")), \
                    patch.object(workflow, "bind_delegation_input") as bind, \
                    patch.object(workflow, "start_review") as start:
                with self.assertRaisesRegex(AgentBoxError, "5% usage reserve; run agent-box workflow review 1$"):
                    self.native_round()
                usage.assert_called_once_with("claude", no_cache=True)
                bind.assert_not_called()
                start.assert_not_called()
            self.assertFalse(workflow.review_budget_path(self.root, BINDING, self.task).exists())
            self.assertNotIn("pending_round", self.run_workflow("inspect", "1")["review"])
        with routing_session("claude"), patch.object(workflow, "usage_snapshot", return_value={
                "windows": [{"remaining": 6, "reset_at": 4102444800}]}) as usage:
            opened = self.native_round()
        self.assertEqual((opened["launch"], opened["profile"]), ("native", "ab-reviewer"))
        usage.assert_called_once_with("claude", no_cache=True)

    def test_balanced_reviewer_keeps_default_effort_managed(self):
        """Native review must not inherit the coordinator's effort in place of a selected model default."""
        self.config.workflow.balance = BalanceConfig("weighted", {"codex": 1})
        self.config.workflow.review.models.append(candidate("codex", "selected", "default"))
        install_profiles(self.config)
        with routing_session("codex"), \
                patch.object(workflow, "run", side_effect=managed_runner(lambda *args, **kwargs: answer())) as run:
            result = self.run_workflow("review", "1")
        self.assertEqual(result["route"]["effort"], "default")
        self.assertEqual(run.call_count, 1)

    def test_balanced_native_review_failure_cleans_the_round_and_rechecks_its_route(self):
        """A malformed native answer ends its round without directing the retry to a refused --native launch."""
        self.config.workflow.balance = BalanceConfig("weighted", {"codex": 1})
        self.config.workflow.review.models.append(candidate("codex", "selected", "high"))
        install_profiles(self.config)
        with routing_session("codex"):
            opened = self.run_workflow("review", "1")
            self.report.write_text("Verdict: UNKNOWN\n")
            submit = ("review", "1", "--result", str(self.report), "--provider", "codex", "--model", "selected")
            self.assertIn("repair", self.run_workflow(*submit))
            with self.assertRaisesRegex(AgentBoxError, "failure 1 of 2.*workflow inspect 1$"):
                self.run_workflow(*submit)
        self.assertFalse(self.delegation_input(opened).parent.exists())
        self.assertEqual(self.budget()["used"], 0)
        self.assertNotIn("pending_round", self.run_workflow("inspect", "1")["review"])

    def test_concurrent_validation_and_review_preserve_both_results_in_either_order(self):
        """A collision while publishing either result must not cost a suite run or a verdict."""
        save, flock = workflow.save_evidence, fcntl.flock

        def pause_first_write(root, task, saved):
            if not writing.is_set():
                writing.set()
                self.assertTrue(contended.wait(10))
            save(root, task, saved)

        def signal_contention(fd, operation):
            if writing.is_set() and operation == fcntl.LOCK_EX:
                try:
                    return flock(fd, operation | fcntl.LOCK_NB)
                except BlockingIOError:
                    contended.set()
            return flock(fd, operation)

        def validate():
            return self.run_workflow("validate", "1", "--", "true")

        for first, second in ((validate, self.native_result), (self.native_result, validate)):
            with self.subTest(first=first.__name__):
                gw.git(self.root, "commit", "--allow-empty", "-m", "Implementation")
                opened = self.native_round()
                recorded = self.delegation_input(opened).with_name("recorded-validation.json")
                self.assertIsNone(json.loads(recorded.read_text()))
                writing, contended = Event(), Event()
                with patch.object(workflow, "save_evidence", pause_first_write), \
                     patch.object(fcntl, "flock", signal_contention), ThreadPoolExecutor(max_workers=1) as pool:
                    pending = pool.submit(first)
                    try:
                        self.assertTrue(writing.wait(10))
                        second()
                    finally:
                        contended.set()
                    pending.result(timeout=10)
                inspected = self.run_workflow("inspect", "1")
                self.assertEqual(inspected["scope"], opened["scope"])
                self.assertEqual(inspected["validation"], {"command": ["true"], "exit": 0})
                self.assertEqual(inspected["review"]["independent_verdict"], "PASS")
                self.assertIn("workflow finish 1", inspected["next_step"])

    def test_native_result_is_recorded_for_the_round_it_opened(self):
        """The coordinator's word names the reviewer; the round only checks it against the candidate it opened for."""
        opened = self.native_round()
        handoff = self.delegation_input(opened)
        self.assertIn(opened["input"]["path"], opened["message"])
        self.assertEqual(hashlib.sha256(handoff.read_bytes()).hexdigest(), opened["input"]["sha256"])
        self.assertIn("fresh context without the parent's history", opened["instructions"])
        self.assertNotIn("fork_turns", json.dumps(opened))
        self.assertEqual(self.budget()["used"], 0)
        self.assertEqual(self.run_workflow("inspect", "1")["review"]["pending_round"],
                         {"round": opened["round"], "backend": "native", "status": "awaiting --result"})
        with self.assertRaisesRegex(AgentBoxError, "--provider PROVIDER --model MODEL"):
            self.run_workflow("review", "1", "--result", str(self.report))
        result = self.native_result("Summary first.\n\n**Verdict:** PASS\n\nNo findings.\n", "--effort", "high")
        self.assertEqual((result["verdict"], result["reconciliation"]["status"]), ("PASS", "applied"))
        self.assertEqual(result["route"], {"provider": "claude", "model": "m", "effort": "high", "backend": "native"})
        self.assertEqual(result["review_budget"]["used"], 1)
        self.assertEqual(workflow.read_evidence(self.root, self.task)["review"]["verdict"], "PASS")
        self.assertFalse(handoff.parent.exists())
        with self.assertRaisesRegex(AgentBoxError, "No native review round is pending"):
            self.native_result()

    def test_provider_without_native_does_not_redirect_a_managed_review(self):
        """Only a native request or answer needs the supplied reviewer CLI."""
        with patch.object(workflow, "run", side_effect=managed_runner(lambda *a, **k: answer())):
            result = self.run_workflow("review", "1", "--provider", "codex", "--managed")
        self.assertEqual((result["route"]["provider"], result["verdict"]), ("claude", "PASS"))
        self.assertIn("Ignoring --provider", result["warnings"][0])

    def test_a_native_round_is_refused_where_the_sessions_route_is_managed(self):
        """A same-named profile of a later candidate is a fallback; spawning it skipped the preferred reviewer.

        The refusal comes before any round opens, names the managed command, and
        an explicit --provider can neither contradict the detected session nor
        widen the route.
        """
        self.config.workflow.review.models = [candidate("codex", "sol", "high"), candidate("claude", "m", "high")]
        install_profiles(self.config)
        with self.assertRaisesRegex(AgentBoxError, r"managed for this claude session.*run agent-box workflow review 1$"):
            self.native_round()
        with self.assertRaisesRegex(AgentBoxError, "--provider codex differs from this claude session"):
            self.native_round("--provider", "codex")
        self.assertNotIn("pending_round", self.run_workflow("inspect", "1")["review"])
        self.run_as(None)
        with self.assertRaisesRegex(AgentBoxError, "Cannot tell this session's CLI; name it with --provider"):
            self.native_round()
        opened = self.native_round("--provider", "codex")
        self.assertEqual(opened["profile"], "ab-reviewer")
        self.assertTrue(opened["result_command"].endswith("--provider codex --model sol --effort high"))

    def test_an_answer_from_another_candidate_is_not_recorded_and_leaves_the_round_open(self):
        """A wrong model leaves the round open and the managed retry keeps the declared authors."""
        self.config.workflow.review.other_vendor_first = True
        opened = self.native_round("--author", "codex")
        for flags in (("--provider", "codex", "--model", "m"), ("--provider", "claude", "--model", "haiku"),
                      ("--provider", "claude", "--model", "m", "--effort", "low")):
            with self.subTest(flags=flags):
                with self.assertRaisesRegex(AgentBoxError, "expects profile ab-reviewer on claude m effort high.*"
                                                           "submit its answer to this round, or run "
                                                           "agent-box workflow review 1 --author codex --managed$"):
                    self.run_workflow("review", "1", "--result", str(self.report), *flags)
        self.assertEqual(self.budget()["used"], 0)
        self.assertEqual(self.run_workflow("inspect", "1")["review"]["pending_round"]["round"], opened["round"])
        self.assertEqual(self.native_result()["verdict"], "PASS")

    def test_wrong_model_retry_preserves_the_brief_for_both_native_launches(self):
        """A managed replacement still needs the coordinator's notes and declared authors."""
        self.config.workflow.review.other_vendor_first = True
        brief = self.review_brief.rename(self.review_brief.with_name("reviewer's notes.md"))
        for launch_flags in ((), ("--native",)):
            with self.subTest(launch_flags=launch_flags):
                opened = self.run_workflow("review", "1", "--brief", str(brief), "--author", "codex", *launch_flags)
                self.assertEqual(opened["launch"], "native")
                with self.assertRaisesRegex(AgentBoxError, "expects profile ab-reviewer") as caught:
                    self.run_workflow("review", "1", "--result", str(self.report),
                                      "--provider", "claude", "--model", "haiku")
                retry = str(caught.exception).split(" or run ", 1)[1]
                descriptor = json.loads(self.delegation_input(opened).with_name("descriptor.json").read_text())
                self.assertEqual(retry, descriptor["native"]["managed"])
                self.assertEqual(shlex.split(retry), ["agent-box", "workflow", "review", "1",
                                                      "--author", "codex", "--brief", str(brief), "--managed"])
                self.assertEqual(self.native_result()["verdict"], "PASS")

    def test_managed_only_review_sessions_can_reconcile_but_cannot_supply_a_native_verdict(self):
        """A switch can recover a completed review, but matching labels cannot establish its origin."""
        with patch.object(workflow.secrets, "token_urlsafe", return_value="-" + "a" * 23):
            opened = self.native_round()
        for provider, name in (("mcode", "MiniMax"), ("agy", "Antigravity")):
            with self.subTest(provider=provider):
                self.run_as(provider)
                with self.assertRaisesRegex(AgentBoxError, f"{name}.*review-result"):
                    self.native_result(round_id=opened["round"])
                self.assertEqual(self.budget()["used"], 0)
                self.assertEqual(self.run_workflow("inspect", "1")["review"]["pending_round"]["round"], opened["round"])
        self.run_as("claude")
        with patch.object(workflow, "review_result", side_effect=OSError("interrupted")), self.assertRaises(OSError):
            self.native_result(round_id=opened["round"])
        for provider in ("mcode", "agy"):
            with self.subTest(provider=provider):
                self.run_as(provider)
                self.report.write_text("Verdict: NEEDS_WORK\n")
                result = self.run_workflow("review-result", "1", "--round=" + opened["round"], "--reconcile")
                self.assertEqual(result["reconciliation"]["status"], "applied")
                self.assertEqual(result["verdict"], "PASS")
                self.assertEqual(result["route"]["provider"], "claude")
                self.assertEqual(self.budget()["used"], 1)

    def test_empty_list_requires_managed_review_in_minimax_and_antigravity(self):
        """A named API session cannot substitute the coordinator for an independent reviewer."""
        self.config.workflow.review.models = []
        with patch.dict(os.environ, AGENT_BOX_API_BASELINE="named"):
            for provider, name in (("mcode", "MiniMax"), ("agy", "Antigravity")):
                with self.subTest(provider=provider):
                    self.run_as(provider)
                    route = self.run_workflow("inspect", "1")["execution"]["reviewer"]
                    self.assertIn(f"managed reviewer for {name} sessions", route["native_limitation"])
                    with self.assertRaisesRegex(AgentBoxError, "managed reviewer"):
                        self.native_round()
                    with self.assertRaisesRegex(AgentBoxError, f"differs from this {provider} session"):
                        self.native_round("--provider", "claude")
                    with self.assertRaisesRegex(AgentBoxError, f"managed reviewer .*{name}"):
                        self.run_workflow("review", "1", "--managed")
                    self.assertNotIn("pending_round", self.run_workflow("inspect", "1")["review"])

    def test_empty_list_codex_review_uses_the_unpinned_memory_free_profile(self):
        """Model selection stays free while the reviewer's role disables inherited memories."""
        self.config.workflow.review.models = []
        self.config.workflow.enabled = True
        install_profiles(self.config)
        self.run_as("codex")
        route = self.run_workflow("inspect", "1")["execution"]["reviewer"]
        self.assertEqual(route["native"], {"codex": workflow.PROJECT_REVIEWER_PROFILE})
        self.assertNotIn("native_limitation", route)
        self.run_as(None)
        with self.assertRaisesRegex(AgentBoxError, "Cannot tell this session"):
            self.native_round()
        with patch.object(workflow, "usage_snapshot", side_effect=AssertionError("empty list read usage")):
            opened = self.native_round("--provider", "codex")
        self.assertEqual(opened["profile"], workflow.PROJECT_REVIEWER_PROFILE)
        self.assertNotIn("spawn_options", opened)
        self.assertNotIn("managed_retry", opened)
        self.report.write_text("Verdict: PASS\n")
        result = self.run_workflow("review", "1", "--result", str(self.report), "--provider", "codex", "--model", "any")
        self.assertEqual(result["route"]["model"], "any")

    def test_empty_list_rejects_edited_codex_profile_and_keeps_claude_unpinned(self):
        """An edited Codex profile may enable memories; Claude needs no Codex profile."""
        self.config.workflow.review.models = []
        path = runtime.CODEX_HOME / "agents/ab-reviewer-project.toml"
        path.write_text(path.read_text().replace("features.memories = false", "features.memories = true"))
        self.run_as("codex")
        route = self.run_workflow("inspect", "1")["execution"]["reviewer"]
        self.assertEqual(route["mode"], "native")
        self.assertIn("agent-box config apply", route["native_limitation"])
        with self.assertRaises(AgentBoxError) as refused:
            self.native_round()
        self.assertEqual(str(refused.exception), route["native_limitation"])
        self.assertNotIn("pending_round", self.run_workflow("inspect", "1")["review"])
        self.run_as("claude")
        self.assertNotIn("native_limitation", self.run_workflow("inspect", "1")["execution"]["reviewer"])
        self.assertNotIn("profile", self.native_round())

    def test_project_role_overrides_remain_the_responsibility_of_the_native_session(self):
        """Routing checks the owned file; an operator's local role must not disable the native route."""
        self.config.workflow.review.models = []
        self.run_as("codex")
        roles = self.root / ".codex/agents"
        roles.mkdir(parents=True)
        (roles / "other.toml").write_text('name = "ab-reviewer-project"\ndescription = "Local reviewer"\n')
        gw.git(self.root, "add", ".codex")
        gw.git(self.root, "commit", "-m", "Configure local role")
        self.assertEqual(self.native_round()["profile"], "ab-reviewer-project")

    def test_native_format_repair_uses_the_pending_round_and_preserves_low_notes(self):
        """A successful restatement spends exactly one verdict and leaves no work on a PASS."""
        self.config.workflow.worker.models = [candidate("codex", "worker", "high")]
        opened = self.native_round()
        repair = self.native_result("Looks fine, except for a spelling issue.")
        self.assertEqual(repair["round"], opened["round"])
        self.assertIn("exactly one Verdict:", repair["repair"])
        self.assertIn("same native reviewer", repair["next"])
        self.assertEqual((self.budget()["used"], self.budget()["failures"]), (0, 0))
        self.assertTrue(self.delegation_input(opened).exists())
        text = "Verdict: PASS\n- [LOW] docs.md — spelling issue"
        result = self.native_result(text)
        self.assertEqual((result["round"], result["verdict"]), (opened["round"], "PASS"))
        self.assertEqual((result["findings"], result["notes"]), ({}, {"LOW": 1}))
        self.assertNotIn("next_step", result)
        receipt = json.loads(Path(result["result_path"]).read_text())
        self.assertEqual(receipt["output"]["report"]["text"], text)
        self.assertEqual(receipt["output"]["report"]["notes"], [{"severity": "LOW", "location": None}])
        self.assertEqual((self.budget()["used"], self.budget()["failures"]), (1, 0))
        self.assertNotIn("pending_repair", workflow.read_review_state(self.root, BINDING, self.task))

    def test_native_answer_fails_only_after_one_repair_per_round(self):
        """Repeated ambiguous answers stop review even across separate result submissions."""
        for count, text in ((1, "Looks fine to me.\n"), (2, "Verdict: PASS\n- **HIGH: gap.** Fixed.\n")):
            opened = self.native_round()
            repair = self.native_result(text)
            pending = self.run_workflow("inspect", "1")["review"]["pending_round"]
            self.assertEqual(pending["repair"], repair["repair"])
            original = Path(pending["original_answer"])
            self.assertEqual((self.budget()["used"], self.budget()["failures"]), (0, count - 1))
            # The coordinator may reuse one answer file, so the paid review is read back from its archive.
            with self.assertRaisesRegex(AgentBoxError, f"{original}.*ended as failure {count} of 2.*workflow inspect 1"):
                self.native_result("Still unclear")
            self.assertEqual(original.read_text(), text)
            self.assertNotIn("native_repair", workflow.read_review_state(self.root, BINDING, self.task))
            self.assertFalse(self.delegation_input(opened).exists())
            with self.assertRaisesRegex(AgentBoxError, "No native review round is pending"):
                self.native_result()
        self.assertEqual((self.budget()["used"], self.budget()["failures"]), (0, 2))
        self.assertNotIn("review", workflow.read_evidence(self.root, self.task))
        with self.assertRaisesRegex(AgentBoxError, "Review stopped"):
            self.native_round()
        self.run_workflow("review-budget", "1", "--reason", "User allows another native review")
        self.native_round()
        result = self.native_result("Verdict: NEEDS_WORK\n\n- [HIGH] change.py:1 — bound the value\n"
                                    "- [LOW] docs.md:3 — typo\n")
        self.assertEqual((result["verdict"], result["findings"]), ("NEEDS_WORK", {"HIGH": 1, "LOW": 1}))
        self.assertEqual((result["review_budget"]["used"], result["review_budget"]["failures"]), (1, 0))

    def test_native_review_cannot_record_an_example_as_acceptance(self):
        """An example in place of a real review ends the round without an acceptance receipt."""
        examples = ("Unable to inspect the changes.\n```text\nVerdict: PASS\n```",
                    "<blockquote>\n<blockquote>Example</blockquote>\nVerdict: PASS\n</blockquote>")
        for count, example in enumerate(examples, 1):
            self.native_round()
            self.assertIn("standalone lines", self.native_result(example)["repair"])
            with self.assertRaisesRegex(AgentBoxError, f"ended as failure {count}"):
                self.native_result(example)
            self.assertEqual((self.budget()["used"], self.budget()["failures"]), (0, count))
            self.assertNotIn("review", workflow.read_evidence(self.root, self.task))

    def test_a_commit_after_the_native_round_opened_makes_its_verdict_stale(self):
        """The verdict still cost a round, but it describes code that is no longer the head."""
        self.native_round()
        gw.git(self.root, "commit", "--allow-empty", "-m", "later work")
        result = self.native_result()
        self.assertEqual((result["reconciliation"]["status"], result["reconciliation"]["changes"]), ("stale", ["head"]))
        self.assertEqual(result["review_budget"]["used"], 1)
        self.assertNotIn("review", workflow.read_evidence(self.root, self.task))

    def test_damaged_native_input_refuses_the_answer_without_spending(self):
        """A reviewer that may have read other bytes cannot record a verdict; owned cleanup stays exact."""
        for damage in ("missing", "modified", "symlink", "replaced-package", "unknown-file"):
            with self.subTest(damage=damage):
                workflow.save_review_state(self.root, BINDING, self.task, {"used": 0})
                opened = self.native_round()
                path = self.delegation_input(opened)
                descriptor = json.loads((path.parent / "descriptor.json").read_text())
                original = path.read_bytes()
                target = path.parent.with_name(path.parent.name + "-original")
                if damage == "missing":
                    path.unlink()
                elif damage == "modified":
                    path.chmod(0o600)
                    path.write_text("changed")
                    path.chmod(0o400)
                elif damage == "symlink":
                    path.rename(target)
                    path.symlink_to(target)
                elif damage == "replaced-package":
                    path.parent.rename(target)
                    path.parent.mkdir(mode=0o700)
                    for item in target.iterdir():
                        item.rename(path.parent / item.name)
                else:
                    (path.parent / "user-notes.txt").write_text("keep")
                used = self.budget()["used"]
                with self.assertRaisesRegex(AgentBoxError, "[Dd]elegation input|native round"):
                    self.native_result()
                self.assertEqual(self.budget()["used"], used)
                self.assertNotIn("review", workflow.read_evidence(self.root, self.task))
                if damage in ("replaced-package", "unknown-file"):
                    with self.assertRaisesRegex(AgentBoxError, "replaced|Unknown delegation input"):
                        workflow.cleanup_delegation_input(self.root, descriptor)
                    self.assertEqual(path.read_bytes(), original)
                    if damage == "unknown-file":
                        (path.parent / "user-notes.txt").unlink()
                        self.assertEqual(self.native_result()["reconciliation"]["status"], "applied")
                        self.assertFalse(path.parent.exists())
                elif damage != "missing":
                    workflow.cleanup_delegation_input(self.root, descriptor)
                    self.assertFalse(path.parent.exists())
                    if damage == "symlink":
                        self.assertEqual(target.read_bytes(), original)

    def test_missing_native_patch_page_allows_only_inconclusive(self):
        """A missing patch page permits an INCONCLUSIVE receipt and blocks conclusive verdicts."""
        (self.root / "change.py").write_text("value = 1 / 0\n")
        gw.git(self.root, "add", "change.py")
        gw.git(self.root, "commit", "-m", "Add reviewed change")
        opened = self.native_round()
        handoff = self.delegation_input(opened)
        entry = Path(payload_of(handoff.read_text())["navigation"]["entry"])
        page = entry.with_name("f0001-p000001.txt")
        page.unlink()

        reports = {
            "PASS": "Verdict: PASS\n\nReviewed.\n",
            "NEEDS_WORK": ("Verdict: NEEDS_WORK\n\n"
                           "- [HIGH] change.py:1 — Importing this module raises ZeroDivisionError.\n"),
        }
        input_error = "Delegation input is missing or changed: Cannot verify review navigation"
        for verdict, report in reports.items():
            with self.subTest(verdict=verdict):
                self.assertEqual(provider_runner.review_report(report)["verdict"], verdict)
                with self.assertRaisesRegex(AgentBoxError, input_error):
                    self.native_result(report, round_id=opened["round"])
                self.assertEqual(self.budget()["used"], 0)
                self.assertNotIn("review", workflow.read_evidence(self.root, self.task))

        result = self.native_result(
            f"Verdict: INCONCLUSIVE\n\nUnable to inspect the change because `nav/{page.name}` is missing.\n",
            round_id=opened["round"],
        )
        self.assertEqual((result["verdict"], result["reconciliation"]["status"]), ("INCONCLUSIVE", "applied"))
        self.assertEqual(workflow.read_evidence(self.root, self.task)["review"]["verdict"], "INCONCLUSIVE")
        self.assertFalse(handoff.parent.exists())

    def test_native_inconclusive_preserves_package_with_truncated_navigation_checksums(self):
        """A damaged ownership ledger must leave the package intact and let the verdict close the round."""
        opened = self.native_round()
        package_dir = self.delegation_input(opened).parent
        descriptor = json.loads((package_dir / "descriptor.json").read_text())
        checksums = package_dir / "nav/checksums.sha256"
        checksums.chmod(0o600)
        checksums.write_bytes(checksums.read_bytes()[:-1])
        checksums.chmod(0o400)

        def package_contents():
            return {path.relative_to(package_dir): path.read_bytes() if path.is_file() else None
                    for path in package_dir.rglob("*")}

        remaining = package_contents()

        for operation in (workflow.read_delegation_input, workflow.cleanup_delegation_input):
            with self.subTest(operation=operation.__name__):
                with self.assertRaisesRegex(AgentBoxError, "Invalid review navigation checksum entry"):
                    operation(self.root, descriptor)

        result = self.native_result(
            "Verdict: INCONCLUSIVE\nDamaged nav/checksums.sha256.\n", round_id=opened["round"],
        )
        self.assertEqual((result["verdict"], result["reconciliation"]["status"]), ("INCONCLUSIVE", "applied"))
        self.assertNotIn("pending", workflow.read_review_state(self.root, BINDING, self.task))
        self.assertEqual(package_contents(), remaining)

    def test_native_inconclusive_closes_round_with_unreadable_navigation_checksums(self):
        """An unreadable ledger must allow the verdict to close the round and defer cleanup until repair."""
        opened = self.native_round()
        round_id = opened["round"]
        package_dir = self.delegation_input(opened).parent
        checksums = package_dir / "nav/checksums.sha256"
        checksums.chmod(0o000)
        try:
            result = self.native_result(
                "Verdict: INCONCLUSIVE\nUnable to read nav/checksums.sha256.\n", round_id=round_id,
            )
            self.assertEqual((result["verdict"], result["reconciliation"]["status"]), ("INCONCLUSIVE", "applied"))
            state = workflow.read_review_state(self.root, BINDING, self.task)
            self.assertNotIn("pending", state)
            record, = state["results"]
            self.assertEqual(record["round"], round_id)
            self.assertIs(record["cleanup_pending"], True)
            self.assertTrue(package_dir.is_dir())
        finally:
            if checksums.exists():
                checksums.chmod(0o400)

        retried = self.run_workflow("review-result", "1", f"--round={round_id}", "--reconcile")
        self.assertEqual((retried["verdict"], retried["reconciliation"]["status"]), ("INCONCLUSIVE", "applied"))
        self.assertFalse(package_dir.exists())
        record, = workflow.read_review_state(self.root, BINDING, self.task)["results"]
        self.assertNotIn("cleanup_pending", record)

    def test_native_inconclusive_retries_deferred_cleanup_for_stale_receipt(self):
        """A stale verdict closes the round and can still retire its input once the ledger is readable."""
        opened = self.native_round()
        round_id = opened["round"]
        package_dir = self.delegation_input(opened).parent
        checksums = package_dir / "nav/checksums.sha256"
        checksums.chmod(0o000)
        try:
            (self.root / "later.py").write_text("value = 2\n")
            gw.git(self.root, "add", "later.py")
            gw.git(self.root, "commit", "-m", "Change the reviewed head")

            result = self.native_result(
                "Verdict: INCONCLUSIVE\nUnable to read nav/checksums.sha256.\n", round_id=round_id,
            )
            self.assertEqual((result["verdict"], result["reconciliation"]["status"]), ("INCONCLUSIVE", "stale"))
            self.assertEqual(result["reconciliation"]["changes"], ["head"])
            state = workflow.read_review_state(self.root, BINDING, self.task)
            record, = state["results"]
            self.assertEqual(record["round"], round_id)
            self.assertIs(record["cleanup_pending"], True)
            self.assertTrue(package_dir.is_dir())
        finally:
            if checksums.exists():
                checksums.chmod(0o400)

        retried = self.run_workflow("review-result", "1", f"--round={round_id}", "--reconcile")
        self.assertEqual(retried["reconciliation"]["status"], "stale")
        record, = workflow.read_review_state(self.root, BINDING, self.task)["results"]
        self.assertNotIn("cleanup_pending", record)
        self.assertFalse(package_dir.exists())

    def test_bind_delegation_input_rejects_changed_prepared_manifest(self):
        """Binding must keep the manifest digest published in the handoff."""
        scope = committed_scope(self.root)
        fingerprint = workflow.scope_fingerprint(scope["head"], scope["base_head"])
        identity = workflow.delegation_identity(self.root, BINDING)
        descriptor = workflow.review_descriptor(identity, self.task, fingerprint, "prepared")
        prompt = workflow.reviewer_handoff(
            self.root, "main", self.task, self.task, [self.task], "", scope, "", descriptor["delegation"],
            text_settings=self.config.workflow, text_config=self.config,
        )
        prepared_manifest = payload_of(prompt)["manifest"]
        manifest = Path(prepared_manifest["path"])
        manifest.chmod(0o600)
        manifest.write_bytes(manifest.read_bytes() + b"\n")
        manifest.chmod(0o400)

        with self.assertRaisesRegex(AgentBoxError, "^Review evidence manifest changed before binding$"):
            workflow.bind_delegation_input(
                self.root, descriptor, prompt, local_evidence=True, expected_manifest_sha256=prepared_manifest["sha256"],
            )

    def replace_review_metadata_and_navigation(self, package_dir, original_descriptor):
        """Use a genuine foreign round so its replacement metadata can authenticate its pages."""
        (self.root / "foreign.py").write_text("value = 2\n")
        gw.git(self.root, "add", "foreign.py")
        gw.git(self.root, "commit", "-m", "Create foreign review evidence")
        scope = committed_scope(self.root)
        fingerprint = workflow.scope_fingerprint(scope["head"], scope["base_head"])
        identity = workflow.delegation_identity(self.root, BINDING)
        foreign = workflow.review_descriptor(identity, self.task, fingerprint, "foreign")
        prompt = workflow.reviewer_handoff(
            self.root, "main", self.task, self.task, [self.task], "", scope, "", foreign["delegation"],
            text_settings=self.config.workflow, text_config=self.config,
        )
        workflow.bind_delegation_input(self.root, foreign, prompt, local_evidence=True)
        foreign_dir = workflow.delegation_input_path(self.root, foreign)
        self.assertNotEqual(foreign["input"]["manifest_sha256"], original_descriptor["input"]["manifest_sha256"])

        for name in ("descriptor.json", "manifest.json"):
            target = package_dir / name
            target.unlink()
            shutil.copy2(foreign_dir / name, target)
        nav = package_dir / "nav"
        shutil.rmtree(nav)
        shutil.copytree(foreign_dir / "nav", nav)
        expected = {page.name: page.read_bytes() for page in (foreign_dir / "nav").iterdir()}
        self.assertIn("f0001-p000001.txt", expected)
        return expected

    def test_cleanup_delegation_input_rejects_foreign_manifest_and_navigation(self):
        """Cleanup must preserve foreign pages even when the replacement metadata authenticates them."""
        opened = self.native_round()
        package_dir = self.delegation_input(opened).parent
        descriptor = json.loads((package_dir / "descriptor.json").read_text())
        expected = self.replace_review_metadata_and_navigation(package_dir, descriptor)

        with self.assertRaisesRegex(AgentBoxError, "Review evidence manifest changed"):
            workflow.cleanup_delegation_input(self.root, descriptor)
        self.assertEqual({page.name: page.read_bytes() for page in (package_dir / "nav").iterdir()}, expected)

    def test_next_native_round_uses_saved_binding_to_retire_abandoned_input(self):
        """An abandoned round cannot grant ownership through replacement metadata."""
        opened = self.native_round()
        package_dir = self.delegation_input(opened).parent
        descriptor = json.loads((package_dir / "descriptor.json").read_text())
        state = workflow.read_review_state(self.root, BINDING, self.task)
        self.assertEqual(state["pending_input"], {
            key: descriptor["input"][key] for key in ("directory", "manifest_sha256")
        })
        expected = self.replace_review_metadata_and_navigation(package_dir, descriptor)
        workflow.check_input_directory(package_dir)

        next_round = self.native_round()
        self.assertNotEqual(next_round["round"], opened["round"])
        self.assertEqual({page.name: page.read_bytes() for page in (package_dir / "nav").iterdir()}, expected)

    def test_native_result_uses_saved_binding_after_metadata_and_navigation_replacement(self):
        """A self-consistent replacement cannot earn a PASS or become a cleanup target."""
        opened = self.native_round()
        round_id = opened["round"]
        package_dir = self.delegation_input(opened).parent
        descriptor_path = package_dir / "descriptor.json"
        manifest_path = package_dir / "manifest.json"
        descriptor = json.loads(descriptor_path.read_text())
        manifest = json.loads(manifest_path.read_text())
        state = workflow.read_review_state(self.root, BINDING, self.task)

        foreign_patch = Path(self.directory.name) / "foreign.diff"
        foreign_patch.write_bytes(
            b"diff --git a/foreign.py b/foreign.py\nnew file mode 100644\n"
            b"--- /dev/null\n+++ b/foreign.py\n@@ -0,0 +1 @@\n+foreign = True\n"
        )
        nav = package_dir / "nav"
        shutil.rmtree(nav)
        _, manifest["navigation"] = workflow.build_review_navigation(
            package_dir, foreign_patch, b"A\tforeign.py\n", manifest["boundaries"],
        )
        manifest_bytes = json.dumps(manifest).encode()
        descriptor["input"]["manifest_sha256"] = hashlib.sha256(manifest_bytes).hexdigest()
        self.assertNotEqual(descriptor["input"]["manifest_sha256"], state["pending_input"]["manifest_sha256"])
        workflow.atomic_write_bytes(manifest_path, manifest_bytes, 0o400)
        workflow.atomic_write_text(descriptor_path, json.dumps(descriptor), 0o400)
        workflow.check_input_directory(package_dir)
        expected = {page.name: page.read_bytes() for page in nav.iterdir()}

        with self.assertRaisesRegex(AgentBoxError, "Native review input binding differs from the pending round"):
            self.native_result("Verdict: PASS\n\nReviewed.\n", round_id=round_id)
        self.assertEqual(workflow.read_review_state(self.root, BINDING, self.task), state)

        result = self.native_result("Verdict: INCONCLUSIVE\nChanged review input binding.\n", round_id=round_id)
        self.assertEqual((result["verdict"], result["reconciliation"]["status"]), ("INCONCLUSIVE", "applied"))
        state = workflow.read_review_state(self.root, BINDING, self.task)
        self.assertNotIn("pending", state)
        record, = state["results"]
        self.assertIs(record["cleanup_pending"], True)
        self.assertEqual({page.name: page.read_bytes() for page in nav.iterdir()}, expected)

    def test_native_inconclusive_preserves_replaced_full_diff(self):
        """An unrelated file at the original patch path must survive cleanup."""
        opened = self.native_round()
        full_diff = self.delegation_input(opened).parent / "full.diff"
        foreign_content = b"Unrelated content to preserve.\n"
        workflow.atomic_write_bytes(full_diff, foreign_content, 0o400)

        result = self.native_result(
            "Verdict: INCONCLUSIVE\nChanged full.diff.\n", round_id=opened["round"],
        )
        self.assertEqual((result["verdict"], result["reconciliation"]["status"]), ("INCONCLUSIVE", "applied"))
        record, = workflow.read_review_state(self.root, BINDING, self.task)["results"]
        self.assertIs(record["cleanup_pending"], True)
        self.assertEqual(full_diff.read_bytes(), foreign_content)

    def test_native_inconclusive_preserves_replaced_required_reading_page(self):
        """An unrelated file at a mandatory reading path must survive cleanup."""
        opened = self.native_round()
        page = self.delegation_input(opened).parent / "page-000001.txt"
        foreign_content = b"Foreign required reading page to preserve.\n"
        self.assertTrue(page.is_file())
        workflow.atomic_write_bytes(page, foreign_content, 0o400)

        result = self.native_result(
            "Verdict: INCONCLUSIVE\nChanged page-000001.txt.\n", round_id=opened["round"],
        )
        self.assertEqual((result["verdict"], result["reconciliation"]["status"]), ("INCONCLUSIVE", "applied"))
        record, = workflow.read_review_state(self.root, BINDING, self.task)["results"]
        self.assertIs(record["cleanup_pending"], True)
        self.assertEqual(page.read_bytes(), foreign_content)

    def test_next_native_round_retries_interrupted_abandoned_cleanup(self):
        """A newer reservation must retain the abandoned package binding for the next cleanup."""
        first = self.native_round()
        first_dir = self.delegation_input(first).parent
        first_input = workflow.read_review_state(self.root, BINDING, self.task)["pending_input"]

        with patch.object(workflow, "cleanup_input_directory", side_effect=[OSError("Interrupted cleanup")]) as cleanup:
            second = self.native_round()
        cleanup.assert_called_once_with(first_dir, first_input["directory"], manifest_sha256=first_input["manifest_sha256"])
        state = workflow.read_review_state(self.root, BINDING, self.task)
        self.assertEqual(state["pending"], second["round"])
        self.assertEqual(state["abandoned_inputs"], [{"round": first["round"], **first_input}])
        self.assertTrue(first_dir.is_dir())

        self.run_workflow("review-budget", "1", "--reason", "Resume after the cleanup interruption")
        third = self.native_round()
        state = workflow.read_review_state(self.root, BINDING, self.task)
        self.assertEqual(state["pending"], third["round"])
        self.assertNotIn("abandoned_inputs", state)
        self.assertFalse(first_dir.exists())
        self.assertFalse(self.delegation_input(second).parent.exists())

    def test_managed_timeout_cleanup_uses_bound_descriptor(self):
        """A managed timeout must preserve foreign pages authenticated by a substituted descriptor."""
        expected = {}

        def provider(route, role, root, prompt, *, read_paths, **kwargs):
            package_dir = Path(read_paths[0])
            descriptor = json.loads((package_dir / "descriptor.json").read_text())
            expected.update(self.replace_review_metadata_and_navigation(package_dir, descriptor))
            raise provider_runner.ProviderFailure("Provider timed out", "timeout")

        with patch.object(workflow, "run", side_effect=managed_runner(provider)) as runner:
            with self.assertRaisesRegex(AgentBoxError, "Review evidence manifest changed"):
                self.run_workflow("review", "1", "--managed")

        runner.assert_called_once()
        nav = Path(runner.call_args.kwargs["read_paths"][0]) / "nav"
        self.assertEqual({page.name: page.read_bytes() for page in nav.iterdir()}, expected)

    def test_cleanup_retry_rejects_changed_manifest_after_navigation_removal(self):
        """A retry still authenticates the manifest before using it to identify owned files."""
        opened = self.native_round()
        package_dir = self.delegation_input(opened).parent
        descriptor = json.loads((package_dir / "descriptor.json").read_text())
        shutil.rmtree(package_dir / "nav")

        extra = package_dir / "extra.txt"
        content = b"Unrelated file to preserve.\n"
        extra.write_bytes(content)
        manifest_path = package_dir / "manifest.json"
        manifest = json.loads(manifest_path.read_text())
        manifest["artifacts"][extra.name] = {"path": str(extra), "sha256": hashlib.sha256(content).hexdigest()}
        manifest_path.chmod(0o600)
        manifest_path.write_text(json.dumps(manifest))
        manifest_path.chmod(0o400)

        with self.assertRaisesRegex(AgentBoxError, "Review evidence manifest changed"):
            workflow.cleanup_delegation_input(self.root, descriptor)
        self.assertEqual(extra.read_bytes(), content)

    def test_native_inconclusive_preserves_replaced_navigation_page(self):
        """An intact ledger names the owned bytes, so a replacement must survive cleanup."""
        opened = self.native_round()
        page = self.delegation_input(opened).parent / "nav/index-000001.txt"
        foreign_content = b"Foreign page to preserve.\n"
        page.unlink()
        page.write_bytes(foreign_content)
        page.chmod(0o400)

        result = self.native_result(
            "Verdict: INCONCLUSIVE\nChanged nav/index-000001.txt.\n", round_id=opened["round"],
        )
        self.assertEqual((result["verdict"], result["reconciliation"]["status"]), ("INCONCLUSIVE", "applied"))
        record, = workflow.read_review_state(self.root, BINDING, self.task)["results"]
        self.assertIs(record["cleanup_pending"], True)
        self.assertEqual(page.read_bytes(), foreign_content)

    def test_native_inconclusive_does_not_clean_up_files_added_to_navigation_checksums(self):
        """A valid-looking ledger entry must not let cleanup delete a foreign file."""
        opened = self.native_round()
        nav = self.delegation_input(opened).parent / "nav"
        foreign = nav / "index-000099.txt"
        foreign_content = b"Foreign file to preserve.\n"
        foreign.write_bytes(foreign_content)
        foreign.chmod(0o400)

        checksums = nav / "checksums.sha256"
        rows = checksums.read_bytes().splitlines(keepends=True)
        digest = hashlib.sha256(foreign_content).hexdigest()
        rows.append(f"{digest}  {foreign.name}\n".encode("ascii"))
        checksums.chmod(0o600)
        checksums.write_bytes(b"".join(sorted(rows, key=lambda row: row.split(b"  ", 1)[1])))
        checksums.chmod(0o400)

        result = self.native_result(
            "Verdict: INCONCLUSIVE\nChanged nav/checksums.sha256.\n", round_id=opened["round"],
        )
        self.assertEqual((result["verdict"], result["reconciliation"]["status"]), ("INCONCLUSIVE", "applied"))
        self.assertNotIn("pending", workflow.read_review_state(self.root, BINDING, self.task))
        self.assertEqual(foreign.read_bytes(), foreign_content)

    def test_managed_inconclusive_cleans_up_package_with_missing_patch_page(self):
        """A missing page with an intact ownership ledger still allows the round to close and clean up."""
        (self.root / "change.py").write_text("value = 1\n")
        gw.git(self.root, "add", "change.py")
        gw.git(self.root, "commit", "-m", "Add reviewed change")

        def provider(route, role, root, prompt, *, read_paths, **kwargs):
            (Path(read_paths[0]) / "nav/f0001-p000001.txt").unlink()
            return answer("Verdict: INCONCLUSIVE\nMissing nav/f0001-p000001.txt.\n")

        with patch.object(workflow, "run", side_effect=managed_runner(provider)) as runner:
            result = self.run_workflow("review", "1", "--managed")

        runner.assert_called_once()
        self.assertEqual((result["verdict"], result["reconciliation"]["status"]), ("INCONCLUSIVE", "applied"))
        self.assertNotIn("pending", workflow.read_review_state(self.root, BINDING, self.task))
        self.assertFalse(self.delegation_input(result).parent.exists())

    def test_managed_invalid_input_reconciles_deferred_cleanup(self):
        """A missing patch page blocks acceptance and leaves owned evidence eligible for cleanup."""
        (self.root / "change.py").write_text("value = 1\n")
        gw.git(self.root, "add", "change.py")
        gw.git(self.root, "commit", "-m", "Add reviewed change")

        def provider(route, role, root, prompt, *, read_paths, **kwargs):
            (Path(read_paths[0]) / "nav/f0001-p000001.txt").unlink()
            return answer()

        with patch.object(workflow, "run", side_effect=managed_runner(provider)) as runner:
            result = self.run_workflow("review", "1", "--managed")

        runner.assert_called_once()
        self.assertEqual((result["verdict"], result["reconciliation"]["status"]), ("PASS", "invalid_input"))
        record, = workflow.read_review_state(self.root, BINDING, self.task)["results"]
        self.assertIs(record["cleanup_pending"], True)
        package_dir = self.delegation_input(result).parent
        self.assertTrue(package_dir.is_dir())

        retried = self.run_workflow("review-result", "1", f"--round={result['round']}", "--reconcile")
        self.assertEqual(retried["reconciliation"]["status"], "invalid_input")
        record, = workflow.read_review_state(self.root, BINDING, self.task)["results"]
        self.assertNotIn("cleanup_pending", record)
        self.assertFalse(package_dir.exists())
        self.assertNotIn("review", workflow.read_evidence(self.root, self.task))

    def test_managed_review_verifies_delegation_input_once_before_launch(self):
        """Dispatch verifies the evidence once to avoid rereading the whole package."""
        def provider(*args, **kwargs):
            read_input.assert_called_once()
            return answer()

        with (patch.object(workflow, "read_delegation_input", wraps=workflow.read_delegation_input) as read_input,
              patch.object(workflow, "run", side_effect=managed_runner(provider)) as runner):
            result = self.run_workflow("review", "1", "--managed")

        runner.assert_called_once()
        self.assertEqual(result["reconciliation"]["status"], "applied")

    def test_managed_reviews_use_exact_bytes_and_clean_only_owned_packages(self):
        """A changed input after dispatch keeps the verdict private; a failure retires its input unspent."""
        for outcome in ("success", "failure", "symlink", "replaced-package", "unknown-file"):
            with self.subTest(outcome=outcome):
                workflow.save_review_state(self.root, BINDING, self.task, {"used": 0})
                seen = {}

                def provider(route, actual_role, root, prompt, **kwargs):
                    path = Path(kwargs["read_paths"][0]) / "handoff.txt"
                    seen["path"] = path
                    self.assertEqual(actual_role, "reviewer")
                    self.assertEqual(prompt.encode("utf-8"), path.read_bytes())
                    target = path.parent.with_name(path.parent.name + "-original")
                    if outcome == "failure":
                        timeout()
                    if outcome == "symlink":
                        path.rename(target)
                        path.symlink_to(target)
                    elif outcome == "replaced-package":
                        path.parent.rename(target)
                        path.parent.mkdir(mode=0o700)
                        for item in target.iterdir():
                            item.rename(path.parent / item.name)
                    elif outcome == "unknown-file":
                        (path.parent / "user-notes.txt").write_text("keep")
                    return answer()

                with patch.object(workflow, "run", side_effect=managed_runner(provider)) as runner:
                    if outcome == "failure":
                        with self.assertRaisesRegex(AgentBoxError, "no attempt spent"):
                            self.run_workflow("review", "1", "--managed")
                        self.assertEqual(self.budget()["used"], 0)
                    else:
                        result = self.run_workflow("review", "1", "--managed")
                        self.assertEqual(result["reconciliation"]["status"],
                                         "applied" if outcome == "success" else "invalid_input")
                        self.assertEqual(result["review_budget"]["used"], 1)
                    self.assertEqual(runner.call_count, 1)
                path = seen["path"]
                if outcome == "symlink":
                    self.assertTrue(path.is_symlink())
                elif outcome in ("replaced-package", "unknown-file"):
                    self.assertTrue(path.exists())
                else:
                    self.assertFalse(path.parent.exists())
                self.assertEqual("review" in workflow.read_evidence(self.root, self.task), outcome == "success")

    def test_unpublished_review_input_is_cleaned_after_write_failure(self):
        """A descriptor write failure must not strand an unpublished input."""
        write = workflow.atomic_write_text

        def fail(path, *args, **kwargs):
            if path.name == "descriptor.json":
                raise OSError("disk full")
            return write(path, *args, **kwargs)
        with patch.object(workflow, "atomic_write_text", side_effect=fail):
            with self.assertRaisesRegex(OSError, "disk full"):
                self.native_round()
        self.assertFalse(list(workflow.WORKFLOW_STATE.rglob("handoff.txt")))

    def test_the_task_tier_selects_reviewer_models_only_while_tiers_are_on(self):
        """Tiers off run the role's own list for a tier-labelled task; with no list, review is native only."""
        self.patches[5].stop()  # Exercise the real candidate selection.
        self.task.labels = ["ab:tier:2"]
        self.config.workflow.review.max_rounds = 30
        review = self.config.workflow.review
        for provider in ("codex", "claude"):
            for use_tiers, models, tier_list, expected in ((False, False, True, None), (False, True, True, "global"),
                                                           (True, False, True, "tier"), (True, True, True, "tier"),
                                                           (True, True, False, "global")):
                self.config.workflow.use_tiers = use_tiers
                review.models = [candidate(provider, provider + "-global", "default")] if models else []
                review.tiers["2"] = [candidate(provider, provider + "-tier", "high")] if tier_list else []
                with self.subTest(provider=provider, use_tiers=use_tiers, models=models, tier_list=tier_list), \
                     patch.object(workflow.shutil, "which", side_effect=lambda name, path=None: name), \
                     patch.object(workflow, "run", return_value=answer()) as run:
                    if expected is None:
                        with self.assertRaisesRegex(AgentBoxError, "No reviewer candidates.*--native"):
                            self.run_workflow("review", "1", "--managed")
                        run.assert_not_called()
                        continue
                    result = self.run_workflow("review", "1", "--managed")
                    route = run.call_args.args[0]
                    self.assertEqual(route["model"], provider + "-" + expected)
                    self.assertEqual(route["tier"], 2 if use_tiers else None)
                    if expected == "global":
                        cmd = provider_runner.build_command(route, "reviewer", self.root, self.report)
                        self.assertNotIn("--effort", cmd)
                        self.assertFalse(any("model_reasoning_effort=" in arg for arg in cmd))
                    self.assertEqual(result["verdict"], "PASS")

    def test_a_managed_verdict_replaces_earlier_human_acceptance(self):
        """Starting a review retires acceptance; its PASS becomes the evidence."""
        fingerprint = workflow.scope(self.root, "main")
        workflow.save_evidence(self.root, self.task, {
            "scope": fingerprint, "human_acceptance": {
                "scope": fingerprint, "actor": "1", "reason": "Earlier human decision"}})
        with patch.object(workflow, "run", side_effect=managed_runner(lambda *a, **k: answer())):
            result = self.run_workflow("review", "1", "--brief", str(self.review_brief), "--managed")
        self.assertEqual(result["verdict"], "PASS")
        saved = workflow.read_evidence(self.root, self.task)
        self.assertEqual(saved["review"]["verdict"], "PASS")
        self.assertNotIn("human_acceptance", saved)

    def test_in_flight_verdict_keeps_ordinary_approval_retirement_with_final_review_off(self):
        """The optional final stage cannot change how a single round applies its verdict."""
        self.config.workflow.review.policy = "always"
        self.config.workflow.worker.models = [candidate("codex", "worker", "high")]
        self.run_workflow("validate", "1", "--", "true")
        self.native_round()
        self.run_workflow("approve", "1", "--reason", "Accepted this head while review was open.")
        result = self.native_result("Verdict: NEEDS_WORK\n- [LOW] work.py:1 — Wrong value\n")
        self.assertEqual(result["reconciliation"]["status"], "applied")
        worker = self.run_workflow("inspect", "1")["execution"]["worker"]["managed"]
        self.assertIn(worker, result["next_step"])
        self.assertNotIn("human_acceptance", workflow.read_evidence(self.root, self.task))
        with self.assertRaisesRegex(AgentBoxError, "fresh independent PASS"):
            self.run_workflow("finish", "1")

    def test_native_and_managed_whole_rounds_share_one_neutral_complete_handoff(self):
        """An explicit fresh review must expose the full patch without earlier findings."""
        self.task.description = (
            "## Goal\nCurrent goal.\n\n## Context\nPrevious verdict found an obsolete problem.\n\n"
            "## Acceptance\n- [ ] Current behavior works.\n")
        (self.root / "change.py").write_text("value = 1\n")
        context = b"# adjacent context\r@@ -99 +99 @@\r\n" + b"# adjacent context\n" * 1599
        (self.root / "context.py").write_bytes(context)
        (self.root / os.fsdecode(b"opaque-\xff.py")).write_text("# source with an opaque filename\n")
        self.config.workflow.review.sensitive_paths = ["opaque-*"]
        (self.root / "z.py ").write_text("# trailing spaces in path and contents  \n")
        gw.git(self.root, "add", ".")
        gw.git(self.root, "commit", "-m", "current implementation")
        first = self.native_round("--brief", str(self.review_brief))
        _, first_artifacts = package(payload_of(self.delegation_input(first).read_text()))
        self.assertTrue(all(path.is_file() for path in first_artifacts))
        finding = "value must be bounded before release"
        self.native_result(f"Verdict: NEEDS_WORK\n\n- [HIGH] change.py:1 — {finding}\n")
        self.assertTrue(all(not path.exists() for path in first_artifacts))

        (self.root / "change.py").write_text("value = 2\n")
        gw.git(self.root, "add", ".")
        gw.git(self.root, "commit", "-m", "fix review finding")
        second = self.native_round("--whole-diff", "--brief", str(self.review_brief))
        self.assertNotEqual(first["scope"], second["scope"])
        prompt = self.delegation_input(second).read_text()
        payload = payload_of(prompt)
        manifest, _ = package(payload)
        native_entry = bounded_entry(self, manifest["navigation"])
        self.assertEqual(native_entry.relative_to(Path(payload["manifest"]["path"]).parent).as_posix(),
                         "nav/index-000001.txt")
        self.assertEqual(payload["navigation"]["entry"], str(native_entry))
        native_index = native_entry.read_text()
        self.assertRegex(native_index, r"\tcontext\.py\n  patch=f[0-9]{4}-p000001\.txt")
        self.assertNotIn("(+99)", native_index)
        self.assertRegex(native_index, r"\tz\.py \n  patch=f[0-9]{4}-p000001\.txt")
        self.assertIn(r'opaque-\377.py"', native_index)
        self.assertIn(r"sensitive path opaque-\udcff.py matches opaque-*",
                      self.run_workflow("inspect", "1")["review"]["reasons"])
        diff_args = ["git", "diff", "--no-color", "--no-ext-diff", "--no-textconv", "--find-renames"]
        diff_range = payload["boundaries"]["diff_range"]
        inventory = Path(manifest["artifacts"]["changed-paths.txt"]["path"]).read_bytes()
        diff = Path(manifest["artifacts"]["full.diff"]["path"]).read_bytes()
        self.assertEqual(inventory, subprocess.check_output([*diff_args, "--name-status", diff_range, "--"],
                                                            cwd=self.root))
        self.assertEqual(diff, subprocess.check_output([*diff_args, diff_range, "--"], cwd=self.root))
        self.assertTrue(inventory.endswith(b"z.py \n"))
        self.assertIn(b"\r@@ -99 +99 @@\r\n", diff)
        self.assertTrue(diff.endswith(b"+# trailing spaces in path and contents  \n"))
        self.assertEqual(Path(manifest["artifacts"]["task.md"]["path"]), Path(payload["task_description"]))
        self.assertEqual(Path(payload["task_description"]).read_text(),
                         "# Task (id 1): Task\n\n" + self.task.description.strip() + "\n")
        self.assertIn("Changes and reasons", Path(manifest["artifacts"]["author-report.md"]["path"]).read_text())
        for absent in (finding, "report_schema"):
            self.assertNotIn(absent, prompt)
        for included in ("Current goal", "Previous verdict", "Changes and reasons"):
            self.assertIn(included, prompt)
        self.assertNotIn("+value = 2", prompt)
        self.assertIn("+value = 2", Path(manifest["artifacts"]["full.diff"]["path"]).read_text())
        for present in (gw.head_sha(self.root), "diff_range", "untrusted English brief", "counterexamples",
                        'ask "then what?"', "discard the finding", "Prefer leaving correct code unchanged.",
                        "Verdict: PASS", "[SEVERITY] path:line", "CRITICAL —", "LOW —",
                        "closed by the coordinator"):
            self.assertIn(present, prompt)
        self.adapter.comments.assert_not_called()
        self.native_result()

        seen = []

        def provider(route, role, root, managed_prompt, **kwargs):
            managed_payload = payload_of(managed_prompt)
            managed_manifest, _ = package(managed_payload)
            managed_entry = bounded_entry(self, managed_manifest["navigation"])
            self.assertEqual(managed_entry.relative_to(Path(managed_payload["manifest"]["path"]).parent).as_posix(),
                             "nav/index-000001.txt")
            self.assertEqual(managed_payload["navigation"], {**payload["navigation"], "entry": str(managed_entry)})
            self.assertEqual(managed_entry.read_bytes(), native_index.encode("utf-8"))
            self.assertEqual(Path(managed_manifest["artifacts"]["full.diff"]["path"]).read_bytes(), diff)
            seen.append(managed_prompt)
            return answer()

        with patch.object(workflow, "run", side_effect=managed_runner(provider)):
            self.run_workflow("review", "1", "--brief", str(self.review_brief), "--managed")
        self.assertEqual(seen[0].split("Delegation handoff:\n", 1)[0], prompt.split("Delegation handoff:\n", 1)[0])
        self.assertEqual(payload_of(seen[0])["boundaries"], payload["boundaries"])

    def test_both_review_routes_keep_a_lossless_text_view_of_legacy_encoded_diff(self):
        """Text-only review must distinguish source bytes without changing saved patch line numbers."""
        (self.root / "legacy.py").write_bytes(b"first = 'caf\xe9'\r\nsecond = 'caf\xe8'\n# literal \\xe9\n")
        gw.git(self.root, "add", "legacy.py")
        gw.git(self.root, "commit", "-m", "add legacy source bytes")
        nav_dirs = []

        def check_view(prompt):
            manifest, _ = package(payload_of(prompt))
            navigation = manifest["navigation"]
            self.assertEqual(navigation["encoding"], "escaped-utf-8")
            self.assertIn('"encoding": "escaped-utf-8"', prompt)
            entry = bounded_entry(self, navigation)
            nav_dirs.append(entry.parent)
            self.assertIn(b"\tlegacy.py\n  patch=f0001-p000001.txt", entry.read_bytes())
            shown = entry.with_name("f0001-p000001.txt").read_text()
            self.assertIn("encoding: escaped-utf-8\n", shown)
            self.assertIn(r"first = 'caf\xe9'\x0d", shown)
            self.assertIn(r"second = 'caf\xe8'", shown)
            self.assertIn(r"# literal \\xe9", shown)
            raw = Path(manifest["artifacts"]["full.diff"]["path"]).read_bytes()
            self.assertEqual(reconstruct_patch(entry.parent), raw)

        opened = self.native_round()
        check_view(self.delegation_input(opened).read_text())
        self.native_result()

        def provider(route, role, root, prompt, **kwargs):
            check_view(prompt)
            return answer()

        with patch.object(workflow, "run", side_effect=managed_runner(provider)):
            self.run_workflow("review", "1", "--managed")
        self.assertTrue(all(not path.exists() for path in nav_dirs))

    def test_review_handoff_under_a_linked_storage_parent_matches_the_reader_grant(self):
        """An aliased data directory must not make the first mandatory review page unreadable."""
        from agent_box import role_tools
        parent = Path(self.directory.name)
        alias = parent / "alias"
        alias.symlink_to(parent, target_is_directory=True)
        with patch.object(workflow, "WORKFLOW_STATE", alias / "state"):
            payload = payload_of(self.delegation_input(self.native_round()).read_text())
            manifest, paths = package(payload)
            page = Path(manifest["required_reading"]["path"])
            grant = paths[0].parent.resolve()
            self.assertTrue(all(path.parent == grant for path in paths))
            self.assertIn("agent-box text", role_tools.file_tool(
                self.root, [grant], "inspect_path", {"path": str(page)}))

    def test_minified_patch_line_can_be_read_in_bounded_fragments_at_its_original_number(self):
        """A long source line keeps its patch position across UTF-8 and escaped fragments."""
        content = b"value = '" + ("é字\\n" * 26_000).encode() + b"\xff';\n"
        (self.root / "minified.js").write_bytes(content)
        gw.git(self.root, "add", "minified.js")
        gw.git(self.root, "commit", "-m", "add minified JavaScript fixture")

        prompt = self.delegation_input(self.native_round()).read_text()
        manifest, _ = package(payload_of(prompt))
        entry = bounded_entry(self, manifest["navigation"])
        index = entry.read_bytes()
        self.assertIn(b"\tminified.js\n  patch=f0001-p000001.txt", index)
        match = re.search(rb"hunks=f0001-p000001\.txt@L([0-9]+)\(\+1\)", index)
        self.assertIsNotNone(match)
        source_line = int(match[1]) + 1
        pages = sorted(entry.parent.glob("f0001-p*.txt"))
        self.assertGreater(len(pages), 1)
        rendered = join_fragments(self, pages, str(source_line).encode())
        self.assertEqual(unescape_bytes(rendered), b"+" + content.removesuffix(b"\n"))
        raw = Path(manifest["artifacts"]["full.diff"]["path"]).read_bytes()
        self.assertEqual(reconstruct_patch(entry.parent), raw)
        self.native_result()

    def test_forced_text_diff_with_null_bytes_keeps_searchable_headers(self):
        """Git attributes may put NULs in a text patch even when all bytes decode as UTF-8."""
        (self.root / ".gitattributes").write_text("*.dat diff\n")
        (self.root / "forced.dat").write_bytes(b"first\x00second\tthird\n")
        gw.git(self.root, "add", ".")
        gw.git(self.root, "commit", "-m", "request a text diff for binary data")

        prompt = self.delegation_input(self.native_round()).read_text()
        manifest, _ = package(payload_of(prompt))
        navigation = manifest["navigation"]
        self.assertEqual(navigation["encoding"], "escaped-utf-8")
        entry = bounded_entry(self, navigation)
        self.assertIn(b"\tforced.dat\n", entry.read_bytes())
        raw = Path(manifest["artifacts"]["full.diff"]["path"]).read_bytes()
        self.assertIn(b"+first\x00second\tthird\n", raw)
        raw.decode("utf-8")
        shown = b"".join(page.read_bytes() for page in sorted(entry.parent.glob("f*-p*.txt")))
        self.assertIn(b"+first\\x00second\tthird\n", shown)
        self.assertNotIn(b"\0", shown)
        for line, header in enumerate(raw.splitlines(), 1):
            if header.startswith(b"diff --git "):
                self.assertIn(b"\n%d\t%s\n" % (line, header), shown)
        self.assertEqual(reconstruct_patch(entry.parent), raw)

    def test_small_review_keeps_opaque_paths_distinct_in_navigation(self):
        """Git's quoted filenames must stay distinct in inventory and patch pages."""
        gw.git(self.root, "config", "core.quotePath", "false")
        for name in (b"plain-\xff.py", b"plain-\xfe.py", b"quoted-\t\xff.py", b"plain-\\377.py"):
            (self.root / os.fsdecode(name)).write_text("changed\n")
        gw.git(self.root, "add", ".")
        gw.git(self.root, "commit", "-qm", "add filenames with opaque bytes")

        prompt = self.delegation_input(self.native_round()).read_text()
        payload = payload_of(prompt)
        manifest, _ = package(payload)
        artifacts = manifest["artifacts"]
        entry = bounded_entry(self, manifest["navigation"])
        index = entry.read_text()
        span = payload["boundaries"]["diff_range"]
        raw = gw.git(self.root, "diff", "--name-status", span, "--", raw=True)
        self.assertIn(b"plain-\xff.py", raw)
        inventory = Path(artifacts["changed-paths.txt"]["path"]).read_text()
        patch = Path(artifacts["full.diff"]["path"]).read_text()
        quoted = gw.git(self.root, "-c", "core.quotePath=true", "diff", "--name-status", span, "--", raw=True)
        self.assertEqual(inventory.encode(), quoted)
        for name in (r"plain-\377.py", r"plain-\376.py", r"quoted-\t\377.py", r"plain-\\377.py"):
            self.assertIn(name, index)
            self.assertIn(name, patch)
        self.assertEqual(reconstruct_patch(entry.parent), patch.encode("utf-8"))

    def test_the_handoff_states_the_reviewer_sandbox_instead_of_leaving_it_to_be_found(self):
        """A managed round runs read-only, so an unstated limit costs part of every attempt."""
        prompt = self.delegation_input(self.native_round()).read_text()
        self.assertIn("read-only", prompt)
        self.assertIn("test suite cannot be run", prompt)
        self.assertIn("If mcp__scope__inspect_path is available", prompt)
        self.assertIn("Ignore the CLI working directory", prompt)
        self.assertIn("inspect_path(entry='.')", prompt)
        self.assertIn("recorded-validation.json is null", prompt)
        self.assertIn("list missing validation for this head under limitations", prompt)
        self.assertIn("Do not return INCONCLUSIVE for that reason alone", prompt)
        payload = payload_of(prompt)
        entry = Path(payload["navigation"]["entry"])
        self.assertEqual(entry.relative_to(Path(payload["manifest"]["path"]).parent).as_posix(),
                         "nav/index-000001.txt")
        self.assertIn("Start at navigation.entry (nav/index-000001.txt)", prompt)
        self.assertIn("Resume at the first missing physical line with a narrower slice", prompt)
        self.assertIn("return INCONCLUSIVE with the unresolved page and line range", prompt)

    def test_a_managed_result_cannot_overwrite_a_newer_native_round(self):
        """A saved verdict cannot accept work if another round opens before reconciliation."""
        reconcile = workflow.review_result

        def after_execution(*args, **kwargs):
            with self.assertRaisesRegex(AgentBoxError, "review-result .*--reconcile"):
                self.native_round()
            gw.git(self.root, "commit", "--allow-empty", "-m", "new scope")
            self.native_round()
            return reconcile(*args, **kwargs)

        with patch.object(workflow, "run", side_effect=managed_runner(lambda *args, **kwargs: answer())), \
                patch.object(workflow, "review_result", side_effect=after_execution):
            result = self.run_workflow("review", "1", "--managed")
        self.assertEqual(result["reconciliation"]["status"], "superseded")
        self.assertTrue(Path(result["result_path"]).exists())
        self.assertNotIn("review", workflow.read_evidence(self.root, self.task))
        latest = self.native_result("Verdict: PASS\n\nLatest native.\n")
        self.assertEqual((latest["reconciliation"]["status"], latest["review_budget"]["used"]), ("applied", 2))
        private = json.loads(Path(latest["result_path"]).read_text())
        self.assertIn("Latest native", private["output"]["report"]["text"])

    def test_managed_reviewer_reads_its_own_evidence_before_cleanup(self):
        """The managed scope grant can read a linked patch without opening earlier pages."""
        from agent_box import role_tools

        marker = "MANAGED_REVIEW_DIFF_EVIDENCE"
        (self.root / "earlier.py").write_text("short\n" * 3000)
        (self.root / "managed.py").write_text("short\n" * 200 + marker + "\n" + "short\n" * 200)
        gw.git(self.root, "add", "earlier.py", "managed.py")
        gw.git(self.root, "commit", "-m", "managed evidence fixture")
        artifact_paths = []

        def provider(route, role, root, prompt, *, read_paths, **kwargs):
            manifest, paths = package(payload_of(prompt))
            entry = Path(manifest["navigation"]["entry"])
            artifact_paths.extend([*paths, entry.parent])
            self.assertEqual(list(read_paths), [paths[0].parent])
            self.assertTrue(all(path.is_file() for path in paths))
            index = role_tools.file_tool(root, read_paths, "inspect_path", {"path": str(entry)})
            assert_bounded_page(self, index.encode())
            link = re.search(r"\tmanaged\.py\n[0-9]+\t  patch=(\S+)", index)
            self.assertIsNotNone(link)
            self.assertEqual(link[1], "f0002-p000001.txt")
            page = entry.with_name(link[1])
            seen = set()
            while True:
                self.assertNotIn(page, seen)
                seen.add(page)
                result = role_tools.file_tool(root, read_paths, "inspect_path", {"path": str(page), "limit": 2000})
                assert_bounded_page(self, result.encode())
                if "+" + marker in result:
                    break
                following = re.search(r"^[0-9]+\tNext: (\S+)$", result, re.MULTILINE)
                self.assertIsNotNone(following)
                page = page.with_name(following[1])
            return answer()

        with patch.object(workflow, "run", side_effect=managed_runner(provider)):
            self.assertEqual(self.run_workflow("review", "1", "--managed")["verdict"], "PASS")
        self.assertTrue(artifact_paths and all(not path.exists() for path in artifact_paths))

    def test_native_review_cannot_open_while_the_local_review_lock_is_held(self):
        """A native handoff must leave the active operation's round, budget and input alone."""
        with workflow_state.lock(self.root, "review", task=self.task.id), patch.object(workflow, "run") as provider:
            for flags in ((), ("--native",)):
                with self.subTest(flags=flags), \
                        self.assertRaisesRegex(AgentBoxError, "Another local review operation owns"):
                    self.run_workflow("review", "1", *flags)
        provider.assert_not_called()
        self.assertFalse(workflow.review_budget_path(self.root, BINDING, self.task).exists())
        self.assertFalse((workflow.WORKFLOW_STATE / workflow_state.family_directory(self.root) / "review-inputs").exists())
        self.assertFalse((workflow.WORKFLOW_STATE / "texts").exists())

    def test_native_review_refuses_a_head_that_changes_during_selection(self):
        """A commit made during usage refresh invalidates the round before it publishes input or spends budget."""
        def refresh(provider, **kwargs):
            gw.git(self.root, "commit", "--allow-empty", "-m", "Change head during selection")
            return {}

        with routing_session("claude"), patch.object(workflow, "usage_snapshot", side_effect=refresh) as usage, \
                patch.object(workflow, "run") as run, \
                self.assertRaisesRegex(AgentBoxError, "Code or base changed before review; start a review of the current head"):
            self.run_workflow("review", "1")
        usage.assert_called_once_with("claude", no_cache=True)
        run.assert_not_called()
        self.assertFalse(workflow.review_budget_path(self.root, BINDING, self.task).exists())
        inputs = workflow.WORKFLOW_STATE / workflow_state.family_directory(self.root) / "review-inputs"
        self.assertEqual(list(inputs.glob("*")), [])
        self.assertFalse((workflow.WORKFLOW_STATE / "texts").exists())

    def test_managed_selection_cannot_review_an_obsolete_head(self):
        """Preflight before selection does not replace the check after a slow usage refresh."""
        def select(*args, **kwargs):
            gw.git(self.root, "commit", "--allow-empty", "-m", "Move during selection")
            return selected_route(None, "reviewer", 1)

        with patch.object(workflow, "candidates", side_effect=select), patch.object(workflow, "run") as run, \
             self.assertRaisesRegex(AgentBoxError, "Code or base changed before review"):
            self.run_workflow("review", "1", "--managed")
        run.assert_not_called()
        self.assertFalse(workflow.review_budget_path(self.root, BINDING, self.task).exists())

    def test_known_managed_launch_refusals_precede_the_round(self):
        """Local constraints observed before launch neither open a round nor count as failures."""
        for cause in ("unavailable", "unsupported", "busy"):
            with self.subTest(cause=cause), \
                 patch.object(workflow, "bind_delegation_input") as bind, \
                 patch.object(workflow, "run") as provider, \
                 patch.object(provider_runner.shutil, "which", return_value=None if cause == "unavailable" else "cli"):
                if cause == "unsupported":
                    with patch.object(workflow, "candidates", return_value={
                            **selected_route(None, "reviewer", 1), "provider": "other"}), \
                         self.assertRaisesRegex(AgentBoxError, "Unsupported managed provider"):
                        self.run_workflow("review", "1", "--managed")
                elif cause == "busy":
                    with workflow_state.lock(self.root, "review", task=self.task.id), \
                         patch.object(workflow, "candidates", side_effect=AssertionError("selection consumed")), \
                         self.assertRaisesRegex(AgentBoxError, "Another local review"):
                        self.run_workflow("review", "1", "--managed")
                else:
                    with self.assertRaisesRegex(AgentBoxError, "Cannot find claude CLI"):
                        self.run_workflow("review", "1", "--managed")
                bind.assert_not_called()
                provider.assert_not_called()
                inputs = workflow.WORKFLOW_STATE / workflow_state.family_directory(self.root) / "review-inputs"
                self.assertEqual(list(inputs.glob("*")), [])
        self.assertFalse(workflow.review_budget_path(self.root, BINDING, self.task).exists())

    def test_infrastructure_and_abandoned_native_rounds_preserve_the_answer_streak(self):
        """Only a bad answer can move the stop closer, even after a prior reviewer mistake."""
        with patch.object(workflow, "run", side_effect=provider_runner.VerdictCountError(True)), \
                self.assertRaises(workflow.ProviderFailures):
            self.run_workflow("review", "1", "--managed")
        for category in ("quota", "timeout", "interrupted", "unavailable", "model-unavailable",
                         "authentication", "provider-error", "configuration", "denied", "invalid-report"):
            failure = provider_runner.ProviderFailure("No valid response", category, stage="envelope")
            with self.subTest(category=category), patch.object(workflow, "run", side_effect=failure), \
                    self.assertRaisesRegex(workflow.ProviderFailures, "streak unchanged at 1"):
                self.run_workflow("review", "1", "--managed")
            self.assertEqual((self.budget()["used"], self.budget()["failures"]), (0, 1))
        self.native_round()
        self.native_round()
        self.assertEqual((self.budget()["used"], self.budget()["failures"]), (0, 1))
        self.native_result()
        self.assertEqual((self.budget()["used"], self.budget()["failures"]), (1, 0))

    def test_two_invalid_answers_stop_review_until_the_user_decides(self):
        """A round without a usable answer spends no attempt, but two bad answers require a decision."""
        with patch.object(workflow, "run", side_effect=provider_runner.VerdictCountError(False)) as provider:
            for count in (1, 2):
                with self.assertRaisesRegex(AgentBoxError, f"no attempt spent, failure {count} of 2"):
                    self.run_workflow("review", "1", "--managed")
            self.assertEqual((self.budget()["used"], self.budget()["failures"]), (0, 2))
            for flags in ((), ("--native",)):
                with self.subTest(flags=flags), self.assertRaisesRegex(AgentBoxError, "Review stopped.*user must decide"):
                    self.run_workflow("review", "1", *flags)
            self.assertEqual(provider.call_count, 2)
        budget = self.run_workflow("review-budget", "1", "--reason", "User allows another try")["review_budget"]
        self.assertEqual((budget["failures"], budget["limit"]), (0, 3))
        self.assertNotIn("ceiling", workflow.read_review_state(self.root, BINDING, self.task))
        with patch.object(workflow, "run", side_effect=timeout), self.assertRaises(AgentBoxError):
            self.run_workflow("review", "1", "--managed")
        with patch.object(workflow, "run", return_value=answer()):
            result = self.run_workflow("review", "1", "--managed")
        self.assertEqual((result["review_budget"]["used"], result["review_budget"]["failures"]), (1, 0))

    def test_failed_managed_restatement_leaves_private_streams_for_diagnosis(self):
        """A final parse error costs no attempt and the coordinator can still inspect the capture."""
        def provider(route, role, root, prompt, *, streams, **kwargs):
            run = streams()
            (run / "stdout").write_text('{"type": "turn.completed"}\n')
            (run / "stderr").write_text("warning\n")
            return provider_runner.review_report("No verdict here.\n")

        with patch.object(workflow, "run", side_effect=provider), \
             self.assertRaisesRegex(AgentBoxError, r"no attempt spent, failure 1 of 2 in a row\. Raw streams: ") as raised:
            self.run_workflow("review", "1", "--managed")
        streams = Path(raised.exception.message.rsplit("Raw streams: ", 1)[1])
        self.assertEqual((streams / "1" / "stderr").read_text(), "warning\n")
        self.assertEqual(stat.S_IMODE((streams / "1").stat().st_mode), 0o700)
        self.assertEqual(self.budget()["used"], 0)

    def test_a_killed_managed_review_reads_back_without_charging_a_failure(self):
        """Launcher loss leaves no evidence of a reviewer error and cannot spend the budget."""
        with patch.object(workflow, "run", return_value=answer()):
            self.run_workflow("review", "1", "--managed")
        with patch.object(workflow, "run", side_effect=SystemExit), self.assertRaises(SystemExit):
            self.run_workflow("review", "1", "--managed")
        state = workflow.read_review_state(self.root, BINDING, self.task)
        self.assertEqual((state["used"], state["failures"]), (1, 0))
        with self.assertRaisesRegex(AgentBoxError, "ended without a verdict.*spent no attempt.*streak: 0 of 2"):
            self.run_workflow("review-result", "1")
        self.assertEqual(self.run_workflow("inspect", "1")["review"]["pending_round"],
                         {"round": state["pending"], "backend": "managed", "status": "ended_without_response"})
        with workflow_state.lock(self.root, "review", task=self.task.id):
            with self.assertRaisesRegex(AgentBoxError, "still running"):
                self.run_workflow("review-result", "1", "--round=" + state["pending"])

    def test_interrupted_review_abandons_the_round_without_trying_a_backup(self):
        """A user stop overrides fallback even after an earlier candidate returned an invalid answer."""
        selected = selected_route(None, "reviewer", 1)
        selected["fallbacks"] = [candidate("codex", "other", "high"), candidate("claude", "last", "high")]
        errors = [provider_runner.VerdictCountError(True),
                  provider_runner.ProviderFailure("stopped", "interrupted"), answer()]
        with patch.object(workflow, "candidates", return_value=selected), \
                patch.object(workflow, "run", side_effect=errors) as run, \
                self.assertRaisesRegex(workflow.ProviderFailures, "interrupted"):
            self.run_workflow("review", "1", "--managed")
        self.assertEqual(run.call_count, 2)
        self.assertEqual((self.budget()["used"], self.budget()["failures"]), (0, 0))
        self.assertNotIn("pending", workflow.read_review_state(self.root, BINDING, self.task))
        self.assertNotIn("pending_round", self.run_workflow("inspect", "1")["review"])
        with self.assertRaisesRegex(AgentBoxError, "abandoned"):
            self.run_workflow("review-result", "1")

    def test_termination_during_provider_setup_abandons_the_round(self):
        """The default SIGTERM action would skip the record and leave a round nobody can explain."""
        for signum in provider_runner.CANCEL_SIGNALS:
            # A background shell starts its commands with SIGINT ignored.
            previous = signal.signal(signum, signal.SIG_IGN)
            self.addCleanup(signal.signal, signum, previous)
            with self.subTest(signum=signum), self.assertRaises(KeyboardInterrupt), \
                    patch.object(workflow, "run", side_effect=lambda *args, **kwargs: signal.raise_signal(signum)):
                self.run_workflow("review", "1", "--managed")
            self.assertIs(signal.getsignal(signum), signal.SIG_IGN)
            with self.assertRaisesRegex(AgentBoxError, "abandoned"):
                self.run_workflow("review-result", "1")

    def test_a_stop_during_the_provider_probe_prevents_the_launch(self):
        """A background shell ignores SIGINT, so an unguarded probe would continue into a paid review."""
        previous = signal.signal(signal.SIGINT, signal.SIG_IGN)
        self.addCleanup(signal.signal, signal.SIGINT, previous)
        with patch.object(workflow, "preflight", side_effect=lambda *_: signal.raise_signal(signal.SIGINT)), \
                patch.object(workflow, "run") as run, self.assertRaises(KeyboardInterrupt):
            self.run_workflow("review", "1", "--managed")
        run.assert_not_called()
        self.assertNotIn("pending", workflow.read_review_state(self.root, BINDING, self.task) or {})

    def test_interrupt_between_launches_also_abandons_the_round(self):
        """Ctrl+C outside the provider's signal guard still ends a live dispatch."""
        with patch.object(workflow, "run", side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
            self.run_workflow("review", "1", "--managed")
        self.assertNotIn("pending_round", self.run_workflow("inspect", "1")["review"])
        with self.assertRaisesRegex(AgentBoxError, "abandoned"):
            self.run_workflow("review-result", "1")

    def test_skipping_required_reading_counts_once_without_a_fallback(self):
        """A verdict without its evidence is an invalid answer, even when it looks well formed."""
        selected = selected_route(None, "reviewer", 1)
        selected["fallbacks"] = [candidate("codex", "other", "high")]
        failure = provider_runner.ProviderFailure("missing pages", "invalid-report", stage="evidence")
        with patch.object(workflow, "candidates", return_value=selected), \
                patch.object(workflow, "run", side_effect=failure) as run:
            for count in (1, 2):
                with self.assertRaisesRegex(workflow.ProviderFailures, f"failure {count} of 2"):
                    self.run_workflow("review", "1", "--managed")
            with self.assertRaisesRegex(AgentBoxError, "review-budget"):
                self.run_workflow("review", "1", "--managed")
        self.assertEqual(run.call_count, 2)
        self.assertEqual((self.budget()["used"], self.budget()["failures"]), (0, 2))

    def test_provider_fallbacks_run_within_one_round(self):
        """An unavailable first candidate hands the same round to the next one."""
        selected = selected_route(None, "reviewer", 1)
        selected["fallbacks"] = [{**selected, "provider": "codex", "fallbacks": []}]
        with patch.object(workflow, "candidates", return_value=selected), \
             patch.object(workflow, "run", side_effect=[
                 provider_runner.ProviderFailure("Mock timeout", "timeout"), answer()]) as provider:
            result = self.run_workflow("review", "1", "--managed")
        self.assertEqual([call.args[0]["provider"] for call in provider.call_args_list], ["claude", "codex"])
        self.assertEqual((result["review_budget"]["used"], result["review_budget"]["failures"]), (1, 0))
        self.assertEqual(result["route"]["provider"], "codex")
        self.assertEqual(result["failures"][0]["category"], "timeout")

    def test_exhausted_candidates_count_only_one_invalid_round_even_with_a_timeout(self):
        """One round may see multiple bad answers and an outage without spending multiple failures."""
        selected = selected_route(None, "reviewer", 1)
        selected["fallbacks"] = [candidate("codex", "other", "high"), candidate("claude", "last", "high")]
        errors = [provider_runner.VerdictCountError(True), provider_runner.VerdictCountError(False),
                  provider_runner.ProviderFailure("timeout", "timeout")]
        with patch.object(workflow, "candidates", return_value=selected), \
                patch.object(workflow, "run", side_effect=errors) as run, self.assertRaises(workflow.ProviderFailures):
            self.run_workflow("review", "1", "--managed")
        self.assertEqual(run.call_count, 3)
        self.assertEqual((self.budget()["used"], self.budget()["failures"]), (0, 1))

    def test_raw_streams_stay_until_the_task_is_done(self):
        """A verdict's streams explain an INCONCLUSIVE later; Done is when nobody needs them."""
        def provider(route, role, root, prompt, *, streams, **kwargs):
            (streams() / "stdout").write_text("events\n")
            return answer("Verdict: INCONCLUSIVE\n\nInput files not found.\n")

        with patch.object(workflow, "run", side_effect=managed_runner(provider)):
            self.run_workflow("review", "1", "--managed")
        result = self.run_workflow("review-result", "1")
        self.assertEqual(result["verdict"], "INCONCLUSIVE")
        self.assertEqual((Path(result["stream_path"]) / "1" / "stdout").read_text(), "events\n")
        from agent_box.branch_cleanup import discard_review_streams
        self.assertNotIn("review_streams_error", discard_review_streams({}, self.root, self.task))
        self.assertFalse(Path(result["stream_path"]).exists())
        self.assertNotIn("stream_path", self.run_workflow("review-result", "1"))

    def test_review_budget_counts_verdicts_across_scope_changes(self):
        """Neither a new commit nor the backend replenishes the attempts a task has spent."""
        self.config.workflow.review.max_rounds = 1
        with patch.object(workflow, "run", return_value=answer()):
            first = self.run_workflow("review", "1", "--managed")
        self.assertEqual((first["review_budget"]["used"], first["review_budget"]["remaining"]), (1, 0))
        gw.git(self.root, "commit", "--allow-empty", "-m", "new work")
        for flags in ((), ("--native",)):
            with self.subTest(flags=flags), patch.object(workflow, "run") as provider, \
                 self.assertRaisesRegex(AgentBoxError, "budget exhausted.*review-budget 1 --limit TOTAL"):
                self.run_workflow("review", "1", *flags)
            provider.assert_not_called()
        self.run_workflow("review-budget", "1", "--limit", "2", "--reason", "User grants one round")
        opened = self.native_round()
        self.assertNotIn("User grants one round", self.delegation_input(opened).read_text())
        self.assertEqual(self.native_result()["review_budget"]["used"], 2)

    def test_review_budget_lock_corruption_and_binding_isolation(self):
        """Concurrent rounds and unreadable counters fail closed; other projects are distinct."""
        with workflow_state.lock(self.root, "review-budget", task=self.task.id), \
             self.assertRaisesRegex(AgentBoxError, "Another local review-budget"):
            workflow.start_review(self.root, BINDING, self.task, 1, "round", "scope", "managed")
        workflow.start_review(self.root, BINDING, self.task, 1, "round", "scope", "managed")
        self.assertEqual(self.budget()["failures"], 0)
        other = Binding("vikunja", "https://tasks.example", "other")
        self.assertEqual(workflow.read_review_budget(self.root, other, self.task, 1)["failures"], 0)
        path = workflow.review_budget_path(self.root, BINDING, self.task)
        for malformed in ("broken", "{}", '{"used":true}', '{"used":-1}', '{"used":0,"failures":-1}'):
            path.write_text(malformed)
            with self.subTest(malformed=malformed), self.assertRaisesRegex(AgentBoxError, "Cannot read review budget"):
                workflow.start_review(self.root, BINDING, self.task, 1, "round", "scope", "managed")

    def test_failed_budget_write_cannot_dispatch_an_unaccounted_review(self):
        """Preflight may prepare input, but a failed round start never returns it or reaches a provider."""
        for flags in ((), ("--native",)):
            with self.subTest(flags=flags), \
                 patch.object(workflow, "save_review_state", side_effect=OSError("disk failure")), \
                 patch.object(workflow, "reviewer_handoff", wraps=workflow.reviewer_handoff), \
                 patch.object(workflow, "run") as provider, \
                 self.assertRaisesRegex(OSError, "disk failure"):
                self.run_workflow("review", "1", *flags)
            provider.assert_not_called()

    def test_invalid_proxy_is_refused_without_charging_the_review_budget(self):
        """A bad local transport setting must be recoverable without manual budget changes."""
        self.config.agents.proxy.enabled = True
        self.config.agents.proxy.url = 'not-an-http-endpoint'
        expected = self.budget()
        with patch.object(workflow, 'run') as provider:
            for _ in range(2):
                with self.assertRaisesRegex(AgentBoxError, 'Agent HTTP proxy needs'):
                    self.run_workflow('review', '1', '--managed')
            provider.assert_not_called()
        self.assertEqual(self.budget(), expected)

    def test_budget_decision_is_absolute_idempotent_and_preserves_acceptance(self):
        """Retrying a budget decision never grants more attempts or alters review evidence."""
        state = {"used": 3, "failures": 2, "pending": "existing-round", "annotation": "Preserved opaque state"}
        workflow.save_review_state(self.root, BINDING, self.task, state)
        accepted = {"scope": workflow.scope(self.root, "main"), "validation": {"exit": 0}, "review": {"verdict": "PASS"}}
        workflow.save_evidence(self.root, self.task, accepted)
        for task_state in ("In progress", "In review"):
            self.task.state = task_state
            budget = self.run_workflow("review-budget", "1", "--limit", "6", "--reason", "User grants three more")["review_budget"]
            self.assertEqual((budget["used"], budget["configured_limit"], budget["limit"], budget["remaining"]),
                             (3, 3, 6, 3))
            self.assertEqual(workflow.read_review_state(self.root, BINDING, self.task),
                             {**state, "failures": 0, "ceiling": 6, "ceiling_reason": "User grants three more"})
            self.assertEqual(workflow.read_evidence(self.root, self.task), accepted)
        limited = self.run_workflow("review-budget", "1", "--limit", "0", "--reason", "User stops further attempts")
        self.assertEqual((limited["review_budget"]["used"], limited["review_budget"]["remaining"]), (3, 0))

    def test_budget_decision_refuses_invalid_input_ownership_and_corrupt_state(self):
        """Only the assigned coordinator can change a valid budget for active work."""
        for flags in (("--limit", "-1", "--reason", "User decision"), ("--limit", "6", "--reason", " ")):
            with self.subTest(flags=flags), self.assertRaisesRegex(AgentBoxError, "non-empty reason.*nonnegative limit"):
                self.run_workflow("review-budget", "1", *flags)
        for state, assignees in (("Done", ["1"]), ("In progress", ["someone-else"]), ("In review", [])):
            self.task.state, self.task.assignees = state, assignees
            with self.subTest(state=state, assignees=assignees), self.assertRaisesRegex(AgentBoxError, "current user's In progress or In review"):
                self.run_workflow("review-budget", "1", "--reason", "User decision")
        self.task.state, self.task.assignees = "In progress", ["1"]
        self.assertFalse(workflow.review_budget_path(self.root, BINDING, self.task).exists())
        for bad in ({"ceiling": True, "ceiling_reason": "Reason"}, {"ceiling": 6},
                    {"ceiling": -1, "ceiling_reason": "Reason"}):
            workflow.save_review_state(self.root, BINDING, self.task, {"used": 0, **bad})
            with self.subTest(bad=bad), self.assertRaisesRegex(AgentBoxError, "Cannot read review budget"):
                self.run_workflow("review-budget", "1", "--limit", "6", "--reason", "Must not repair corruption")

    def test_policy_skipped_review_opens_no_round(self):
        """A policy decision is not an independent review attempt."""
        self.config.workflow.review.policy = "off"
        for flags in ((), ("--native",)):
            result = self.run_workflow("review", "1", *flags)
            self.assertEqual((result["review"]["verdict"], result["review_budget"]["used"]), ("SKIPPED", 0))

    def test_a_card_with_any_sections_is_reviewed_with_its_parent_and_without_comments(self):
        """Headings are not parsed: every card reaches the reviewer whole, and discussion never does."""
        parent = Task("7", "1", "Parent", description="Free-form parent goal.\n\n## Release Conditions\nKeep hidden rule.")
        self.task.parent = "7"
        self.task.description = "No headings at all.\n- [x] checked item\n## Mystery\n```python\nunclosed fence"
        self.adapter.comments.return_value = [{"comment": "PRIVATE_DISCUSSION"}]
        gw.git(self.root, "branch", "ab/7-parent")
        with patch.object(workflow, "resolve", return_value=(parent, {"branch": "ab/7-parent", "base": "main"},
                                                             {"branch": "ab/1-task"}, "main")):
            opened = self.native_round()
        manifest, paths = package(payload_of(self.delegation_input(opened).read_text()))
        self.assertEqual(sorted(manifest["artifacts"]), ["changed-paths.txt", "full.diff", "parent.md",
                                                         "recorded-validation.json", "task.md"])
        self.assertIn("unclosed fence", Path(manifest["artifacts"]["task.md"]["path"]).read_text())
        self.assertIn("- [ ] checked item", Path(manifest["artifacts"]["task.md"]["path"]).read_text())
        self.assertIn("Keep hidden rule.", Path(manifest["artifacts"]["parent.md"]["path"]).read_text())
        self.assertTrue(all("PRIVATE_DISCUSSION" not in path.read_text() for path in paths))
        self.adapter.comments.assert_not_called()

    def test_every_description_heading_maps_the_visible_number_to_the_id(self):
        """Cards cite tasks as #N or by ID; a heading with only one left the reviewer unable to match them."""
        parent = Task("607", "84", "Parent", description="See #59.", number=141,
                      url="https://tracker.example/tasks/607")
        child = Task("608", "84", "Child", description="Blocked by 607.", parent="607", number=142,
                     url="https://tracker.example/tasks/608")
        descriptions = workflow.review_descriptions(child, parent, [parent, child])
        self.assertTrue(descriptions["task.md"].startswith(
            "# Task #142 (id 608, https://tracker.example/tasks/608): Child\n"))
        self.assertTrue(descriptions["parent.md"].startswith(
            "# Task #141 (id 607, https://tracker.example/tasks/607): Parent\n"))

    def test_a_parent_review_carries_every_subtask_description(self):
        """The final review checks acceptance that lives in the subtasks: one file each, all in required reading."""
        with tempfile.TemporaryDirectory() as directory:
            root = repository(directory)
            gw.git(root, "switch", "-c", "ab/7-parent")
            parent = Task("7", "1", "Parent", description="Parent goal", children=["8", "9"])
            children = [Task("8", "1", "First", description="First acceptance", parent="7"),
                        Task("9", "1", "Second", description="Second acceptance", parent="7")]
            prompt = workflow.reviewer_handoff(root, "main", parent, parent, [children[1], parent, children[0]],
                                               None, committed_scope(root), "", "parent",
                                               text_settings=WorkflowConfig(text_max_bytes=1048576))
            path = workflow.review_evidence_path(root, "7", "parent")
            self.assertEqual(sorted(item.name for item in path.iterdir()),
                             ["changed-paths.txt", "full.diff", "handoff.txt", "manifest.json", "nav",
                              "page-000001.txt", "recorded-validation.json", "subtask-1.md", "subtask-2.md", "task.md"])
            self.assertIn("Second acceptance", (path / "subtask-1.md").read_text())
            self.assertIn("First acceptance", (path / "subtask-2.md").read_text())
            reading = required_reading(prompt)
            self.assertLess(reading.index("Second acceptance"), reading.index("First acceptance"))
            self.assertNotIn("First acceptance", prompt)
            for stray in ("subtask-3.md", "page-000002.txt"):
                (path / stray).write_text("not written by this round")
                with self.assertRaisesRegex(AgentBoxError, "Unknown delegation input content"):
                    workflow.cleanup_review_evidence(path)
                self.assertTrue((path / "page-000001.txt").exists())
                (path / stray).unlink()
            workflow.cleanup_review_evidence(path)
            self.assertFalse(path.exists())

    def test_review_runs_without_a_brief(self):
        """The tracker already holds the requirements; a brief only adds what it lacks."""
        with patch.object(workflow, "run", side_effect=managed_runner(lambda *args, **kwargs: answer())):
            self.assertEqual(self.run_workflow("review", "1", "--managed")["reconciliation"]["status"], "applied")
        self.review_brief.write_text(" \n")
        with self.assertRaisesRegex(AgentBoxError, "handoff brief is empty"):
            self.run_workflow("review", "1", "--brief", str(self.review_brief), "--managed")

    def test_starting_review_retires_human_acceptance_before_a_verdict_exists(self):
        """A pending native round or a failed provider must not leave earlier acceptance usable."""
        self.config.workflow.merge_mode = "local"
        self.task.description = "## Acceptance\n- [x] accepted"
        fingerprint = workflow.scope(self.root, "main")
        for flags in (("--native",), ()):
            with self.subTest(flags=flags):
                workflow.save_evidence(self.root, self.task, {
                    "scope": fingerprint, "validation": {"exit": 0}, "review": {"verdict": "PASS"},
                    "human_acceptance": {"scope": fingerprint, "actor": "1", "reason": "User accepted"}})
                with patch.object(workflow, "run", side_effect=timeout):
                    if flags:
                        self.run_workflow("review", "1", *flags)
                    else:
                        with self.assertRaisesRegex(AgentBoxError, "no attempt spent"):
                            self.run_workflow("review", "1", "--managed")
                saved = workflow.read_evidence(self.root, self.task)
                self.assertNotIn("human_acceptance", saved)
                self.assertNotIn("review", saved)
                with self.assertRaisesRegex(AgentBoxError, "PASS review"):
                    self.run_workflow("finish", "1")


class FinalReviewTests(WorkflowCase):

    def setUp(self):
        super().setUp()
        settings = self.config.workflow.review
        self.final = candidate("codex", "chosen-final-model", "high")
        settings.models.append(self.final)
        settings.final_review = True
        settings.final_reviewer = self.final.copy()
        settings.max_files = 2
        settings.max_rounds = 6
        settings.incremental = "LOW"
        (self.root / "work.py").write_text("value = 1\n")
        (self.root / "other.py").write_text("value = 1\n")
        gw.git(self.root, "add", "work.py", "other.py")
        gw.git(self.root, "commit", "-m", "implementation")

    def fix(self):
        (self.root / "work.py").write_text("value = 2\n")
        gw.git(self.root, "commit", "-am", "fix finding")

    def test_final_reviewer_focuses_on_its_fixes_and_its_pass_carries_only_for_that_candidate(self):
        """A small correction stays with the final reviewer and a replacement must make its own decision."""
        (self.root / "work.py").write_text("value = 1\n" + "# context\n" * 30)
        gw.git(self.root, "commit", "-am", "add context")
        findings = answer("Verdict: NEEDS_WORK\n- [HIGH] work.py:1 — Wrong value\n")
        reports = iter([answer(), findings, answer()])
        with routing_session("claude"), patch.object(workflow, "run", side_effect=managed_runner(
                lambda *args, **kwargs: next(reports))):
            self.run_workflow("review", "1", "--managed")
            previous = self.run_workflow("review", "1", "--managed")
            (self.root / "work.py").write_text("value = 2\n" + "# context\n" * 30)
            gw.git(self.root, "commit", "-am", "fix value")
            passed = self.run_workflow("review", "1", "--managed")
        self.assertEqual(passed["focused"]["source"]["round"], previous["round"])
        self.assertEqual(passed["final_review"]["stage"], "complete")
        gw.git(self.root, "switch", "main")
        gw.git(self.root, "commit", "--allow-empty", "-m", "base moved")
        gw.git(self.root, "switch", "ab/1-task")
        gw.git(self.root, "merge", "--no-edit", "main")
        review = self.run_workflow("inspect", "1")["review"]
        self.assertEqual(review["carried"]["round"], passed["round"])
        self.assertEqual(review["final_review"]["stage"], "complete")
        settings = self.config.workflow.review
        settings.final_reviewer = settings.models[0].copy()
        self.assertTrue(self.run_workflow("inspect", "1")["review"]["required"])

    def test_initial_needs_work_identifies_the_reviewer_who_answered(self):
        """An initial verdict and the final candidate at launch carry different identities."""
        findings = answer("Verdict: NEEDS_WORK\n- [LOW] work.py:1 — Wrong value\n")
        with routing_session("claude"), patch.object(workflow, "run", side_effect=managed_runner(
                lambda *args, **kwargs: findings)):
            result = self.run_workflow("review", "1", "--managed")
        self.assertEqual((result["route"]["provider"], result["route"]["model"], result["verdict"]),
                         ("claude", "m", "NEEDS_WORK"))
        final = result["final_review"]
        self.assertEqual((final["round_stage"], final["stage"], final["candidate_at_launch"]),
                         ("initial", "initial", self.final))
        self.assertNotIn("round_reviewer", final)

    def test_applied_initial_pass_requires_final_and_fixes_stay_with_final_reviewer(self):
        """A tiny fix after an initial PASS still needs final acceptance on the updated full diff."""
        self.config.workflow.merge_mode = "local"
        self.task.description = "## Acceptance\n- [x] requirement"
        findings = answer("Verdict: NEEDS_WORK\n- [LOW] work.py:1 — Wrong value\n")

        def review(route, role, root, prompt, **kwargs):
            if route["model"] == self.final["model"]:
                manifest, _ = package(payload_of(prompt))
                self.assertIn("other.py", Path(manifest["artifacts"]["full.diff"]["path"]).read_text())
                if gw.git(self.root, "log", "-1", "--format=%s") != "fix finding":
                    return findings
            return answer()

        with routing_session("claude"), patch.object(workflow, "run", side_effect=managed_runner(review)) as run:
            self.run_workflow("validate", "1", "--", "true")
            first = self.run_workflow("review", "1", "--managed")
            self.assertEqual((first["final_review"]["round_stage"], first["final_review"]["stage"]), ("initial", "final"))
            with self.assertRaisesRegex(AgentBoxError, "PASS from the configured final reviewer"):
                self.run_workflow("finish", "1")
            self.task.state = "In review"
            self.assertIn("This head requires a PASS from the configured final reviewer",
                          self.run_workflow("land", "1", "inspect")["blockers"])
            self.task.state = "In progress"
            inspected = self.run_workflow("inspect", "1")
            self.assertEqual(inspected["execution"]["reviewer"]["models"], "workflow.review.final_reviewer")
            self.assertEqual(self.run_workflow("review", "1", "--managed")["verdict"], "NEEDS_WORK")
            self.fix()
            self.run_workflow("validate", "1", "--", "true")
            inspected = self.run_workflow("inspect", "1")
            self.assertIsNone(inspected["review"]["delta"])
            self.assertTrue(inspected["review"]["required"])
            with self.assertRaisesRegex(AgentBoxError, "PASS from the configured final reviewer"):
                self.run_workflow("finish", "1")
            self.assertEqual(self.run_workflow("review", "1", "--managed")["final_review"]["stage"], "complete")
            self.assertEqual(self.run_workflow("finish", "1")["state"], "In review")
            self.task.state = "In review"
            self.assertEqual(self.run_workflow("land", "1", "inspect")["blockers"], [])
            self.assertIn("no round started", self.run_workflow("review", "1", "--managed")["outcome"])
        self.assertEqual([call.args[0]["model"] for call in run.call_args_list],
                         ["m", self.final["model"], self.final["model"]])

    def test_final_fallback_with_findings_keeps_the_next_round_on_the_final_reviewer(self):
        """Routing uses the reviewer who answered, including a final reviewer reached as fallback."""
        def review(route, *args, **kwargs):
            if route["model"] == "m":
                raise provider_runner.ProviderFailure("test quota", "quota")
            if gw.git(self.root, "log", "-1", "--format=%s") != "fix finding":
                return answer("Verdict: NEEDS_WORK\n- [LOW] work.py:1 — Wrong value\n")
            return answer()

        with routing_session("claude"), patch.object(workflow, "run", side_effect=managed_runner(review)) as run:
            first = self.run_workflow("review", "1", "--managed")
            self.assertEqual(first["route"]["model"], self.final["model"])
            self.assertEqual(first["final_review"]["round_stage"], "final")
            self.assertEqual(first["final_review"]["stage"], "final")
            self.fix()
            self.assertEqual(self.run_workflow("review", "1", "--managed")["final_review"]["stage"], "complete")
            self.assertIn("no round started", self.run_workflow("review", "1", "--managed")["outcome"])
            self.assertEqual([call.args[0]["model"] for call in run.call_args_list],
                             ["m", self.final["model"], self.final["model"]])

    def test_integrated_local_head_requires_final_pass_even_with_an_empty_diff(self):
        """Recovery of already integrated work cannot land after only an initial verdict."""
        self.config.workflow.merge_mode = "local"
        self.task.state = "In review"
        self.task.description = "## Acceptance\n- [x] requirement"
        gw.git(self.root, "branch", "-f", "main", "HEAD")
        with routing_session("claude"), patch.object(workflow, "run", side_effect=managed_runner(
                lambda *args, **kwargs: answer())):
            self.run_workflow("validate", "1", "--", "true")
            self.assertEqual(self.run_workflow("review", "1", "--managed")["final_review"]["stage"], "final")
            self.assertIn("This head requires a PASS from the configured final reviewer",
                          self.run_workflow("land", "1", "inspect")["blockers"])
            with self.assertRaisesRegex(AgentBoxError, "PASS from the configured final reviewer"):
                self.run_workflow("land", "1", "merge")
            self.assertEqual(self.run_workflow("review", "1", "--managed")["final_review"]["stage"], "complete")
            self.assertEqual(self.run_workflow("land", "1", "inspect")["blockers"], [])

    def test_integrated_work_in_progress_needs_scope_recovery_instead_of_a_new_commit(self):
        """An opening verdict records work even if an external integration later hides its diff."""
        self.config.workflow.merge_mode = "local"
        with routing_session("claude"), patch.object(workflow, "run", side_effect=managed_runner(
                lambda *args, **kwargs: answer())):
            self.assertEqual(self.run_workflow("review", "1", "--managed")["final_review"]["stage"], "final")
        gw.git(self.root, "branch", "-f", "main", "HEAD")
        inspected = self.run_workflow("inspect", "1")
        self.assertTrue(inspected["review"]["required"])
        self.assertIn("workflow validate 1", inspected["next_step"])
        self.run_workflow("validate", "1", "--", "true")
        self.assertIn("workflow review 1", self.run_workflow("inspect", "1")["next_step"])

    def test_switching_the_final_model_after_a_fix_preserves_stage(self):
        """A new selection changes who must PASS, without charging another initial round."""
        settings = self.config.workflow.review
        replacement = candidate("codex", "another-final-model", "medium")
        settings.models.append(replacement)
        with routing_session("claude"), patch.object(workflow, "run", side_effect=managed_runner(
                lambda *args, **kwargs: answer())) as run:
            self.assertEqual(self.run_workflow("review", "1", "--managed")["final_review"]["stage"], "final")
            self.fix()
            settings.final_reviewer = replacement.copy()
            self.assertEqual(self.run_workflow("inspect", "1")["review"]["final_review"]["stage"], "final")
            result = self.run_workflow("review", "1", "--managed")
            self.assertEqual(result["final_review"]["stage"], "complete")
            self.assertEqual([call.args[0]["model"] for call in run.call_args_list], ["m", replacement["model"]])

    def test_enabling_final_review_during_an_ordinary_round_preserves_its_applied_transition(self):
        """The final requirement must survive a follow-up that drops below the auto thresholds."""
        settings = self.config.workflow.review
        settings.final_review = False
        install_profiles(self.config)
        with routing_session("claude"):
            opened = self.native_round()
            settings.final_review = True
            first = self.native_result(round_id=opened["round"])
            self.assertEqual(first["final_review"]["stage"], "final")
            gw.git(self.root, "rm", "work.py", "other.py")
            gw.git(self.root, "commit", "-m", "smaller follow-up")
            self.run_workflow("validate", "1", "--", "true")
            with self.assertRaisesRegex(AgentBoxError, "PASS from the configured final reviewer"):
                self.run_workflow("finish", "1")
            with patch.object(workflow, "run", side_effect=managed_runner(lambda *args, **kwargs: answer())) as run:
                self.assertEqual(self.run_workflow("review", "1", "--managed")["final_review"]["stage"], "complete")
                self.assertEqual(run.call_args.args[0]["model"], self.final["model"])

    def test_final_selection_is_inactive_until_the_switch_is_enabled(self):
        """A remembered selection must leave ordinary single-pass acceptance available."""
        self.config.workflow.review.final_review = False
        with routing_session("claude"), patch.object(workflow, "run", side_effect=managed_runner(
                lambda *args, **kwargs: answer())) as run:
            self.run_workflow("validate", "1", "--", "true")
            result = self.run_workflow("review", "1", "--managed")
            self.assertNotIn("final_review", result)
            self.assertEqual((result["route"]["model"], result["verdict"]), ("m", "PASS"))
            self.assertEqual(self.run_workflow("finish", "1")["state"], "In review")
            self.assertEqual(run.call_count, 1)

    def test_subtask_final_fallback_pass_satisfies_both_stages_in_one_round(self):
        """Marked final candidates stay eligible as fallbacks in the effective tier of a child."""
        gw.git(self.root, "branch", "ab/7-parent", "main")
        self.task.parent = "7"
        parent = Task("7", "1", "Parent", state="In progress", assignees=["1"])
        self.adapter.get.side_effect = {"1": self.task, "7": parent}.__getitem__
        resolve = (parent, {"branch": "ab/7-parent", "base": "main"}, {"branch": "ab/1-task"}, "ab/7-parent")
        self.config.workflow.review.tiers["1"] = self.config.workflow.review.models.copy()

        def review(route, *args, **kwargs):
            if route["model"] == "m":
                raise provider_runner.ProviderFailure("test quota", "quota")
            return answer()

        with routing_session("claude"), patch.object(workflow, "resolve", return_value=resolve), \
             patch.object(workflow, "run", side_effect=managed_runner(review)) as run:
            self.run_workflow("validate", "1", "--", "true")
            result = self.run_workflow("review", "1", "--managed")
            self.assertEqual((result["final_review"]["round_stage"], result["final_review"]["stage"]), ("final", "complete"))
            self.assertEqual(self.run_workflow("finish", "1")["state"], "Done")
        self.assertEqual(run.call_count, 2)

    def test_integrated_subtask_final_round_reviews_the_complete_implementation(self):
        """If the parent absorbed the child, an empty diff cannot be the scope of its final review."""
        base = "ab/7-parent"
        gw.git(self.root, "branch", base, "main")
        self.task.parent = "7"
        parent = Task("7", "1", "Parent", state="In progress", assignees=["1"])
        self.adapter.get.side_effect = {"1": self.task, "7": parent}.__getitem__
        resolve = (parent, {"branch": base, "base": "main"}, {"branch": "ab/1-task"}, base)

        def review(route, role, root, prompt, **kwargs):
            if route["model"] == self.final["model"]:
                self.assertIn("review the complete implementation", payload_of(prompt)["scope_note"])
            return answer()

        with routing_session("claude"), patch.object(workflow, "resolve", return_value=resolve), \
             patch.object(workflow, "run", side_effect=managed_runner(review)) as run:
            self.assertEqual(self.run_workflow("review", "1", "--managed")["final_review"]["stage"], "final")
            gw.git(self.root, "branch", "-f", base, "HEAD")
            self.run_workflow("validate", "1", "--", "true")
            inspected = self.run_workflow("inspect", "1")["review"]
            self.assertEqual(inspected["files"], 0)
            self.assertIn("already integrated scope requires acceptance of the original work", inspected["reasons"])
            with self.assertRaisesRegex(AgentBoxError, "PASS from the configured final reviewer"):
                self.run_workflow("finish", "1")
            self.assertEqual(self.run_workflow("review", "1", "--managed")["final_review"]["stage"], "complete")
            self.assertEqual(self.run_workflow("finish", "1")["state"], "Done")
        self.assertEqual([call.args[0]["model"] for call in run.call_args_list], ["m", self.final["model"]])

    def test_final_subtask_integration_requires_the_checked_parent_ref(self):
        """An advance to an ancestor cannot change the subtask scope after acceptance."""
        base = "ab/7-parent"
        gw.git(self.root, "branch", base, "main")
        middle = gw.head_sha(self.root)
        self.fix()
        head = gw.head_sha(self.root)
        self.task.parent = "7"
        parent = Task("7", "1", "Parent", state="In progress", assignees=["1"])
        self.adapter.get.side_effect = {"1": self.task, "7": parent}.__getitem__
        resolve = (parent, {"branch": base, "base": "main"}, {"branch": "ab/1-task"}, base)
        read_ref = gw.local_branch_head
        reads = []

        def read_then_advance(root, branch):
            result = read_ref(root, branch)
            if branch == base:
                reads.append(result)
                if len(reads) == 2:
                    gw.git(root, "update-ref", f"refs/heads/{base}", middle, result)
            return result

        with routing_session("claude"), patch.object(workflow, "resolve", return_value=resolve), \
             patch.object(workflow, "run", side_effect=managed_runner(lambda *a, **k: answer())):
            self.run_workflow("validate", "1", "--", "true")
            self.assertEqual(self.run_workflow("review", "1", "--managed")["final_review"]["stage"], "final")
            self.assertEqual(self.run_workflow("review", "1", "--managed")["final_review"]["stage"], "complete")
            with patch.object(gw, "local_branch_head", side_effect=read_then_advance), \
                 self.assertRaisesRegex(AgentBoxError, "from the checked scope"):
                self.run_workflow("finish", "1")
            self.assertEqual(read_ref(self.root, base), middle)
            self.assertEqual(gw.current_branch(self.root), "ab/1-task")
            self.adapter.set_state.assert_not_called()

            gw.git(self.root, "update-ref", f"refs/heads/{base}", head, middle)
            with self.assertRaisesRegex(AgentBoxError, "No acceptance is recorded"):
                self.run_workflow("finish", "1")
            self.adapter.set_state.assert_not_called()
            self.run_workflow("validate", "1", "--", "true")
            result = self.run_workflow("review", "1", "--managed")
            self.assertEqual((result["final_review"]["round_stage"], result["final_review"]["stage"]), ("final", "complete"))
            self.assertEqual(self.run_workflow("finish", "1")["state"], "Done")
            self.assertEqual(read_ref(self.root, base), head)

    def test_stale_initial_verdict_cannot_advance_a_new_head(self):
        """The descriptor may remember the desired reviewer but only applied PASS advances the stage."""
        install_profiles(self.config)
        with routing_session("claude"):
            opened = self.native_round()
            self.fix()
            result = self.native_result(round_id=opened["round"])
            self.assertEqual(result["reconciliation"]["status"], "stale")
            self.assertEqual(self.run_workflow("inspect", "1")["review"]["final_review"]["stage"], "initial")

    def test_final_stage_can_use_a_matching_native_profile(self):
        """A configured native profile is bound to the final candidate and its exact effort."""
        install_profiles(self.config)
        with routing_session("codex"), patch.object(workflow, "run", side_effect=managed_runner(
                lambda *args, **kwargs: answer())) as run:
            first = self.run_workflow("review", "1")
            self.assertEqual(first["final_review"]["stage"], "final")
            opened = self.run_workflow("review", "1")
            self.assertEqual((opened["launch"], opened["route"]["model"]), ("native", self.final["model"]))
            result = self.run_workflow("review", "1", "--result", str(self.report), "--provider", "codex",
                                       "--model", self.final["model"], "--effort", "high", f"--round={opened['round']}")
            self.assertEqual(result["final_review"]["stage"], "complete")
            self.assertEqual(run.call_count, 1)

    def test_staged_result_defaults_to_the_only_pending_round_and_rejects_an_explicit_stale_id(self):
        """An omitted ID selects the sole reservation while a late launch command stays bound to its own."""
        install_profiles(self.config)
        submit = ("review", "1", "--result", str(self.report), "--provider", "codex",
                  "--model", self.final["model"], "--effort", "high")
        with routing_session("codex"), patch.object(workflow, "run", side_effect=managed_runner(
                lambda *a, **k: answer())):
            self.run_workflow("review", "1", "--managed")
            first = self.native_round()
            self.fix()
            current = self.native_round()
            self.assertIn(f"--round={first['round']}", first["result_command"])
            with self.assertRaisesRegex(AgentBoxError, "no longer pending"):
                self.run_workflow(*submit, f"--round={first['round']}")
            inspected = self.run_workflow("inspect", "1")["review"]
            self.assertEqual(inspected["budget"]["used"], 1)
            self.assertEqual(inspected["pending_round"]["round"], current["round"])
            self.assertEqual(inspected["final_review"]["stage"], "final")
            result = self.run_workflow(*submit)
            self.assertEqual(result["round"], current["round"])
            self.assertEqual(result["final_review"]["stage"], "complete")

    def test_native_and_managed_final_handoffs_keep_their_captured_commits(self):
        """A temporary checkout change must not substitute another diff for the accepted scope."""
        install_profiles(self.config)
        original = gw.head_sha(self.root)
        self.fix()
        changed = gw.head_sha(self.root)
        gw.git(self.root, "reset", "--hard", original)
        build = workflow.reviewer_handoff
        inputs = []

        def while_checkout_has_moved(*args, **kwargs):
            gw.git(self.root, "reset", "--hard", changed)
            try:
                prompt = build(*args, **kwargs)
                payload = payload_of(prompt)
                manifest, _ = package(payload)
                diff = Path(manifest["artifacts"]["full.diff"]["path"]).read_text()
                inputs.append((payload["boundaries"]["head_commit"], diff))
                return prompt
            finally:
                gw.git(self.root, "reset", "--hard", original)

        with routing_session("codex"), patch.object(workflow, "run", side_effect=managed_runner(
                lambda *a, **k: answer())):
            self.run_workflow("review", "1", "--managed")
            with patch.object(workflow, "reviewer_handoff", side_effect=while_checkout_has_moved):
                self.assertEqual(self.native_round()["launch"], "native")
                self.assertEqual(self.run_workflow("review", "1", "--managed")["final_review"]["stage"], "complete")
        self.assertEqual([head for head, _ in inputs], [original, original])
        for _, diff in inputs:
            self.assertIn("+value = 1", diff)
            self.assertNotIn("+value = 2", diff)

    def test_unconfigured_native_pass_on_external_api_does_not_match_built_in_final_route(self):
        """A model name and effort alone cannot identify a native reviewer's API."""
        from agent_box.external_launch import BASELINE_ENV
        settings = self.config.workflow.review
        settings.final_review = False
        settings.models = []
        self.run_workflow("validate", "1", "--", "true")
        baseline = self.root.parent / "api-baseline.json"
        baseline.write_text("{}")
        with routing_session("codex"), patch.dict(os.environ, {BASELINE_ENV: str(baseline)}):
            self.native_round()
            first = self.run_workflow("review", "1", "--result", str(self.report), "--provider", "codex",
                                      "--model", self.final["model"], "--effort", "high")
            self.assertEqual(first["verdict"], "PASS")
        settings.models = [self.final]
        settings.final_review = True
        self.assertEqual(self.run_workflow("inspect", "1")["review"]["final_review"]["stage"], "final")
        with self.assertRaisesRegex(AgentBoxError, "PASS from the configured final reviewer"):
            self.run_workflow("finish", "1")

    def test_result_separates_the_round_from_the_current_final_selection(self):
        """An answer from the former final reviewer must not report the new selection as complete."""
        install_profiles(self.config)
        replacement = candidate("codex", "another-final-model", "medium")
        with routing_session("codex"), patch.object(workflow, "run", side_effect=managed_runner(
                lambda *args, **kwargs: answer())):
            self.run_workflow("review", "1", "--managed")
            opened = self.run_workflow("review", "1")
            self.assertEqual(opened["launch"], "native")
            self.config.workflow.review.models.append(replacement)
            self.config.workflow.review.final_reviewer = replacement
            result = self.run_workflow("review", "1", "--result", str(self.report), "--provider", "codex",
                                       "--model", self.final["model"], "--effort", "high", f"--round={opened['round']}")
            stage = result["final_review"]
            self.assertEqual((stage["stage"], stage["reviewer"]), ("final", replacement))
            self.assertEqual((stage["round_stage"], stage["candidate_at_launch"]), ("final", self.final))
            inspected = self.run_workflow("inspect", "1")["review"]["final_review"]
            self.assertEqual((inspected["stage"], inspected["reviewer"]), ("final", replacement))
            history = self.run_workflow("review-result", "1", f"--round={opened['round']}")
            self.assertEqual(history["route"]["model"], self.final["model"])
            self.assertEqual(history["final_review"], {"round_stage": "final", "candidate_at_launch": self.final})

    def test_approval_recorded_during_a_native_round_survives_reconciliation(self):
        """An already-open round cannot retire the user's newer explicit acceptance."""
        install_profiles(self.config)
        self.run_workflow("validate", "1", "--", "true")
        with routing_session("claude"):
            opened = self.native_round()
            approved = self.run_workflow("approve", "1", "--reason", "Accepted this exact head.")
            self.assertEqual(self.native_result(round_id=opened["round"])["reconciliation"]["status"], "applied")
        self.assertEqual(workflow.read_evidence(self.root, self.task).get("human_acceptance"),
                         approved["human_acceptance"])
        self.assertEqual(self.run_workflow("finish", "1")["state"], "In review")

    def test_prior_human_approval_survives_a_failed_final_round(self):
        """An explicit acceptance survives later review attempts on the same scope."""
        self.run_workflow("validate", "1", "--", "true")
        with routing_session("claude"), patch.object(workflow, "run", side_effect=managed_runner(
                lambda *a, **k: answer())):
            self.assertEqual(self.run_workflow("review", "1", "--managed")["final_review"]["stage"], "final")
        approved = self.run_workflow("approve", "1", "--reason", "Accepted this exact scope.")
        inspected = self.run_workflow("inspect", "1")
        self.assertFalse(inspected["review"]["required"])
        self.assertEqual(inspected["review"]["route"], "explicit human acceptance")
        self.assertIn("workflow finish 1", inspected["next_step"])
        with routing_session("claude"), patch.object(workflow, "run", side_effect=managed_runner(timeout)), \
             self.assertRaises(workflow.ProviderFailures):
            self.run_workflow("review", "1", "--managed")
        self.assertEqual(workflow.read_evidence(self.root, self.task).get("human_acceptance"),
                         approved["human_acceptance"])
        self.assertEqual(self.run_workflow("finish", "1")["state"], "In review")

    def test_reconciling_an_applied_receipt_repeats_only_the_current_next_stage(self):
        """Recovering lost output should name the final stage without replaying a verdict."""
        install_profiles(self.config)
        with routing_session("claude"):
            opened = self.native_round()
            original = self.native_result(round_id=opened["round"])
            reconcile = ("review-result", "1", f"--round={original['round']}", "--reconcile")
            repeated = self.run_workflow(*reconcile)
            self.assertEqual(repeated["final_review"]["stage"], "final")
            self.assertEqual(repeated["review_budget"]["used"], 1)
            self.fix()
            historical = self.run_workflow(*reconcile)
            self.assertEqual(historical["reconciliation"]["status"], "applied")
            self.assertNotIn("stage", historical["final_review"])
            self.assertEqual(historical["review_budget"]["used"], 1)

    def test_an_opening_round_answer_from_the_former_final_keeps_the_stage(self):
        """A fallback or opener that was final at dispatch can lock the stage after a model change."""
        settings = self.config.workflow.review
        replacement = candidate("codex", "another-final-model", "medium")
        settings.models = [self.final, replacement]
        install_profiles(self.config)
        self.report.write_text("Verdict: NEEDS_WORK\n- [LOW] work.py:1 — Wrong value\n")
        with routing_session("codex"):
            opened = self.native_round()
            self.assertEqual(opened["final_review"]["stage"], "initial")
            settings.final_reviewer = replacement.copy()
            result = self.run_workflow("review", "1", "--result", str(self.report), "--provider", "codex",
                                       "--model", self.final["model"], "--effort", "high", f"--round={opened['round']}")
            self.assertEqual((result["final_review"]["round_stage"], result["final_review"]["stage"]),
                             ("final", "final"))
            self.fix()
            self.assertEqual(self.run_workflow("inspect", "1")["review"]["final_review"]["reviewer"], replacement)
            with patch.object(workflow, "run", side_effect=managed_runner(lambda *args, **kwargs: answer())) as run:
                self.assertEqual(self.run_workflow("review", "1", "--managed")["final_review"]["stage"], "complete")
                self.assertEqual(run.call_args.args[0]["model"], replacement["model"])

    def test_final_provider_failure_retains_stage_without_ordinary_fallback(self):
        """A technical failure of the required reviewer cannot send the round to a different model."""
        with routing_session("claude"), patch.object(workflow, "run", side_effect=managed_runner(
                lambda *args, **kwargs: answer())):
            self.run_workflow("review", "1", "--managed")
        with routing_session("claude"), patch.object(workflow, "run", side_effect=timeout) as run:
            with self.assertRaises(workflow.ProviderFailures) as failure:
                self.run_workflow("review", "1", "--managed")
            self.assertEqual([item["category"] for item in failure.exception.failures], ["timeout"])
            self.assertEqual(run.call_count, 1)
            self.assertEqual(run.call_args.args[0]["model"], self.final["model"])
            self.assertEqual(self.run_workflow("inspect", "1")["review"]["final_review"]["stage"], "final")

    def test_final_reviewer_quota_in_preflight_offers_choices_without_spending_attempt(self):
        """Exhausted reserve at the final stage keeps the first PASS and offers exact user choices."""
        settings = self.config.workflow.review
        first_model = settings.models[0]
        unavailable_model = candidate("claude", "needs-login", "medium")
        settings.models.append(unavailable_model)
        reset_at = int(workflow.time.time()) + 3600
        exhausted = {"provider": "codex", "windows": [{"remaining": 0, "reset_at": reset_at}]}
        with routing_session("claude"), patch.object(workflow, "run", side_effect=managed_runner(
                lambda *args, **kwargs: answer())):
            self.run_workflow("review", "1", "--managed")

        def usage_for(provider, **_kwargs):
            return exhausted if provider == "codex" else {}

        def preflight_for(route):
            if route["model"] == "needs-login":
                raise workflow.ProviderFailure("Sign in required", "authentication", stage="preflight")

        with (routing_session("claude"),
              patch.object(workflow, "usage_snapshot", side_effect=usage_for),
              patch.object(workflow, "preflight", side_effect=preflight_for),
              patch.object(workflow, "run") as run):
            with self.assertRaises(workflow.ProviderFailures) as caught:
                self.run_workflow("review", "1", "--managed", "--brief", str(self.review_brief),
                                  "--whole-diff", "--author", "codex")
        run.assert_not_called()
        info = caught.exception.details["final_reviewer_unavailable"]
        self.assertIn("first reviewer's PASS is kept and no attempt was spent", caught.exception.message)
        self.assertIn("reset_at", info)
        self.assertIn(info["reset_at"], caught.exception.message)
        self.assertIn("--brief", info["choices"]["rerun"])
        self.assertIn("--whole-diff", info["choices"]["rerun"])
        self.assertIn("--author codex", info["choices"]["rerun"])
        self.assertEqual(info["choices"]["approve"], "agent-box workflow approve 1 --reason TEXT")
        self.assertEqual([item["model"] for item in info["choices"]["models"]], ["claude:m:high"])
        self.assertTrue(info["choices"]["models"][0]["first_pass"])
        self.assertIn("--model claude:m:high", info["choices"]["models"][0]["command"])
        self.assertIn("--author codex", info["choices"]["models"][0]["command"])
        self.assertEqual([item["model"] for item in info["choices"]["unavailable_models"]], ["claude:needs-login:medium"])
        self.assertNotIn("command", info["choices"]["unavailable_models"][0])
        self.assertIn("Sign in required", info["choices"]["unavailable_models"][0]["reason"])
        self.assertIn("gave the first PASS", caught.exception.message)
        self.assertEqual(first_model["model"], "m")
        inspected = self.run_workflow("inspect", "1")["review"]
        self.assertEqual(inspected["budget"]["used"], 1)
        self.assertEqual(inspected["final_review"]["stage"], "final")

    def test_final_reviewer_quota_during_run_reads_current_limits_and_keeps_first_pass(self):
        """The launch cached the limits from before the round; only a new read knows the reset and rules out siblings."""
        reset_at = int(workflow.time.time()) + 7200
        self.config.workflow.review.models.append(candidate("codex", "sibling", "high"))
        limits = {"provider": "codex", "windows": [{"remaining": 60, "reset_at": reset_at}]}
        with routing_session("claude"), patch.object(workflow, "run", side_effect=managed_runner(
                lambda *args, **kwargs: answer())):
            self.run_workflow("review", "1", "--managed")

        cache = {}

        def usage_for(provider, no_cache=False, _cache_only=False):
            if provider != "codex":
                return {}
            if no_cache:
                cache.update(json.loads(json.dumps(limits)))
            return cache

        def quota_error(*_args, **_kwargs):
            limits["windows"][0]["remaining"] = 0
            raise workflow.ProviderFailure("429 quota exceeded", "quota")

        with (routing_session("claude"),
              patch.object(workflow, "usage_snapshot", side_effect=usage_for),
              patch.object(workflow, "run", side_effect=quota_error)):
            with self.assertRaises(workflow.ProviderFailures) as caught:
                self.run_workflow("review", "1", "--managed")
        info = caught.exception.details["final_reviewer_unavailable"]
        self.assertEqual(info["category"], "quota")
        self.assertIn("reset_at", info)
        self.assertEqual([item["model"] for item in info["choices"]["unavailable_models"]], ["codex:sibling:high"])
        self.assertIn("first reviewer's PASS is kept and no attempt was spent", caught.exception.message)
        self.assertEqual(self.run_workflow("inspect", "1")["review"]["budget"]["used"], 1)
        self.assertEqual(self.run_workflow("inspect", "1")["review"]["final_review"]["stage"], "final")

    def test_final_reviewer_rejected_login_leaves_out_models_that_share_it_or_have_none(self):
        """Offering a model that is known to fail at sign-in would only repeat the failure."""
        mcode = candidate("mcode", "minimax/MiniMax-M4", "high")
        self.config.workflow.review.models.extend([candidate("codex", "sibling", "high"), mcode])
        with routing_session("claude"), patch.object(workflow, "run", side_effect=managed_runner(
                lambda *args, **kwargs: answer())):
            self.run_workflow("review", "1", "--managed")
        issue = {"candidate": workflow.candidate_label(mcode), "provider": "mcode", "reason": "No MiniMax login"}
        with (routing_session("claude"),
              patch.object(workflow, "candidate_preflight_issues", return_value=[issue]),
              patch.object(workflow, "run", side_effect=workflow.ProviderFailure("Sign in again", "authentication"))):
            with self.assertRaises(workflow.ProviderFailures) as caught:
                self.run_workflow("review", "1", "--managed")
        choices = caught.exception.details["final_reviewer_unavailable"]["choices"]
        self.assertEqual([item["model"] for item in choices["models"]], ["claude:m:high"])
        self.assertEqual({item["model"]: item["reason"] for item in choices["unavailable_models"]},
                         {"codex:sibling:high": "same login as the final reviewer, which was rejected",
                          "mcode:minimax/MiniMax-M4:high": "No MiniMax login"})

    def test_final_reviewer_api_connection_without_a_key_offers_choices(self):
        """A named connection that lost its key is a missing sign-in, not a reason to leave the user with a bare error."""
        with routing_session("claude"), patch.object(workflow, "run", side_effect=managed_runner(
                lambda *args, **kwargs: answer())):
            self.run_workflow("review", "1", "--managed")
        def keyless(route, _config):
            if route["provider"] == "codex":
                raise AgentBoxError("External provider lab requires an API key")

        with (routing_session("claude"), patch.object(workflow, "bind_api_route", side_effect=keyless),
              patch.object(workflow, "run") as run):
            with self.assertRaises(workflow.ProviderFailures) as caught:
                self.run_workflow("review", "1", "--managed")
        run.assert_not_called()
        info = caught.exception.details["final_reviewer_unavailable"]
        self.assertIn("requires an API key", info["reason"])
        self.assertEqual([item["model"] for item in info["choices"]["models"]], ["claude:m:high"])

    def test_final_reviewer_missing_cli_offers_choices_and_empty_alternatives(self):
        """A missing final CLI reports no available alternatives while keeping rerun and approve."""
        with routing_session("claude"), patch.object(workflow, "run", side_effect=managed_runner(
                lambda *args, **kwargs: answer())):
            self.run_workflow("review", "1", "--managed")
        self.config.workflow.review.models = [self.final]

        def which_for(name, path=None):
            return None if "codex" in name else name

        with (routing_session("claude"),
              patch.object(workflow.shutil, "which", side_effect=which_for),
              patch.object(workflow, "run") as run):
            with self.assertRaises(workflow.ProviderFailures) as caught:
                self.run_workflow("review", "1", "--managed")
        run.assert_not_called()
        info = caught.exception.details["final_reviewer_unavailable"]
        self.assertEqual(info["category"], "unavailable")
        self.assertEqual(info["choices"]["models"], [])
        self.assertEqual(info["choices"]["unavailable_models"], [])
        self.assertIn("No other reviewer models are configured.", caught.exception.message)
        self.assertIn("workflow approve 1 --reason TEXT", caught.exception.message)
        self.assertEqual(self.run_workflow("inspect", "1")["review"]["budget"]["used"], 1)

    def test_final_reviewer_crash_after_its_own_findings_offers_choices_without_claiming_a_first_pass(self):
        """The final reviewer may have opened the review, so no other PASS exists to promise."""
        self.config.workflow.review.models = [self.final, self.config.workflow.review.models[0]]
        findings = answer("Verdict: NEEDS_WORK\n- [HIGH] work.py:1 — Needs fix\n")
        with routing_session("claude"), patch.object(workflow, "run", side_effect=managed_runner(
                lambda *args, **kwargs: findings)):
            self.run_workflow("review", "1", "--managed")
        self.fix()
        with (routing_session("claude"),
              patch.object(workflow, "run", side_effect=workflow.ProviderFailure("exit 1")),
              self.assertRaises(workflow.ProviderFailures) as caught):
            self.run_workflow("review", "1", "--managed")
        info = caught.exception.details["final_reviewer_unavailable"]
        self.assertEqual(info["category"], "provider-error")
        self.assertEqual([(item["model"], item["first_pass"]) for item in info["choices"]["models"]],
                         [("claude:m:high", False)])
        self.assertIn("The review stage is unchanged", caught.exception.message)
        self.assertNotIn("PASS is kept", caught.exception.message)

    def test_final_reviewer_unavailable_does_not_open_for_invalid_answer(self):
        """An invalid answer counts toward the failure streak instead of offering replacement choices."""
        with routing_session("claude"), patch.object(workflow, "run", side_effect=managed_runner(
                lambda *args, **kwargs: answer())):
            self.run_workflow("review", "1", "--managed")

        def invalid_report(*_args, **_kwargs):
            raise workflow.ProviderFailure("Missing verdict line", "invalid-report", stage="verdict")

        with routing_session("claude"), patch.object(workflow, "run", side_effect=invalid_report):
            with self.assertRaises(workflow.ProviderFailures) as caught:
                self.run_workflow("review", "1", "--managed")
        self.assertIsNone(caught.exception.details)
        self.assertEqual(self.run_workflow("inspect", "1")["review"]["budget"]["failures"], 1)

    def test_final_reviewer_native_reserve_offers_choices(self):
        """Native final-stage selection blocked by reserve offers the same user choices."""
        install_profiles(self.config)
        reset_at = int(workflow.time.time()) + 1800
        exhausted = {"provider": "codex", "windows": [{"remaining": 0, "reset_at": reset_at}]}
        with routing_session("claude"), patch.object(workflow, "run", side_effect=managed_runner(
                lambda *args, **kwargs: answer())):
            self.run_workflow("review", "1", "--managed")
        with (routing_session("codex"),
              patch.object(workflow, "usage_snapshot",
                           side_effect=lambda p, **_: exhausted if p == "codex" else {})):
            with self.assertRaises(workflow.ProviderFailures) as caught:
                self.run_workflow("review", "1", "--native", "--provider", "codex", "--project-native", "m", "high")
        info = caught.exception.details["final_reviewer_unavailable"]
        self.assertEqual(info["category"], "quota")
        # A project profile refuses a native launch without the confirmed pairs.
        self.assertIn("--native --provider codex --project-native m high", info["choices"]["rerun"])
        self.assertNotIn("native", info["choices"]["models"][0]["command"])
        self.assertIn("reset_at", info)
        self.assertEqual(self.run_workflow("inspect", "1")["review"]["budget"]["used"], 1)

    def test_named_model_pass_completes_final_stage_and_records_user_choice(self):
        """A model named at the final stage bypasses reserve, completes and carries, and retires on head move."""
        with routing_session("claude"), patch.object(workflow, "run", side_effect=managed_runner(
                lambda *args, **kwargs: answer())):
            self.run_workflow("review", "1", "--managed")
        exhausted = {"provider": "claude", "windows": [{"remaining": 0, "reset_at": int(workflow.time.time()) + 3600}]}
        with (routing_session("claude"),
              patch.object(workflow, "usage_snapshot", return_value=exhausted),
              patch.object(workflow, "run", side_effect=managed_runner(lambda *args, **kwargs: answer())) as run):
            passed = self.run_workflow("review", "1", "--model", "claude:m:high", "--managed")
        self.assertEqual(run.call_count, 1)
        self.assertEqual(run.call_args.args[0]["model"], "m")
        self.assertEqual(self.config.workflow.review.final_reviewer, self.final)
        self.assertEqual(passed["final_review"]["stage"], "complete")
        self.assertTrue(passed["final_review"]["chosen_by_user"])
        self.assertEqual(passed["final_review"]["chosen_reviewer"]["model"], "m")
        self.assertTrue(passed["model_choice"]["final"])
        inspected = self.run_workflow("inspect", "1")["review"]
        self.assertFalse(inspected["required"])
        self.assertTrue(inspected["final_review"]["chosen_by_user"])
        self.assertEqual(inspected["final_review"]["chosen_reviewer"]["model"], "m")
        self.assertTrue(inspected["model_choice"]["chosen_by_user"])
        history = self.run_workflow("review-result", "1", f"--round={passed['round']}")
        self.assertTrue(history["final_review"]["chosen_by_user"])
        self.assertEqual(history["final_review"]["chosen_reviewer"]["model"], "m")

        # Clean base move carries the user-chosen final PASS.
        gw.git(self.root, "switch", "main")
        gw.git(self.root, "commit", "--allow-empty", "-m", "base moved")
        gw.git(self.root, "switch", "ab/1-task")
        gw.git(self.root, "merge", "--no-edit", "main")
        carried = self.run_workflow("inspect", "1")["review"]
        self.assertEqual(carried["carried"]["round"], passed["round"])
        self.assertEqual(carried["final_review"]["stage"], "complete")
        self.assertTrue(carried["final_review"]["chosen_by_user"])

        # A moved head retires the choice and returns to the configured final reviewer.
        self.fix()
        after = self.run_workflow("inspect", "1")["review"]
        self.assertTrue(after["required"])
        self.assertEqual(after["final_review"]["stage"], "final")
        self.assertEqual(after["final_review"]["reviewer"], self.final)
        self.assertNotIn("chosen_by_user", after["final_review"])

    def test_named_model_needs_work_keeps_final_stage_with_configured_reviewer_next(self):
        """A model named at the final stage applies to one round only; ordinary retry uses the configured model."""
        with routing_session("claude"), patch.object(workflow, "run", side_effect=managed_runner(
                lambda *args, **kwargs: answer())):
            self.run_workflow("review", "1", "--managed")
        findings = answer("Verdict: NEEDS_WORK\n- [HIGH] work.py:1 — Needs fix\n")
        with routing_session("claude"), patch.object(workflow, "run", side_effect=managed_runner(
                lambda *args, **kwargs: findings)):
            result = self.run_workflow("review", "1", "--model", "claude:m:high", "--managed")
        self.assertEqual(result["final_review"]["stage"], "final")
        self.assertTrue(result["final_review"]["chosen_by_user"])
        with routing_session("claude"), patch.object(workflow, "run", side_effect=managed_runner(
                lambda *args, **kwargs: answer())) as run:
            completed = self.run_workflow("review", "1", "--managed")
        self.assertEqual(run.call_args.args[0]["model"], self.final["model"])
        self.assertEqual(completed["final_review"]["stage"], "complete")
        self.assertNotIn("chosen_by_user", completed["final_review"])

    def test_named_model_at_the_initial_stage_advances_to_the_final_stage(self):
        """A model the user named runs once at the opening stage; its PASS advances exactly like a configured one."""
        with routing_session("claude"), patch.object(workflow, "run", side_effect=managed_runner(
                lambda *args, **kwargs: answer())) as run:
            result = self.run_workflow("review", "1", "--model", "claude:m:high", "--managed")
            self.assertEqual((result["final_review"]["round_stage"], result["final_review"]["stage"]),
                             ("initial", "final"))
            self.assertEqual((result["model_choice"]["chosen_by_user"], result["model_choice"]["final"],
                              result["model_choice"]["reviewer"]["model"]), (True, False, "m"))
            history = self.run_workflow("review-result", "1", f"--round={result['round']}")
            self.assertTrue(history["model_choice"]["chosen_by_user"])
            inspected = self.run_workflow("inspect", "1")["review"]
            self.assertEqual(inspected["final_review"]["stage"], "final")
            self.assertTrue(inspected["model_choice"]["chosen_by_user"])
            self.assertNotIn("chosen_by_user", inspected["final_review"])
            completed = self.run_workflow("review", "1", "--managed")
        self.assertEqual([call.args[0]["model"] for call in run.call_args_list], ["m", self.final["model"]])
        self.assertEqual(completed["final_review"]["stage"], "complete")
        self.assertNotIn("model_choice", completed)

    def test_named_model_with_final_completes_the_review_without_an_earlier_pass(self):
        """--final makes the named round the final one, so one PASS completes the review from the opening stage."""
        with routing_session("claude"), patch.object(workflow, "run", side_effect=managed_runner(
                lambda *args, **kwargs: answer())) as run:
            result = self.run_workflow("review", "1", "--model", "claude:m:high", "--managed", "--final")
        self.assertEqual(run.call_count, 1)
        self.assertEqual((result["final_review"]["round_stage"], result["final_review"]["stage"]), ("final", "complete"))
        self.assertTrue(result["final_review"]["chosen_by_user"])
        self.assertTrue(result["model_choice"]["final"])
        inspected = self.run_workflow("inspect", "1")["review"]
        self.assertFalse(inspected["required"])
        self.assertEqual(inspected["final_review"]["stage"], "complete")
        self.assertTrue(inspected["final_review"]["chosen_by_user"])
        self.assertEqual(self.config.workflow.review.final_reviewer, self.final)

    def test_final_with_final_review_off_is_an_ordinary_named_round(self):
        """With no final stage there is nothing to complete early, and a failure must not offer final-stage choices."""
        self.config.workflow.review.final_review = False
        with (routing_session("claude"), patch.object(workflow, "run") as run,
              patch.object(workflow, "preflight",
                           side_effect=workflow.ProviderFailure("Sign in again", "authentication", stage="preflight"))):
            with self.assertRaisesRegex(AgentBoxError, "claude:m:high cannot run.*Sign in again.*Fix:"):
                self.run_workflow("review", "1", "--model", "claude:m:high", "--managed", "--final")
        run.assert_not_called()
        with routing_session("claude"), patch.object(workflow, "run", side_effect=managed_runner(
                lambda *args, **kwargs: answer())):
            result = self.run_workflow("review", "1", "--model", "claude:m:high", "--managed", "--final")
        self.assertEqual((result["verdict"], result["model_choice"]["final"]), ("PASS", False))
        self.assertEqual(self.run_workflow("inspect", "1")["review"]["independent_verdict"], "PASS")

    def test_the_configured_final_reviewer_runs_without_any_other_reviewer_model(self):
        """An opening round by a named model needs no reviewer list, and neither does the final stage after it."""
        with routing_session("claude"), patch.object(workflow, "run", side_effect=managed_runner(
                lambda *args, **kwargs: answer())) as run:
            with patch.object(self.config.workflow, "models_for", return_value=("workflow.review.models", [])):
                self.run_workflow("review", "1", "--model", "claude:m:high", "--managed")
                completed = self.run_workflow("review", "1", "--managed")
        self.assertEqual(run.call_args.args[0]["model"], self.final["model"])
        self.assertEqual(completed["final_review"]["stage"], "complete")

    def test_named_model_needs_work_at_the_initial_stage_leaves_the_configured_route_next(self):
        """A named opening round that finds work leaves the next round on the configured reviewer."""
        findings = answer("Verdict: NEEDS_WORK\n- [HIGH] work.py:1 — Needs fix\n")
        with routing_session("claude"), patch.object(workflow, "run", side_effect=managed_runner(
                lambda *args, **kwargs: findings)):
            result = self.run_workflow("review", "1", "--model", "claude:m:high", "--managed")
        self.assertEqual((result["verdict"], result["final_review"]["stage"]), ("NEEDS_WORK", "initial"))
        self.assertTrue(result["model_choice"]["chosen_by_user"])
        self.fix()
        with routing_session("claude"), patch.object(workflow, "run", side_effect=managed_runner(
                lambda *args, **kwargs: answer())) as run:
            second = self.run_workflow("review", "1", "--managed")
        self.assertEqual(run.call_args.args[0]["model"], "m")
        self.assertNotIn("model_choice", second)

    def test_named_model_reviews_on_the_session_profile_that_runs_it(self):
        """The user's model on their own subagent keeps every promise of a named round: no fallback, and --final completes."""
        settings = self.config.workflow.review
        settings.models = [candidate("agy", "gemini-helium", "high"), candidate("claude", "m", "high"), self.final]
        install_profiles(self.config)
        launch = ("review", "1", "--model", "claude:m:high")
        exhausted = {"windows": [{"remaining": 0, "reset_at": 4102444800}]}
        with routing_session("claude"), patch.object(workflow, "usage_snapshot", return_value=exhausted), \
                patch.object(workflow, "cloud_opening_round", return_value=True), \
                patch.object(workflow, "run", side_effect=managed_runner(lambda *a, **k: answer())) as run:
            for flags in ((), ("--native",)):
                for final in ((), ("--final",)):
                    with self.subTest(flags=flags, final=final):
                        opened = self.run_workflow(*launch, *flags, *final)
                        self.assertEqual((opened["launch"], opened["profile"], opened["route"]["models"]),
                                         ("native", "ab-reviewer", "--model"))
                        self.assertNotIn("fallback_command", opened)
                        self.assertEqual(shlex.split(opened["managed_retry"]),
                                         ["agent-box", "workflow", *launch, *final, "--managed"])
                        with self.assertRaisesRegex(AgentBoxError, "No native fallback"):
                            self.run_workflow("review", "1", "--managed", f"--round={opened['round']}")
            run.assert_not_called()
            result = self.run_workflow("review", "1", "--result", str(self.report), "--provider", "claude", "--model", "m")
            self.assertEqual((result["model_choice"]["chosen_by_user"], result["model_choice"]["final"]), (True, True))
            self.assertEqual((result["final_review"]["round_stage"], result["final_review"]["stage"]), ("final", "complete"))
            self.assertTrue(result["final_review"]["chosen_by_user"])
            inspected = self.run_workflow("inspect", "1")["review"]
            self.assertEqual((inspected["required"], inspected["final_review"]["stage"]), (False, "complete"))
            # The choice also survives a base move, like the PASS of a managed named round.
            gw.git(self.root, "switch", "main")
            gw.git(self.root, "commit", "--allow-empty", "-m", "base moved")
            gw.git(self.root, "switch", "ab/1-task")
            gw.git(self.root, "merge", "--no-edit", "main")
            carried = self.run_workflow("inspect", "1")["review"]
            self.assertEqual((carried["carried"]["round"], carried["final_review"]["stage"]), (result["round"], "complete"))
            self.fix()
            managed = self.run_workflow(*launch, "--managed")
            self.assertEqual(managed["route"]["model"], "m")
            run.assert_called_once()

    def test_a_pinned_reviewer_opens_natively_past_the_reserve(self):
        """The plain command runs a pin past the reserve, so --native cannot refuse the same model for it."""
        install_profiles(self.config)
        self.config.workflow.pins["reviewer"] = [candidate("claude", "m", "high")]
        exhausted = {"windows": [{"remaining": 0, "reset_at": 4102444800}]}
        with routing_session("claude"), patch.object(workflow, "usage_snapshot", return_value=exhausted):
            for flags in ((), ("--native",)):
                with self.subTest(flags=flags):
                    opened = self.run_workflow("review", "1", *flags)
                    self.assertEqual((opened["launch"], opened["profile"]), ("native", "ab-reviewer"))

    def test_named_native_pass_without_final_only_advances_the_stage(self):
        """Without --final the user's subagent round opens the review and the configured final reviewer still decides."""
        install_profiles(self.config)
        with routing_session("claude"):
            self.assertEqual(self.run_workflow("review", "1", "--model", "claude:m:high")["launch"], "native")
            result = self.run_workflow("review", "1", "--result", str(self.report), "--provider", "claude", "--model", "m")
        self.assertEqual((result["model_choice"]["final"], result["final_review"]["round_stage"],
                          result["final_review"]["stage"]), (False, "initial", "final"))

    def test_named_model_without_a_matching_profile_refuses_only_explicit_native(self):
        """A plain launch falls back to a managed run of the same model; --native names that command and the reason."""
        install_profiles(self.config)
        for session, spec, reason in (("claude", "claude:other:high", "matches no installed native profile"),
                                      ("claude", "codex:chosen-final-model:high", "this is a claude session"),
                                      (None, "claude:m:high", "name it with --provider"),
                                      ("claude", "claude:m", "a native reviewer requires an explicit effort"),
                                      ("claude", "agy:gemini-helium:high", "agy requires managed execution")):
            with self.subTest(spec=spec), routing_session(session), patch.object(workflow, "run") as run:
                with self.assertRaisesRegex(AgentBoxError, f"{reason}.*run agent-box workflow review 1 --model {spec} --final$"):
                    self.run_workflow("review", "1", "--native", "--model", spec, "--final")
                run.assert_not_called()
        self.assertNotIn("pending", workflow.read_review_state(self.root, BINDING, self.task))

    def test_named_model_that_cannot_run_at_the_initial_stage_starts_nothing_else(self):
        """An unusable named model reports the reason and the fix before work; no other model runs in its place."""
        def which_for(name, path=None):
            return None if "codex" in name else name

        with (routing_session("claude"), patch.object(workflow.shutil, "which", side_effect=which_for),
              patch.object(workflow, "run") as run):
            with self.assertRaisesRegex(AgentBoxError, "cannot run.*Fix: install its CLI"):
                self.run_workflow("review", "1", "--model", "codex:chosen-final-model:high")
        run.assert_not_called()
        inspected = self.run_workflow("inspect", "1")["review"]
        self.assertEqual(inspected["budget"]["used"], 0)
        self.assertNotIn("pending", workflow.read_review_state(self.root, BINDING, self.task))
        self.assertEqual(inspected["final_review"]["stage"], "initial")

    def test_named_model_leaves_configuration_pins_and_tiers_unchanged(self):
        """One launch with a named model never edits the configuration, session pins or task tiers."""
        settings = self.config.workflow.review
        before = copy.deepcopy((settings.models, settings.final_reviewer, settings.tiers,
                                self.config.workflow.pins, settings.final_review))
        with routing_session("claude"), patch.object(workflow, "run", side_effect=managed_runner(
                lambda *args, **kwargs: answer())):
            self.run_workflow("review", "1", "--model", "claude:m:high")
            self.run_workflow("review", "1", "--model", "claude:m:high", "--final")
        self.assertEqual((settings.models, settings.final_reviewer, settings.tiers,
                          self.config.workflow.pins, settings.final_review), before)

    def test_named_model_refuses_flags_that_describe_another_route(self):
        """A named model starts a new round; round and effort flags describe one that already ran."""
        for flags in (["--round", "r1"], ["--effort", "high"]):
            with self.subTest(flags=flags), self.assertRaisesRegex(AgentBoxError, "cannot be combined"):
                self.run_workflow("review", "1", "--model", "claude:m:high", *flags)
        with self.assertRaisesRegex(AgentBoxError, "--effort describes a native answer"):
            self.run_workflow("review", "1", "--effort", "high")
        with self.assertRaisesRegex(AgentBoxError, "--final needs a round started with --model SPEC"):
            self.run_workflow("review", "1", "--final")
        with self.assertRaisesRegex(AgentBoxError, "--final needs a round started with --model SPEC"):
            self.run_workflow("review", "1", "--result", str(self.report), "--final")
        with routing_session("claude"), patch.object(workflow, "run", side_effect=managed_runner(
                lambda *args, **kwargs: answer())):
            self.run_workflow("review", "1", "--managed")
            self.run_workflow("review", "1", "--model", "claude:m:high", "--managed")
        self.assertIn("no round started", self.run_workflow("review", "1", "--model", "claude:m:high", "--managed")["outcome"])

    def test_final_reviewer_cli_json_outputs_structured_choices(self):
        """The CLI error output carries final_reviewer_unavailable alongside error and failures."""
        import io
        with routing_session("claude"), patch.object(workflow, "run", side_effect=managed_runner(
                lambda *args, **kwargs: answer())):
            self.run_workflow("review", "1", "--managed")
        stdout = io.StringIO()
        with (routing_session("claude"),
              patch.object(workflow, "run", side_effect=timeout),
              patch.object(workflow.sys, "stdout", stdout)):
            code = workflow.main(["review", "1", "--managed"])
        self.assertEqual(code, 2)
        payload = json.loads(stdout.getvalue())
        self.assertIn("error", payload)
        self.assertEqual([item["category"] for item in payload["failures"]], ["timeout"])
        self.assertEqual(payload["final_reviewer_unavailable"]["choices"]["rerun"],
                         "agent-box workflow review 1 --managed")



class ReviewerInputTests(unittest.TestCase):

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        state = patch.object(workflow, "WORKFLOW_STATE", Path(directory.name))
        state.start()
        self.addCleanup(state.stop)

    def test_refuse_linked_review_package_before_materializing_any_evidence(self):
        """An existing task directory must not redirect review writes into another checkout."""
        with tempfile.TemporaryDirectory() as directory:
            root = repository(directory)
            path = workflow.review_evidence_path(root, "1", "fixture")
            path.parent.parent.mkdir(parents=True)
            neighbor = workflow.WORKFLOW_STATE / "neighbor"
            neighbor.mkdir()
            path.parent.symlink_to(neighbor, target_is_directory=True)
            with self.assertRaisesRegex(AgentBoxError, "symlink"):
                workflow.write_review_evidence(root, "1", "fixture", {}, {}, "", None)
            self.assertEqual(list(neighbor.iterdir()), [])

    def test_read_delegation_input_rejects_tampered_navigation(self):
        """A valid descriptor cannot authorize navigation pages that differ from the prepared round."""
        with tempfile.TemporaryDirectory() as directory:
            root = repository(directory)
            gw.git(root, "switch", "-c", "ab/1-review")
            (root / "review.py").write_text("original\n")
            gw.git(root, "add", "review.py")
            gw.git(root, "commit", "-m", "record reviewed change")
            scope = committed_scope(root)
            identity = workflow.delegation_identity(root, BINDING)
            fingerprint = workflow.scope_fingerprint(scope["head"], scope["base_head"])
            task = Task("1", "1", "Review")

            cases = (("changed", "Review navigation page checksum mismatch"),
                     ("missing", "Cannot verify review navigation"),
                     ("foreign", "Unknown delegation input content"),
                     ("symlink", "Unknown delegation input content"))
            for fault, message in cases:
                with self.subTest(fault=fault):
                    prompt = workflow.reviewer_handoff(root, "main", task, task, [task], "", scope, "", fault,
                                                       text_settings=WorkflowConfig())
                    descriptor = workflow.review_descriptor(identity, task, fingerprint, fault)
                    workflow.bind_delegation_input(root, descriptor, prompt, local_evidence=True)
                    entry = Path(payload_of(prompt)["navigation"]["entry"])
                    page = entry.with_name("f0001-p000001.txt")
                    if fault == "changed":
                        original = page.read_bytes()
                        self.assertIn(b"+original", original)
                        page.chmod(0o600)
                        page.write_bytes(original.replace(b"+original", b"+injected"))
                        page.chmod(0o400)
                    elif fault == "missing":
                        page.unlink()
                    elif fault == "foreign":
                        foreign = entry.with_name("index-999999.txt")
                        foreign.write_bytes(entry.read_bytes())
                        foreign.chmod(0o400)
                    else:
                        foreign = Path(directory) / "moved-page.txt"
                        page.rename(foreign)
                        page.symlink_to(foreign)
                    with self.assertRaisesRegex(AgentBoxError, message):
                        workflow.read_delegation_input(root, descriptor)

    def test_interrupted_evidence_write_cleans_unpublished_navigation(self):
        """The package writer must retire a partially materialized navigation stage after interruption."""
        with tempfile.TemporaryDirectory() as directory:
            root = repository(directory)
            scope = committed_scope(root)
            base, head = scope["base_head"], scope["head"]
            boundaries = {"base_commit": base, "head_commit": head, "diff_range": f"{base}...{head}"}
            path = workflow.review_evidence_path(root, "1", "interrupted")

            def interrupt(package_dir, *_):
                pending = Path(tempfile.mkdtemp(prefix=".pending-nav-", dir=package_dir))
                (pending / "index-000001.txt").write_text("partially written page\n")
                raise KeyboardInterrupt("interrupted navigation")

            with patch.object(workflow, "build_review_navigation", side_effect=interrupt), \
                 self.assertRaisesRegex(KeyboardInterrupt, "interrupted navigation"):
                workflow.write_review_evidence(root, "1", "interrupted", boundaries, {"task.md": "Review"}, "", None)
            self.assertFalse(path.exists())
            self.assertEqual(list(workflow.WORKFLOW_STATE.rglob(".pending-nav-*")), [])

    def test_concurrent_review_packages_isolate_navigation_and_cleanup(self):
        """Concurrent preparations for one task keep independent pages and cleanup boundaries."""
        with tempfile.TemporaryDirectory() as directory:
            root = repository(directory)
            gw.git(root, "switch", "-c", "ab/1-review")
            scopes = []
            for round_id in ("first", "second"):
                (root / "review.py").write_text(round_id + "\n")
                gw.git(root, "add", "review.py")
                gw.git(root, "commit", "-m", round_id)
                scopes.append(committed_scope(root))
            task = Task("1", "1", "Review")
            barrier = Barrier(2, timeout=10)
            build = workflow.build_review_navigation

            def overlap(*args):
                barrier.wait()
                return build(*args)

            def prepare(round_id, scope):
                prompt = workflow.reviewer_handoff(root, "main", task, task, [task], "", scope, "", round_id,
                                                   text_settings=WorkflowConfig())
                manifest, _ = package(payload_of(prompt))
                nav_dir = Path(manifest["navigation"]["root"])
                patch = Path(manifest["artifacts"]["full.diff"]["path"]).read_bytes()
                return nav_dir, patch

            with patch.object(workflow, "build_review_navigation", side_effect=overlap), \
                 ThreadPoolExecutor(max_workers=2) as executor:
                (first, first_patch), (second, second_patch) = executor.map(prepare, ("first", "second"), scopes)
            self.assertNotEqual(first, second)
            self.assertEqual(first.parent.parent, second.parent.parent)
            self.assertIn(b"\n+first\n", first_patch)
            self.assertIn(b"\n+second\n", second_patch)
            self.assertEqual(reconstruct_patch(first), first_patch)
            self.assertEqual(reconstruct_patch(second), second_patch)

            for filename, message in (
                ("foreign.txt", "Unknown delegation input content"),
                ("index-000099.txt", "Unknown delegation input content"),
            ):
                foreign = first / filename
                with self.subTest(filename=filename):
                    foreign.write_text("outside the workflow's ownership\n")
                    files = {path: path.read_bytes() for path in first.parent.rglob("*") if path.is_file()}
                    with self.assertRaisesRegex(AgentBoxError, rf"{message}.*{re.escape(filename)}"):
                        workflow.cleanup_review_evidence(first.parent)
                    self.assertEqual({path: path.read_bytes() for path in files}, files)
                foreign.unlink(missing_ok=True)
            workflow.cleanup_review_evidence(first.parent)
            self.assertFalse(first.exists())
            self.assertEqual(reconstruct_patch(second), second_patch)
            workflow.cleanup_review_evidence(second.parent)
            self.assertFalse(second.exists())

    def test_review_evidence_cleanup_retries_interrupted_navigation_deletion(self):
        """Retire the entire round on retry after either partial or complete nav file deletion."""
        with tempfile.TemporaryDirectory() as directory:
            root = repository(directory)
            gw.git(root, "switch", "-c", "ab/1-review")
            (root / "review.py").write_text("change\n")
            gw.git(root, "add", "review.py")
            gw.git(root, "commit", "-m", "change reviewed file")
            scope = committed_scope(root)
            task = Task("1", "1", "Review")
            unlink, rmdir = os.unlink, os.rmdir

            for stop in ("after-page", "before-nav-rmdir"):
                with self.subTest(stop=stop):
                    prompt = workflow.reviewer_handoff(root, "main", task, task, [task], "", scope, "", stop,
                                                       text_settings=WorkflowConfig())
                    manifest, _ = package(payload_of(prompt))
                    nav = Path(manifest["navigation"]["root"])
                    pages = {page.name for page in nav.glob("*.txt")}
                    self.assertGreater(len(pages), 1)

                    def interrupt_unlink(name, *, dir_fd=None):
                        unlink(name, dir_fd=dir_fd)
                        if name in pages:
                            raise OSError("interrupted navigation cleanup")

                    def interrupt_rmdir(name, *, dir_fd=None):
                        if name == nav.name:
                            raise OSError("interrupted navigation cleanup")
                        rmdir(name, dir_fd=dir_fd)

                    if stop == "after-page":
                        interruption = patch.object(os, "unlink", interrupt_unlink)
                    else:
                        interruption = patch.object(os, "rmdir", interrupt_rmdir)
                    with interruption, self.assertRaisesRegex(OSError, "interrupted navigation cleanup"):
                        workflow.cleanup_review_evidence(nav.parent)

                    self.assertTrue(nav.is_dir())
                    remaining = {entry.name for entry in nav.iterdir()}
                    if stop == "after-page":
                        self.assertIn("checksums.sha256", remaining)
                        self.assertEqual(len(remaining & pages), len(pages) - 1)
                    else:
                        self.assertFalse(remaining)

                    workflow.cleanup_review_evidence(nav.parent)
                    self.assertFalse(nav.parent.exists())

    def test_review_evidence_cleanup_leaves_replacement_navigation_untouched(self):
        """Cleanup must unlink through the original directory descriptor if the nav path is replaced."""
        with tempfile.TemporaryDirectory() as directory:
            root = repository(directory)
            gw.git(root, "switch", "-c", "ab/1-review")
            (root / "review.py").write_text("change\n")
            gw.git(root, "add", "review.py")
            gw.git(root, "commit", "-m", "change reviewed file")
            scope = committed_scope(root)
            task = Task("1", "1", "Review")
            prompt = workflow.reviewer_handoff(root, "main", task, task, [task], "", scope, "", "replaced-nav",
                                               text_settings=WorkflowConfig())
            manifest, _ = package(payload_of(prompt))
            nav = Path(manifest["navigation"]["root"])
            moved_nav = nav.with_name("nav-old")
            original_nav = nav.stat()
            pages = {page.name for page in nav.glob("*.txt")}
            self.assertTrue(pages)
            foreign = nav / "foreign.txt"
            foreign_content = b"outside the workflow's ownership\n"
            unlink = os.unlink

            def replace_nav_before_page_unlink(name, *, dir_fd=None):
                if name in pages and not moved_nav.exists():
                    nav.rename(moved_nav)
                    nav.mkdir(mode=0o700)
                    foreign.write_bytes(foreign_content)
                self.assertIsNotNone(dir_fd)
                self.assertTrue(os.path.samestat(os.fstat(dir_fd), original_nav))
                unlink(name, dir_fd=dir_fd)

            with patch.object(os, "unlink", side_effect=replace_nav_before_page_unlink), \
                 self.assertRaisesRegex(AgentBoxError, "Delegation input directory was replaced"):
                workflow.cleanup_input_directory(nav.parent)

            self.assertEqual(list(nav.iterdir()), [foreign])
            self.assertEqual(foreign.read_bytes(), foreign_content)
            self.assertEqual(list(moved_nav.iterdir()), [])

    def test_reviewer_handoff_fails_closed_when_a_regular_instruction_cannot_be_read(self):
        """A verdict must not proceed with missing mandatory repository rules."""
        with tempfile.TemporaryDirectory() as directory:
            root = repository(directory)
            (root / "AGENTS.md").write_text("Mandatory review rule.\n")
            task = Task("1", "1", "Review", description="## Goal\nReview it.\n")
            evidence_path = workflow.review_evidence_path(root, task.id, "unreadable-instruction")
            original_open = os.open

            def fail_instruction_read(path, *args, **kwargs):
                if path == "AGENTS.md" and kwargs.get("dir_fd") is not None:
                    raise OSError("synthetic read failure")
                return original_open(path, *args, **kwargs)

            with patch.object(os, "open", new=fail_instruction_read), \
                 self.assertRaisesRegex(AgentBoxError, "Cannot read repository instruction AGENTS.md"):
                workflow.reviewer_handoff(root, "main", task, task, [task], "Validation: not run.", committed_scope(root),
                                          "", "unreadable-instruction",
                                          text_settings=WorkflowConfig(text_max_bytes=1048576))
            self.assertFalse(evidence_path.exists())

    def test_reviewer_handoff_carries_requirements_and_keeps_diff_available_on_demand(self):
        """A growing diff must not inflate every reviewer's initial context."""
        with tempfile.TemporaryDirectory() as directory:
            root = repository(directory)
            gw.git(root, "switch", "-c", "ab/1-review")
            instruction_marker = "MANDATORY_RULE_BODY_MUST_NOT_BE_COPIED"
            diff_marker = "LARGE_DIFF_BODY_MUST_NOT_BE_COPIED"
            (root / "AGENTS.md").write_text(instruction_marker + "\n")
            (root / "CLAUDE.md").write_text("@AGENTS.md\n")
            (root / "large.py").write_text(diff_marker + "\n")
            gw.git(root, "add", ".")
            gw.git(root, "commit", "-m", "small review fixture")
            task = Task("1", "1", "Review", description="## Goal\nReview it.\n")
            brief = "Changes and reasons: fixture. Validation: not run. Limitations: synthetic."

            small = workflow.reviewer_handoff(root, "main", task, task, [task], brief, committed_scope(root), "", "small",
                                              text_settings=WorkflowConfig(text_max_bytes=1048576))
            small_payload = payload_of(small)
            manifest, _ = package(small_payload)
            self.assertEqual([item["source_path"] for item in manifest["repository_instructions"]],
                             ["AGENTS.md", "CLAUDE.md"])
            manifest_path = Path(small_payload["manifest"]["path"])
            self.assertEqual(small_payload["manifest"]["sha256"],
                             hashlib.sha256(manifest_path.read_bytes()).hexdigest())
            diff_path = Path(manifest["artifacts"]["full.diff"]["path"])
            instruction_paths = [Path(item["artifact_path"]) for item in manifest["repository_instructions"]]
            diff_evidence = diff_path.read_text()
            self.assertEqual(manifest["boundaries"], small_payload["boundaries"])
            self.assertEqual(manifest["artifacts"]["full.diff"]["sha256"],
                             hashlib.sha256(diff_evidence.encode()).hexdigest())
            self.assertIn(diff_marker, diff_evidence)
            self.assertEqual(instruction_paths[0].read_text(), instruction_marker + "\n")
            evidence_paths = [Path(item["path"]) for item in manifest["artifacts"].values()]
            self.assertTrue(all(stat.S_IMODE(path.stat().st_mode) == 0o400
                                for path in (manifest_path, *evidence_paths, *instruction_paths)))
            self.assertEqual(small_payload["boundaries"]["head_commit"], gw.head_sha(root))
            self.assertIn("large.py", (manifest_path.parent / "changed-paths.txt").read_text())
            self.assertRegex(small_payload["change_summary"], "files? changed")
            self.assertNotIn(instruction_marker, small)
            self.assertIn(instruction_marker, required_reading(small))
            self.assertNotIn(diff_marker, small)

            (root / "large.py").write_text((diff_marker + "\n") * 12000)
            gw.git(root, "add", "large.py")
            gw.git(root, "commit", "-m", "large review fixture")
            large = workflow.reviewer_handoff(root, "main", task, task, [task], brief, committed_scope(root), "", "large",
                                              text_settings=WorkflowConfig(text_max_bytes=1048576))
            self.assertNotIn(diff_marker, large)
            self.assertLess(abs(len(large.encode()) - len(small.encode())), 1000)
            large_payload = payload_of(large)
            large_manifest, _ = package(large_payload)
            large_manifest_path = Path(large_payload["manifest"]["path"])
            self.assertLess(abs(large_manifest_path.stat().st_size - manifest_path.stat().st_size), 1000)
            large_path = Path(large_manifest["artifacts"]["full.diff"]["path"])
            self.assertGreater(large_path.stat().st_size, 100000)
            self.assertGreater(large_manifest["navigation"]["pages"], manifest["navigation"]["pages"])
            entry = bounded_entry(self, large_manifest["navigation"])
            locations = entry.read_text()
            self.assertIn("\tlarge.py\n  patch=f0003-p000001.txt", locations)
            self.assertIn("  hunks=f0001-p000001.txt@L", locations)
            small_nav = Path(manifest["navigation"]["root"])
            workflow.cleanup_review_evidence(large_path.parent)
            workflow.cleanup_review_evidence(manifest_path.parent)
            self.assertFalse(entry.parent.exists())
            self.assertFalse(small_nav.exists())
            self.assertFalse(large_path.exists())

    def test_deep_unicode_rename_keeps_bounded_inventory_and_index_rows(self):
        """Quoting a long rename must not hide either path or its patch range from text readers."""
        with tempfile.TemporaryDirectory() as directory:
            root = repository(directory)
            leaves = root.joinpath(*["é" * 72] * 8)
            leaves.mkdir(parents=True)
            (leaves / "old.py").write_text("original\n")
            gw.git(root, "add", ".")
            gw.git(root, "commit", "-m", "add deep source file")
            gw.git(root, "switch", "-c", "ab/1-review")
            (leaves / "old.py").rename(leaves / "new.py")
            (root / "large.py").write_text("text data\n" * 1800)
            gw.git(root, "add", ".")
            gw.git(root, "commit", "-m", "rename deep source file")

            task = Task("1", "1", "Review")
            prompt = workflow.reviewer_handoff(root, "main", task, task, [task], "", committed_scope(root),
                                               "", "deep-rename",
                                               text_settings=WorkflowConfig(text_max_bytes=1048576))
            manifest, _ = package(payload_of(prompt))
            entry = bounded_entry(self, manifest["navigation"])
            artifacts = manifest["artifacts"]
            inventory = Path(artifacts["changed-paths.txt"]["path"]).read_bytes().splitlines()
            rename, expected = next((number, row) for number, row in enumerate(inventory, 1)
                                    if row.startswith(b"R100\t"))
            self.assertGreater(len(expected), 4096)
            indexes = sorted(entry.parent.glob("index-*.txt"))
            self.assertEqual(join_fragments(self, indexes, b"F%d" % rename), expected)
            self.assertIn(b"  patch=f%04d-p000001.txt" % rename, b"".join(page.read_bytes() for page in indexes))
            patch_path = Path(artifacts["full.diff"]["path"])
            self.assertEqual(reconstruct_patch(entry.parent), patch_path.read_bytes())
            workflow.cleanup_review_evidence(patch_path.parent)
            self.assertFalse(entry.parent.exists())

    def test_submodule_settings_cannot_expand_the_parent_patch_or_break_its_index(self):
        """Index the enclosing gitlink without exposing another repository's log or source."""
        with tempfile.TemporaryDirectory() as directory, tempfile.TemporaryDirectory() as child_directory:
            root = repository(directory)
            child = repository(child_directory, remote=False)
            gw.git(root, "-c", "protocol.file.allow=always", "submodule", "add", child, "nested")
            gw.git(root, "commit", "-am", "add submodule")
            gw.git(root, "switch", "-c", "ab/1-review")
            nested = root / "nested"
            gw.git(nested, "config", "user.name", "Test")
            gw.git(nested, "config", "user.email", "test@example.invalid")
            (nested / "inner.py").write_text("nested content\n")
            gw.git(nested, "add", "inner.py")
            gw.git(nested, "commit", "-m", "change nested file")
            (root / "large.py").write_text("base content\n" * 1500)
            gw.git(root, "add", "nested", "large.py")
            gw.git(root, "commit", "-m", "change reviewed files")
            scope = committed_scope(root)
            span = f"{scope['base_head']}...{scope['head']}"
            task = Task("1", "1", "Review")
            for mode, included in (("diff", b"diff --git a/nested/inner.py"),
                                   ("log", b"> change nested file")):
                with self.subTest(mode=mode):
                    gw.git(root, "config", "diff.submodule", mode)
                    expected = subprocess.check_output(["git", "-c", "core.quotePath=true", "diff", "--no-color",
                                                        "--no-ext-diff", "--no-textconv", "--find-renames", span, "--"],
                                                       cwd=root)
                    self.assertIn(included, expected)
                    prompt = workflow.reviewer_handoff(root, "main", task, task, [task], "", scope, "", mode,
                                                       text_settings=WorkflowConfig(text_max_bytes=1048576))
                    manifest, _ = package(payload_of(prompt))
                    artifacts = manifest["artifacts"]
                    actual = Path(artifacts["full.diff"]["path"]).read_bytes()
                    self.assertNotIn(included, actual)
                    self.assertEqual(actual, gw.git(root, "diff", "--submodule=short", span, "--", raw=True))
                    self.assertIn("M\tnested", Path(artifacts["changed-paths.txt"]["path"]).read_text())
                    self.assertTrue(manifest["navigation"]["indexed"])
                    entry = bounded_entry(self, manifest["navigation"])
                    self.assertIn(b"\tM\tnested\n  patch=", entry.read_bytes())
                    self.assertEqual(reconstruct_patch(entry.parent), actual)

                    # Exercise the fallback with Git's actual inline submodule formats.
                    options = tuple(arg for arg in gw.COMMITTED_DIFF if arg != "--submodule=short")
                    with patch.object(gw, "COMMITTED_DIFF", options):
                        prompt = workflow.reviewer_handoff(root, "main", task, task, [task], "", scope,
                                                           "", f"{mode}-unindexed",
                                                           text_settings=WorkflowConfig(text_max_bytes=1048576))
                    manifest, _ = package(payload_of(prompt))
                    actual = Path(manifest["artifacts"]["full.diff"]["path"]).read_bytes()
                    self.assertIn(b"\nSubmodule nested ", actual)
                    self.assertEqual(actual, expected)
                    self.assertFalse(manifest["navigation"]["indexed"])
                    entry = bounded_entry(self, manifest["navigation"])
                    index = entry.read_bytes()
                    self.assertIn(b"\tM\tnested\n", index)
                    self.assertIn(b"\npatch: patch-000001.txt (pages=", index)
                    if mode == "log":
                        self.assertIn(b"\nsections: sections-000001.txt\n", index)
                        self.assertTrue((entry.parent / "sections-000001.txt").is_file())
                    self.assertEqual(reconstruct_patch(entry.parent), actual)

    def test_explicit_larger_limit_keeps_all_required_content_and_compact_metadata_still_has_its_own_bound(self):
        """A deliberate larger budget preserves requirements; a tiny metadata budget still fails early."""
        with tempfile.TemporaryDirectory() as directory:
            root = repository(directory)
            gw.git(root, "switch", "-c", "ab/1-large-review")
            for index in range(250):
                (root / f"changed-{index:03}.txt").write_text(f"change {index}\n")
            gw.git(root, "add", ".")
            gw.git(root, "commit", "-m", "many changed paths")
            requirement_marker = "FULL_NORMATIVE_REQUIREMENT_" * 8000
            author_marker = "UNTRUSTED_AUTHOR_CLAIM_" * 8000
            task = Task("task-" + "i" * 1000, "1", "Title " + "t" * 1000,
                        description="## Goal\n" + requirement_marker + "\n")
            prompt = workflow.reviewer_handoff(root, "main", task, task, [task], author_marker, committed_scope(root),
                                               "", "bounded",
                                               text_settings=WorkflowConfig(text_max_bytes=1048576))
            payload = payload_of(prompt)
            manifest, _ = package(payload)
            self.assertLessEqual(len(prompt.encode()), 1048576)
            for included in (requirement_marker, author_marker):
                self.assertIn(included, prompt)
            self.assertNotIn("changed-042.txt", prompt)
            self.assertIn(requirement_marker, Path(manifest["artifacts"]["task.md"]["path"]).read_text())
            self.assertEqual(Path(manifest["artifacts"]["author-report.md"]["path"]).read_text(), author_marker)
            self.assertEqual(len(Path(manifest["artifacts"]["changed-paths.txt"]["path"]).read_text().splitlines()), 250)
            workflow.cleanup_review_evidence(Path(payload["manifest"]["path"]).parent)

            rejected_path = workflow.review_evidence_path(root, task.id, "rejected")
            with patch.object(workflow, "REVIEW_HANDOFF_MAX_BYTES", 1), \
                 self.assertRaisesRegex(AgentBoxError, "Compact reviewer handoff exceeds"):
                workflow.reviewer_handoff(root, "main", task, task, [task], author_marker, committed_scope(root),
                                          "", "rejected",
                                          text_settings=WorkflowConfig(text_max_bytes=1048576))
            self.assertFalse(rejected_path.exists())


if __name__ == "__main__":
    unittest.main()


class ReviewAuthorTests(WorkflowCase):
    """With other_vendor_first the coordinator must name the code's authors; nothing guesses them."""

    def setUp(self):
        super().setUp()
        self.config.workflow.review.policy = "always"
        self.config.workflow.review.other_vendor_first = True

    def reviewer(self, *flags):
        return self.run_workflow("inspect", "1", *flags)["execution"]["reviewer"]

    def test_inspect_names_the_rerun_until_authors_are_named(self):
        """A route computed without the authors could be the authors' own vendor."""
        self.assertEqual(self.reviewer()["mode"], "authors-required")
        self.assertIn("--author VENDOR", self.reviewer()["next"])
        self.assertTrue(self.reviewer("--author", "codex")["managed"].endswith("review 1 --author codex"))
        self.assertTrue(self.reviewer("--author", "unknown")["managed"].endswith("review 1 --author unknown"))
        self.config.workflow.review.models = [candidate("codex", "a", "high"), candidate("claude", "m", "high")]
        install_profiles(self.config)
        self.assertEqual(self.reviewer("--author", "codex")["native"], {"claude": "ab-reviewer"})
        self.config.workflow.pins["reviewer"] = [candidate("codex", "a", "high")]
        self.assertEqual(self.reviewer()["managed"], "agent-box workflow review 1")
        del self.config.workflow.pins["reviewer"]
        self.config.workflow.review.other_vendor_first = False
        self.assertEqual(self.reviewer()["managed"], "agent-box workflow review 1")

    def test_an_empty_reviewer_list_needs_no_authors(self):
        """With nothing to order, the session's own native reviewer runs whoever wrote the code."""
        self.config.workflow.review.models = []
        self.assertEqual(self.reviewer()["mode"], "native")

    def test_managed_review_refuses_before_a_round_without_authors(self):
        """Forgetting the authors spends nothing; naming them reaches candidate selection."""
        with patch.object(workflow, "run") as provider, self.assertRaisesRegex(AgentBoxError, "--author VENDOR"):
            self.run_workflow("review", "1")
        provider.assert_not_called()
        self.assertFalse(workflow.review_budget_path(self.root, BINDING, self.task).exists())
        with patch.object(workflow, "candidates", side_effect=workflow.candidates) as select, \
             patch.object(workflow, "usage_snapshot", return_value={}), \
             patch.object(workflow, "run", return_value=answer()):
            self.run_workflow("review", "1", "--author", "codex", "claude")
        self.assertEqual(select.call_args.kwargs["authors"], ("codex", "claude"))

    def test_author_names_are_checked(self):
        """A typo would silently keep the authors' vendor first."""
        for flags, message in ((("--author", "unknown", "codex"), "cannot be combined"),
                               (("--author", "cladue"), "Unknown --author vendor cladue")):
            with self.subTest(flags=flags), self.assertRaisesRegex(AgentBoxError, message):
                self.run_workflow("inspect", "1", *flags)
