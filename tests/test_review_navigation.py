"""Local review navigation locates changes in the authoritative patch."""
import os
import tempfile
import unittest

from agent_box import git_workflow as gw
from agent_box.review_navigation import index_paths
from workflow_fixtures import repository


class ReviewNavigationTests(unittest.TestCase):
    def test_large_git_patch_ranges_preserve_renamed_deleted_and_binary_paths(self):
        """Navigation must point into the saved patch even when Git quotes path names."""
        with tempfile.TemporaryDirectory() as directory:
            root = repository(directory)
            gw.git(root, "config", "core.quotePath", "false")
            old_name = "odd \tline\nold.py"
            new_name = "odd \tline\nnew.py"
            other_name = "section \u2028 label.py"
            (root / old_name).write_text("value = 1\n" * 12)
            (root / "blob.bin").write_bytes(b"\x00\xff")
            (root / "deleted.py").write_text("removed\n")
            (root / other_name).write_text("before\n")
            gw.git(root, "add", "--all")
            gw.git(root, "commit", "-m", "stage old files")
            (root / old_name).rename(root / new_name)
            (root / "blob.bin").write_bytes(b"\x00\xa5")
            (root / "deleted.py").unlink()
            (root / other_name).write_text("after\n")
            (root / "wide.py").write_text("new = value\n" * 6000)
            gw.git(root, "add", "--all")
            gw.git(root, "commit", "-m", "stage mixed changes")
            args = ("diff", "--no-ext-diff", "--no-textconv", "--find-renames")
            patch = gw.git(root, *args, "HEAD^...HEAD", "--", raw=True)
            paths = gw.git(root, *args, "--name-status", "HEAD^...HEAD", "--", raw=True)

        indexed = index_paths(paths, patch).decode().split("\n")
        sections = patch.decode().split("\n")
        self.assertEqual([row.partition("\tpatch=")[0] for row in indexed], paths.decode().split("\n")[:-1])
        for row in indexed:
            name, _, locations = row.partition("\tpatch=")
            file_range, _, hunks = locations.partition("\thunks=")
            start, end = map(int, file_range.split("-"))
            selected = sections[start - 1:end]
            self.assertTrue(selected[0].startswith("diff --git "))
            self.assertEqual(sum(line.startswith("diff --git ") for line in selected), 1)
            if name.endswith("blob.bin"):
                self.assertIn("Binary files", "\n".join(selected))
                self.assertFalse(hunks)
            elif name.startswith("R100"):
                self.assertIn("rename from", "\n".join(selected))
                self.assertIn("rename to", "\n".join(selected))
            elif name.endswith("deleted.py"):
                self.assertTrue(hunks.endswith(":0+0"))
            elif name.endswith("wide.py"):
                self.assertTrue(hunks.endswith(":1+6000"))

    def test_index_distinguishes_opaque_path_bytes_with_quote_path_disabled(self):
        """Use Git-compatible labels even when raw path evidence cannot decode as UTF-8."""
        with tempfile.TemporaryDirectory() as directory:
            root = repository(directory)
            for name in (b"plain-\xff.py", b"plain-\xfe.py", b"quoted-\t\xff.py", b"plain-\\377.py"):
                (root / os.fsdecode(name)).write_text("change\n" * 850)
            gw.git(root, "add", ".")
            gw.git(root, "commit", "-m", "stage opaque path bytes")
            args = ("diff", "--find-renames", "--name-status", "HEAD^...HEAD", "--")
            paths = gw.git(root, "-c", "core.quotePath=false", *args, raw=True)
            patch = gw.git(root, "-c", "core.quotePath=false", "diff", "HEAD^...HEAD", "--", raw=True)
            quoted = gw.git(root, "-c", "core.quotePath=true", *args, raw=True)

        self.assertIn(b"plain-\xff.py", paths)
        index = index_paths(paths, patch).decode("utf-8")
        labels = [row.partition("\tpatch=")[0] for row in index.split("\n")]
        self.assertEqual(labels, quoted.decode().splitlines())
        self.assertEqual(len(set(labels)), 4)

    def test_file_ranges_survive_when_many_hunk_previews_exceed_the_budget(self):
        """Keep navigation to every file when only the hunk previews exceed the cap."""
        names = [f"file-{number}.py" for number in range(250)]
        paths = "\n".join(f"M\t{name}" for name in names)
        hunks = "".join(f"@@ -{line} +{line} @@\n-old\n+new\n" for line in range(1, 321, 10))
        patch = "\n".join(f"diff --git a/{name} b/{name}\n{hunks.rstrip()}" for name in names)
        rows = index_paths(paths.encode(), patch.encode()).decode().split("\n")
        self.assertEqual([row.partition("\tpatch=")[0] for row in rows], paths.split("\n"))
        self.assertTrue(all("\tpatch=" in row and "\thunks=" not in row for row in rows))
        self.assertTrue(rows[-1].endswith(f"-{len(patch.splitlines())}"))

    def test_small_unmatched_and_unbounded_indexes_are_omitted(self):
        """Unsupported output forms must leave a usable file inventory without incorrect offsets."""
        paths = "M\tfirst.py\nM\tsecond.py"
        for patch in ("short patch", "diff --git a/first.py b/first.py\n+" + "A" * 20000):
            with self.subTest(size=len(patch)):
                self.assertIsNone(index_paths(paths.encode(), patch.encode()))
        many_paths = "\n".join(f"M\t{number}-{'x' * 200}.py" for number in range(400))
        self.assertIsNone(index_paths(many_paths.encode(), b"A" * 20000))
