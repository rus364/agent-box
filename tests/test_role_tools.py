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
