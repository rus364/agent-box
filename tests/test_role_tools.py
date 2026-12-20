"""Scoped source reads honor the role's recorded commit."""
import contextlib
import io
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from agent_box import git_workflow as gw, role_tools
from workflow_fixtures import repository


class RecordedSourceTests(unittest.TestCase):
    def test_reviewer_and_sync_read_their_recorded_tree_after_edits_and_branch_switch(self):
        """A checkout switch or uncommitted edit cannot change source evidence or expose private entries."""
        with tempfile.TemporaryDirectory() as temp:
            root = repository(temp, remote=False)
            project = root / "src"
            project.mkdir()
            source = project / "changed.txt"
            removed = project / "deleted.txt"
            source.write_text("committed source\nsecond line\n", encoding="utf-8")
            removed.write_text("committed deletion target\n", encoding="utf-8")
            private = root / "private"
            private.mkdir()
            (private / "login").write_text("synthetic private data\n", encoding="utf-8")
            (project / "copy").write_bytes((private / "login").read_bytes())
            (root / ".agent-box.json").write_text("{}\n", encoding="utf-8")
            gw.git(root, "add", "-f", ".")
            gw.git(root, "commit", "-qm", "Recorded source")
            head = gw.head_sha(root)

            gw.git(root, "switch", "-qc", "another-branch")
            source.write_text("other branch source\n", encoding="utf-8")
            gw.git(root, "commit", "-qam", "Different head")
            source.write_text("uncommitted source\n", encoding="utf-8")
            removed.unlink()
            (project / "untracked.txt").touch()
            evidence = Path(temp) / "evidence"
            evidence.mkdir()
            (evidence / "report.txt").write_text("granted evidence\n", encoding="utf-8")

            cases = [
                ("changed file", {"entry": "src/changed.txt", "limit": 1}, "1\tcommitted source\n[more at line 2]"),
                ("continued file", {"entry": "src/changed.txt", "start": 2, "offset": 7}, "2\tline\n"),
                ("deleted file", {"entry": "src/deleted.txt"}, "1\tcommitted deletion target\n"),
                ("untracked file", {"entry": "src/untracked.txt"}, "Not found"),
                ("directory", {"entry": "src"}, "1\tchanged.txt\n2\tdeleted.txt\n"),
                ("directory page", {"entry": "src", "start": 2, "limit": 1}, "2\tdeleted.txt\n"),
                ("root", {"entry": "."}, "1\tsrc\n"),
                ("evidence", {"entry": str(evidence / "report.txt")}, "1\tgranted evidence\n"),
                ("private directory", {"entry": "private"}, None),
                ("private file", {"entry": "private/login"}, None),
                ("private blob copy", {"entry": "src/copy"}, None),
                ("binding", {"entry": ".agent-box.json"}, None),
                ("Git metadata", {"entry": ".git/config"}, None),
            ]
            requests = "".join(json.dumps(dict(id=index, method="tools/call",
                                              params=dict(name="inspect_path", arguments=args))) + "\n"
                               for index, (_, args, _) in enumerate(cases))
            for role, key in (("reviewer", "review_head"), ("sync", "pinned_head")):
                failed = Path(temp) / ("failed-" + role)
                config = dict(role=role, root=str(root), paths=[str(evidence)], failed=str(failed),
                              protected=[str(private)], evidence_protected=[], profiles=str(Path(temp) / "profiles"),
                              assignment={key: head})
                out = io.StringIO()
                with patch.object(sys, "stdin", io.StringIO(requests)), contextlib.redirect_stdout(out):
                    role_tools.serve(config)
                results = {reply["id"]: reply["result"] for reply in map(json.loads, out.getvalue().splitlines())}
                for index, (label, _, expected) in enumerate(cases):
                    with self.subTest(role=role, case=label):
                        result = results[index]
                        if expected is None:
                            self.assertTrue(result["isError"])
                        else:
                            self.assertFalse(result.get("isError", False))
                            self.assertEqual(result["content"][0]["text"], expected)

            # History entries read the same recorded tree, including a directory listing.
            self.assertEqual(role_tools.history(root, {"entry": "src"}, review_head=head, protected=[str(private)],
                                                profiles=str(Path(temp) / "profiles")),
                             "1\tchanged.txt\n2\tdeleted.txt\n")


    def test_history_reads_committed_symlink_as_target_text(self):
        """Requesting a symlink entry reads the recorded link without opening the target."""
        with tempfile.TemporaryDirectory() as temp:
            root = repository(temp, remote=False)
            target = Path(temp) / "outside.txt"
            target.write_text("outside checkout content\n")
            link = root / "link"
            link.symlink_to(target)
            gw.git(root, "add", "link")
            gw.git(root, "commit", "-m", "Record a symlink")
            head = gw.head_sha(root)
            link.unlink()
            link.write_text("replacement checkout content\n")

            entry = role_tools.history(root, {"entry": "link"}, review_head=head)
            self.assertEqual(entry, f"1\t{target}")

    def test_sibling_worktrees_are_hidden_without_recording_a_denied_call(self):
        """A direct read or edit receives a path hint and never touches the other task's files."""
        with tempfile.TemporaryDirectory() as temp:
            root = repository(temp, remote=False)
            directory = ".agent-box/worktrees"
            other = f"{directory}/8-child/change.txt"
            path = root / other
            path.parent.mkdir(parents=True)
            path.write_text("another task's changes\n")
            source = root / "move-me"
            source.write_text("assigned change\n")
            gw.git(root, "add", "-f", other)
            gw.git(root, "commit", "-qm", "Previously staged worktree content")
            head = gw.head_sha(root)
            cases = [("inspect_path", {"entry": ".agent-box"}),
                     ("inspect_path", {"entry": other}),
                     ("save_file", {"entry": other, "text": "replaced"}),
                     ("remove_file", {"entry": other}),
                     ("move_file", {"entry": source.name, "destination": other})]
            requests = "".join(json.dumps(dict(id=index, method="tools/call",
                                              params=dict(name=name, arguments=args))) + "\n"
                               for index, (name, args) in enumerate(cases))
            failure = Path(temp) / "failed"
            config = dict(role="worker", root=str(root), paths=[], failed=str(failure),
                          protected=[], evidence_protected=[], assignment={"writes": ["./"]})
            out = io.StringIO()
            with patch.object(sys, "stdin", io.StringIO(requests)), contextlib.redirect_stdout(out):
                role_tools.serve(config)

            listing, *direct = [reply["result"] for reply in map(json.loads, out.getvalue().splitlines())]
            self.assertNotIn("worktrees", listing["content"][0]["text"])
            for result in direct:
                self.assertFalse(result.get("isError", False))
                self.assertTrue(result["content"][0]["text"].startswith("Not found."))
            self.assertFalse(failure.exists())
            self.assertEqual(path.read_text(), "another task's changes\n")
            self.assertEqual(source.read_text(), "assigned change\n")
            # A managed assignment also hides absolute sibling paths.
            assigned = root / directory / "7-parent"
            assigned.mkdir()
            self.assertEqual(role_tools.file_tool(assigned, [], "inspect_path", {"path": str(path)}),
                             role_tools.OTHER_WORKTREE_HINT)
            self.assertNotIn("worktrees", role_tools.history(root, {"entry": ".agent-box"}, review_head=head))
            self.assertNotIn("another task's changes", role_tools.history(root, {"commit": head}))

    def test_history_listing_follows_the_recorded_head_after_a_branch_switch(self):
        """Argumentless history must list the assignment's snapshot, the same commit its file reads use."""
        with tempfile.TemporaryDirectory() as temp:
            root = repository(temp, remote=False)
            gw.git(root, "switch", "-c", "ab/7-task")
            (root / "task.txt").write_text("task\n")
            gw.git(root, "add", "task.txt")
            gw.git(root, "commit", "-m", "task commit")
            head = gw.head_sha(root)
            gw.git(root, "switch", "main")
            gw.git(root, "branch", "-D", "ab/7-task")
            self.assertNotIn(head, role_tools.history(root, {}))
            self.assertIn(head, role_tools.history(root, {}, review_head=head))
            self.assertIn(head, role_tools.history(root, {}, sync_head=head))

    def test_parent_traversal_hints_for_hidden_worktrees_and_rejects_other_paths(self):
        """Relative spellings of hidden worktrees return the usual hint without a failed call."""
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp) / "repo"
            worktrees = root / ".agent-box/worktrees"
            assigned = worktrees / "7-parent"
            sibling = worktrees / "8-child"
            assigned.mkdir(parents=True)
            sibling.mkdir()
            source = sibling / "change.txt"
            source.write_text("another task's changes\n")
            failure = Path(temp) / "failed"
            cases = (
                (root, ".agent-box/../.agent-box/worktrees/8-child/change.txt", True),
                (assigned, "../8-child/change.txt", True),
                (assigned, "../../local.txt", False),
            )

            for checkout, entry, hidden in cases:
                with self.subTest(entry=entry):
                    config = dict(role="worker", root=str(checkout), paths=[], failed=str(failure),
                                  protected=[], evidence_protected=[], assignment={"writes": ["./"]})
                    request = json.dumps(dict(id=1, method="tools/call",
                                              params=dict(name="inspect_path", arguments={"entry": entry})))
                    output = io.StringIO()
                    with patch.object(sys, "stdin", io.StringIO(request + "\n")), contextlib.redirect_stdout(output):
                        role_tools.serve(config)
                    result = json.loads(output.getvalue())["result"]
                    self.assertEqual(result.get("isError", False), not hidden)
                    self.assertEqual(failure.exists(), not hidden)
                    if hidden:
                        self.assertEqual(result["content"][0]["text"], role_tools.OTHER_WORKTREE_HINT)
                    if hidden:
                        # A history entry with the same spelling must not fail a managed review either.
                        self.assertEqual(role_tools.history(checkout, {"entry": entry}, review_head="0" * 40),
                                         role_tools.OTHER_WORKTREE_HINT)
