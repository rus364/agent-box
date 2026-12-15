"""Bounded review pages preserve exact evidence and fail closed on tampering."""
import hashlib
import json
import os
import re
import stat
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from agent_box import git_workflow as gw
from agent_box import review_navigation as nav
from agent_box import role_tools
from agent_box.errors import AgentBoxError


class ReviewNavigationTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.boundaries = {"base_commit": "a" * 40, "head_commit": "b" * 40}

    def build(self, raw, paths=b"", *, package=None):
        package = package or self.root / "review"
        package.mkdir()
        original = package / "full.diff"
        original.write_bytes(raw)
        sha, metadata = nav.build_review_navigation(package, original, paths, self.boundaries)
        self.assertEqual(sha, hashlib.sha256(raw).hexdigest())
        nav.verify_review_navigation(package, {"navigation": metadata, "boundaries": self.boundaries}, package)
        self.assertEqual(nav.reconstruct_patch(package / nav.NAV_DIR), raw)
        return package, metadata

    def assert_bounded(self, package, metadata):
        directory = package / nav.NAV_DIR
        count = 0
        for page in directory.glob("*.txt"):
            with self.subTest(page=page.name):
                data = page.read_bytes()
                self.assertTrue(nav.NAV_PAGE_PATTERN.fullmatch(page.name))
                self.assertTrue(data.startswith(nav.NAV_HEADER_PREFIX))
                self.assertTrue(data.endswith(b"\n"))
                self.assertLessEqual(len(data), nav.NAV_PAGE_MAX_BYTES)
                self.assertLessEqual(data.count(b"\n"), nav.NAV_PAGE_MAX_LINES)
                self.assertTrue(all(len(line) <= nav.NAV_LINE_MAX_BYTES for line in data.splitlines(keepends=True)))
                numbered = b"".join(b"%d\t" % n + line for n, line in
                                    enumerate(data.splitlines(keepends=True), 1))
                self.assertLessEqual(len(numbered), nav.NAV_PAGE_MAX_BYTES)
                self.assertTrue(all(len(line) <= nav.NAV_LINE_MAX_BYTES
                                    for line in numbered.splitlines(keepends=True)))
                data.decode("utf-8")
                self.assertEqual(stat.S_IMODE(page.stat().st_mode), 0o400)
                count += 1
        self.assertEqual(count, metadata["pages"])

    def test_git_rename_deletion_binary_and_late_hunk_use_direct_links(self):
        """Git quoting and metadata changes retain the right inventory and patch positions."""
        repo = self.root / "repo"
        repo.mkdir()

        def git(*args, **options):
            return gw.git(repo, *args, **options)

        git("init", "-b", "main")
        git("config", "user.name", "Test")
        git("config", "user.email", "test@example.invalid")
        git("config", "core.quotePath", "false")
        old = repo / "odd \tline\nold.py"
        new = repo / "odd \tline\nnew.py"
        other = repo / "section 東京 \u2028 label.py"
        deleted = repo / "deleted.py"
        binary = repo / "blob.bin"
        old.write_bytes(b"value = 1\n" * 12)
        deleted.write_bytes(b"removed\n")
        binary.write_bytes(b"\x00\xff")
        other.write_bytes(b"before\n")
        git("add", "--all")
        git("commit", "-m", "old files")
        old.rename(new)
        deleted.unlink()
        binary.write_bytes(b"\x00\xa5")
        other.write_bytes(b"after\n")
        (repo / "z-wide.py").write_bytes(b"new = value\n" * 5000 + b"marked change\n")
        git("add", "--all")
        git("commit", "-m", "mixed changes")
        args = ("diff", "--no-ext-diff", "--no-textconv", "--find-renames")
        raw = git(*args, "HEAD^...HEAD", "--", raw=True)
        paths = git(*args, "--name-status", "HEAD^...HEAD", "--", raw=True)
        package, metadata = self.build(raw, paths)
        self.assert_bounded(package, metadata)
        self.assertTrue(metadata["indexed"])

        directory = package / nav.NAV_DIR
        entry = (directory / nav.NAV_ENTRY).read_bytes()
        self.assertEqual(re.findall(rb"^F[0-9]+\t(.*)$", entry, re.MULTILINE), paths.splitlines())
        for evidence in (b"Binary files ", b"rename from ", b"rename to ", b"deleted file mode "):
            self.assertTrue(any(evidence in page.read_bytes() for page in directory.glob("f*-p000001.txt")))
        late = re.search(rb"^F5\tA\tz-wide\.py\n  patch=(f[0-9]+-p000001\.txt)"
                         rb" pages=([0-9]+) lines=[0-9]+-[0-9]+\n  hunks=\1@L([0-9]+)\(\+1,5001\)",
                         entry, re.MULTILINE)
        self.assertIsNotNone(late)
        page = late[1].decode()
        self.assertGreater(int(late[2]), 20)
        self.assertIn(int(late[3]), nav.nav_patch_line_numbers((directory / page).read_text()))
        last_page = directory / f"{page.split('-p')[0]}-p{int(late[2]):06d}.txt"
        self.assertIn(b"+marked change\n", last_page.read_bytes())

    def test_many_short_and_blank_lines_have_bounded_complete_pages(self):
        """The line limit applies even when thousands of lines would fit the byte budget."""
        raw = b"\n+x\n" * 750
        package, metadata = self.build(raw)
        self.assert_bounded(package, metadata)
        directory = package / nav.NAV_DIR
        self.assertFalse((directory / "sections-000001.txt").exists())
        selector = "patch-000001.txt"
        observed = []
        while selector is not None:
            page = (directory / selector).read_text()
            observed.extend(sorted(nav.nav_patch_line_numbers(page)))
            following = re.search(r"^Next: (\S+)$", page, re.MULTILINE)
            selector = following[1] if following else None
        self.assertEqual(observed, list(range(1, 1501)))

    def test_huge_lines_preserve_utf8_and_complete_escape_tokens(self):
        """Raw chunk boundaries and expanded escapes must remain reversible on every fragment."""
        mixed = ("東京 🦊".encode() + b"\\\x00\r\xff\xfe") * 3400
        fixtures = (b"a" * 65534 + "🦊東京".encode() * 7000 + b"\n", mixed + b"\n")
        for index, raw in enumerate(fixtures):
            with self.subTest(escaped=bool(index)):
                package, metadata = self.build(raw, package=self.root / f"review-{index}")
                self.assertEqual(metadata["encoding"], "escaped-utf-8" if index else "utf-8")
                self.assert_bounded(package, metadata)
                display_offset = 0
                unescaped = bytearray()
                fragments = sorted((package / nav.NAV_DIR).glob("patch-*.txt"))
                for page in fragments:
                    for match in re.finditer(rb"^1:([0-9]+)(\+)?\t(.*)\n", page.read_bytes(), re.MULTILINE):
                        self.assertEqual(int(match[1]), display_offset)
                        display_offset += len(match[3])
                        match[3].decode("utf-8")
                        unescaped.extend(nav.unescape_bytes(match[3]) if index else match[3])
                self.assertEqual(unescaped, raw[:-1])
                self.assertRegex(fragments[-1].read_bytes(),
                                 rb"\n1:[0-9]+\t[^\n]+\n--- END PAGE \(lines 1\.\.[0-9]+\) ---")

    def test_long_unterminated_patch_keeps_trailing_newline_metadata_at_end(self):
        """The synthetic display newline never becomes an extra byte in the original."""
        raw = b"diff --git a/x b/x\n@@ -1 +1 @@\n-main\n+" + b"x" * 12000
        package, metadata = self.build(raw, b"M\tx\n")
        self.assert_bounded(package, metadata)
        directory = package / nav.NAV_DIR
        pages = sorted(directory.glob("f0001-p*.txt"))
        self.assertGreater(len(pages), 1)
        for page in pages[:-1]:
            self.assertNotIn(b"trailing_newline: no", page.read_bytes())
        self.assertTrue(pages[-1].read_bytes().endswith(b"END OF PATCH\ntrailing_newline: no\n"))

    def test_large_inventory_and_hunk_indexes_link_to_late_middle_change(self):
        """Files and changes are reachable without opening preceding patch pages."""
        files = [f"file-{index:03d}.txt" for index in range(1, 301)]
        paths = "".join(f"M\t{name}\n" for name in files).encode()
        sections = []
        for index, name in enumerate(files):
            section = f"diff --git a/{name} b/{name}\n"
            if index == 0:
                section += "".join(f"@@ -{position} +{position} @@\n-old\n+marker-{position}\n"
                                   for position in range(1, 301))
            else:
                section += "old mode 100644\nnew mode 100755\n"
            sections.append(section)
        raw = "".join(sections).encode()
        package, metadata = self.build(raw, paths)
        self.assert_bounded(package, metadata)
        self.assertEqual(metadata["files"], 300)
        directory = package / nav.NAV_DIR
        self.assertGreater(len(list(directory.glob("index-*.txt"))), 1)
        self.assertIn(b"  hunks=f0001-h000001.txt (300 hunks)\n", (directory / nav.NAV_ENTRY).read_bytes())
        self.assertGreater(len(list(directory.glob("f0001-h*.txt"))), 1)
        hunk_page = (directory / "f0001-h000002.txt").read_bytes()
        middle = re.search(rb"^H165\tL([0-9]+) \+165 -> (\S+)$", hunk_page, re.MULTILINE)
        self.assertIsNotNone(middle)
        direct = (directory / middle[2].decode()).read_text()
        self.assertIn(int(middle[1]), nav.nav_patch_line_numbers(direct))
        self.assertIn("+marker-165", direct)

        inventory = b"".join(page.read_bytes() for page in sorted(directory.glob("index-*.txt")))
        last = re.search(rb"^F300\tM\tfile-300\.txt\n  patch=(\S+)", inventory, re.MULTILINE)
        self.assertIsNotNone(last)
        self.assertIn(b"diff --git a/file-300.txt", (directory / last[1].decode()).read_bytes())

    def test_missing_index_preserves_all_inventory_rows_and_patch_bytes(self):
        """Inline submodule logs and unmatched sections use the complete unindexed chain."""
        patches = (
            b"diff --git a/sub b/sub\nSubmodule sub abc..def:\n  > log\n"
            b"diff --git a/foo b/foo\nBinary files a/foo and b/foo differ\n",
            b"diff --git a/sub b/sub\n" + b"+short\n" * 300,
            b"preface\n" + b"diff --git a/sub b/sub\n" * 2,
        )
        paths = b"M\tsub\nM\tfoo\n"
        for index, raw in enumerate(patches):
            with self.subTest(case=index):
                package, metadata = self.build(raw, paths, package=self.root / f"review-{index}")
                self.assertFalse(metadata["indexed"])
                self.assert_bounded(package, metadata)
                entry = Path(metadata["entry"]).read_bytes()
                self.assertIn(b"indexed: no\ninventory_encoding: utf-8\n", entry)
                self.assertIn(b"patch: patch-000001.txt (pages=", entry)
                self.assertIn(b"F1\tM\tsub\nF2\tM\tfoo\n", entry)

    def test_unindexed_submodule_sections_link_directly_to_late_file_and_hunk(self):
        """A submodule log may span many pages before the next file's first change."""
        log = b"  > replicated commit subject\n" * 2400
        raw = (b"Submodule sub abc..def:\n" + log
               + b"diff --git a/late b/late\n@@ -8 +12 @@\n-old\n+marked change\n")
        package, metadata = self.build(raw, b"M\tsub\nM\tlate\n")
        self.assertFalse(metadata["indexed"])
        self.assert_bounded(package, metadata)
        directory = package / nav.NAV_DIR
        entry = (directory / nav.NAV_ENTRY).read_bytes()
        link = re.search(rb"^sections: (\S+)$", entry, re.MULTILINE)
        self.assertIsNotNone(link)
        sections = (directory / link[1].decode()).read_bytes()
        self.assertIn(b"S1\tSubmodule sub abc..def:\n  patch=patch-000001.txt line=1\n", sections)

        file = re.search(rb"^S2\tdiff --git a/late b/late\n"
                         rb"  patch=(?P<page>patch-[0-9]+\.txt) line=(?P<line>[0-9]+)$",
                         sections, re.MULTILINE)
        hunk = re.search(rb"^H\tL(?P<line>[0-9]+) \+12 -> (?P<page>patch-[0-9]+\.txt)$",
                         sections, re.MULTILINE)
        self.assertIsNotNone(file)
        self.assertIsNotNone(hunk)
        self.assertEqual(int(file["line"]), 2402)
        self.assertEqual(int(hunk["line"]), 2403)
        for match in (file, hunk):
            self.assertNotEqual(match["page"], b"patch-000001.txt")
        file_page = (directory / file["page"].decode()).read_bytes()
        self.assertIn(file["line"] + b"\tdiff --git a/late b/late\n", file_page)
        hunk_page = (directory / hunk["page"].decode()).read_bytes()
        self.assertIn(hunk["line"] + b"\t@@ -8 +12 @@\n", hunk_page)
        self.assertIn(b"2405\t+marked change\n", hunk_page)

    def test_unindexed_section_pages_bound_escaped_headers_and_continue_without_inventory(self):
        """The full escaped header and every hunk remain reachable without name-status rows."""
        long_header = b"diff --git " + ("東京🦊".encode() + b"\\\x01\xff") * 6000
        hunks = [f"@@ -{line} +{line} @@\n-old\n+new\n".encode() for line in range(1, 301)]
        raw = long_header + b"\n" + b"".join(hunks)
        package, metadata = self.build(raw)
        self.assertFalse(metadata["indexed"])
        self.assert_bounded(package, metadata)
        directory = package / nav.NAV_DIR
        entry = (directory / nav.NAV_ENTRY).read_bytes()
        self.assertIn(b"sections: sections-000001.txt\n", entry)
        self.assertFalse(nav.nav_inventory_delivered(entry.decode()))

        selector = "sections-000001.txt"
        section_rows = []
        observed = []
        count = 0
        while selector:
            count += 1
            page = (directory / selector).read_bytes()
            section_rows.extend(row for row in page.splitlines() if row.startswith((b"S1:", b"  patch=")))
            positions = re.findall(rb"^H\tL([0-9]+) \+([0-9]+) -> ", page, re.MULTILINE)
            observed.extend((int(line), int(head)) for line, head in positions)
            following = re.search(rb"^Next: (\S+)$", page, re.MULTILINE)
            if not following:
                self.assertTrue(page.endswith(b"END OF SECTION INDEX\n"))
                break
            selector = following[1].decode()
            self.assertEqual(selector, f"sections-{count + 1:06d}.txt")
        self.assertGreater(count, 1)
        self.assertEqual(observed, [(2 + 3 * (head - 1), head) for head in range(1, 301)])

        self.assertGreater(len(section_rows), 2)
        self.assertEqual(section_rows[-1], b"  patch=patch-000001.txt line=1")
        self.assertIn(rb"\\\x01\xff", section_rows[0])
        display_offset = 0
        decoded = bytearray()
        fragments = section_rows[:-1]
        for index, row in enumerate(fragments, 1):
            position, fragment = row.split(b"\t", 1)
            more = b"+" if index < len(fragments) else b""
            self.assertEqual(position, b"S1:%d%s" % (display_offset, more))
            display_offset += len(fragment)
            decoded.extend(nav.unescape_bytes(fragment))
        self.assertEqual(decoded, long_header)

    def test_unindexed_sections_keep_distinct_long_path_suffixes_with_direct_links(self):
        """Files sharing an overlong prefix remain distinguishable and directly reachable."""
        prefix = b"shared-directory/" * 70
        alpha = prefix + b"alpha.py"
        beta = prefix + b"beta.py"
        headers = (b"diff --git a/%s b/%s" % (alpha, alpha), b"diff --git a/%s b/%s" % (beta, beta))
        alpha_change = (b"--- a/%s\n+++ b/%s\n@@ -1 +1,300 @@\n-old\n" % (alpha, alpha) + b"+new\n" * 300)
        raw = headers[0] + b"\n" + alpha_change + headers[1] + b"\nold mode 100644\nnew mode 100755\n"
        package, metadata = self.build(raw)
        self.assertFalse(metadata["indexed"])
        directory = package / nav.NAV_DIR
        page = (directory / "sections-000001.txt").read_bytes()
        lines = [b"%d\t" % number + row for number, row in enumerate(page.splitlines(keepends=True), 1)]
        self.assertLess(sum(map(len, lines)), nav.NAV_PAGE_MAX_BYTES)
        self.assertLess(len(lines), nav.NAV_PAGE_MAX_LINES)
        self.assertLess(max(map(len, lines)), nav.NAV_LINE_MAX_BYTES)
        self.assertTrue(page.endswith(b"END OF SECTION INDEX\n"))

        positions = (1, alpha_change.count(b"\n") + 2)
        selectors = []
        for section, (header, position) in enumerate(zip(headers, positions), 1):
            match = re.search(rb"^((?:S%d:[0-9]+\+?\t[^\n]+\n)+)"
                              rb"  patch=(patch-[0-9]{6}\.txt) line=([0-9]+)$" % section,
                              page, re.MULTILINE)
            self.assertIsNotNone(match)
            rows, selector, line = match.groups()
            fragments = [row.split(b"\t", 1)[1] for row in rows.splitlines()]
            self.assertEqual(b"".join(fragments), header)
            self.assertEqual(int(line), position)
            patch_page = (directory / selector.decode()).read_bytes()
            self.assertRegex(patch_page, rb"(?m)^" + line + rb":0\+\tdiff --git a/")
            selectors.append(selector)
        self.assertNotEqual(selectors[0], selectors[1])

    def test_inventory_escapes_and_fragments_do_not_lose_odd_bytes(self):
        """Fallback inventory paging uses reversible offsets even for an overlong path row."""
        row = b"M\t" + ("東京🦊".encode() + b"\\\x01\xff") * 3400
        package, metadata = self.build(b"unindexed change\n", row + b"\nD\tother")
        self.assert_bounded(package, metadata)
        directory = package / nav.NAV_DIR
        entry = (directory / nav.NAV_ENTRY).read_bytes()
        self.assertIn(b"inventory_encoding: escaped-utf-8\n", entry)
        fragments = []
        offset = 0
        pages = sorted(directory.glob("index-*.txt"))
        for page in pages:
            for match in re.finditer(rb"^F1:([0-9]+)\+?\t(.*)\n", page.read_bytes(), re.MULTILINE):
                self.assertEqual(int(match[1]), offset)
                offset += len(match[2])
                fragments.append(nav.unescape_bytes(match[2]))
        self.assertEqual(b"".join(fragments), row)
        self.assertIn(b"F2\tD\tother\n", pages[-1].read_bytes())

    def test_section_detection_crosses_stream_chunk_boundaries(self):
        """An exact count cannot hide a submodule marker split across input chunks."""
        position = 65536 - 3
        prefix = b"diff --git a/sub b/sub\n"
        raw = prefix + b"x" * (position - len(prefix) - 1) + b"\nSubmodule sub abc..def:\n"
        package, metadata = self.build(raw, b"M\tsub\n")
        self.assertFalse(metadata["indexed"])
        self.assert_bounded(package, metadata)

    def test_empty_patch_has_one_index_and_no_patch_access(self):
        """The canonical entry describes an empty scoped diff without a synthetic patch."""
        package, metadata = self.build(b"")
        self.assertEqual(metadata["pages"], 1)
        self.assert_bounded(package, metadata)
        entry = Path(metadata["entry"]).read_text()
        self.assertIn("No changes in " + self.boundaries["base_commit"] + "..." + self.boundaries["head_commit"], entry)
        self.assertTrue(entry.endswith("END OF INDEX\n"))

    def test_missing_modified_foreign_and_linked_pages_are_rejected(self):
        """Verification rejects mutations even when a foreign page has the right name."""
        faults = ("missing", "modified page", "checksums", "reordered", "extra", "symlink", "hardlink")
        for index, fault in enumerate(faults):
            with self.subTest(fault=fault):
                package, metadata = self.build(b"+original\n", package=self.root / f"review-{index}")
                directory = package / nav.NAV_DIR
                page = directory / "patch-000001.txt"
                if fault == "missing":
                    page.unlink()
                elif fault == "modified page":
                    page.chmod(0o600)
                    page.write_bytes(page.read_bytes().replace(b"original", b"inserted"))
                    page.chmod(0o400)
                elif fault in ("checksums", "reordered"):
                    checksums = directory / nav.NAV_CHECKSUMS
                    content = checksums.read_bytes()
                    if fault == "reordered":
                        content = b"".join(reversed(content.splitlines(keepends=True)))
                    else:
                        content = (b"1" if content.startswith(b"0") else b"0") + content[1:]
                    checksums.chmod(0o600)
                    checksums.write_bytes(content)
                    checksums.chmod(0o400)
                elif fault == "extra":
                    (directory / "index-000002.txt").touch()
                else:
                    foreign = self.root / f"foreign-{index}"
                    page.rename(foreign)
                    if fault == "hardlink":
                        os.link(foreign, page)
                    else:
                        page.symlink_to(foreign)
                with self.assertRaises(AgentBoxError):
                    nav.verify_review_navigation(package, {"navigation": metadata, "boundaries": self.boundaries}, package)

    def test_cleanup_uses_only_the_sorted_manifest_bound_ledger(self):
        """Cleanup keeps using the saved round binding after evidence is replaced."""
        def write_binding(package, metadata):
            manifest = json.dumps({"navigation": metadata, "boundaries": self.boundaries}).encode("utf-8")
            (package / "manifest.json").write_bytes(manifest)
            digest = hashlib.sha256(manifest).hexdigest()
            descriptor = package / "descriptor.json"
            descriptor.write_text(json.dumps({"input": {"manifest_sha256": digest}}), encoding="utf-8")
            descriptor.chmod(0o400)
            return digest

        package, metadata = self.build(b"+original\n" * 300)
        package.chmod(0o700)
        directory = package / nav.NAV_DIR
        expected_manifest_sha256 = write_binding(package, metadata)
        checksums = directory / nav.NAV_CHECKSUMS
        content = checksums.read_bytes()
        names = [record.split()[1].decode("ascii") for record in content.splitlines()]
        self.assertEqual(names, sorted(set(names)))

        nav_fd, ledger_stream, ledger_size, ledger_identity = nav.verify_nav_ledger_for_cleanup(package, directory)
        try:
            for name in names:
                with self.subTest(page=name):
                    self.assertTrue(nav.ledger_contains_page(nav_fd, ledger_stream, ledger_size, ledger_identity, name))
            foreign = "index-000099.txt"
            self.assertFalse(nav.ledger_contains_page(nav_fd, ledger_stream, ledger_size, ledger_identity, foreign))

            replacement = directory / "replacement"
            changed = content.replace(nav.NAV_ENTRY.encode("ascii"), foreign.encode("ascii"))
            self.assertNotEqual(changed, content)
            replacement.write_bytes(changed)
            replacement.chmod(0o400)
            replacement.replace(checksums)
            self.assertEqual(checksums.stat().st_size, ledger_size)
            self.assertFalse(nav.ledger_contains_page(nav_fd, ledger_stream, ledger_size, ledger_identity,
                                                     "patch-000001.txt"))
        finally:
            ledger_stream.close()
            os.close(nav_fd)

        with self.assertRaisesRegex(AgentBoxError, "Invalid review navigation checksum ledger"):
            nav.verify_nav_ledger_for_cleanup(package, directory)

        other, other_metadata = self.build(b"+replacement\n", package=self.root / "other")
        other_manifest_sha256 = write_binding(other, other_metadata)
        self.assertNotEqual(other_manifest_sha256, expected_manifest_sha256)
        directory.rename(self.root / "old-nav")
        (other / nav.NAV_DIR).rename(directory)
        for filename in ("descriptor.json", "manifest.json"):
            (other / filename).replace(package / filename)
        with self.assertRaisesRegex(AgentBoxError, "Review evidence manifest changed"):
            nav.verify_nav_ledger_for_cleanup(package, directory, expected_manifest_sha256=expected_manifest_sha256)

    def test_page_digest_verifies_delivered_bytes_against_the_round(self):
        """A matching page entry alone cannot authorize a changed ledger or scope."""
        package, metadata = self.build(b"+original\n")
        directory = package / nav.NAV_DIR
        manifest = {"navigation": metadata, "boundaries": self.boundaries}
        manifest_path = package / "manifest.json"
        manifest_path.write_text(json.dumps(manifest))
        base_fd = os.open(package, os.O_RDONLY | os.O_DIRECTORY)
        self.addCleanup(os.close, base_fd)
        nav_fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
        self.addCleanup(os.close, nav_fd)
        name = "patch-000001.txt"
        raw = (directory / name).read_bytes()
        self.assertTrue(nav.verify_nav_page_digest(base_fd, nav_fd, name, raw))
        self.assertFalse(nav.verify_nav_page_digest(base_fd, nav_fd, name, raw.replace(b"original", b"modified")))
        self.assertFalse(nav.verify_nav_page_digest(base_fd, nav_fd, nav.NAV_ENTRY, raw))
        self.assertFalse(nav.verify_nav_page_digest(base_fd, nav_fd, "../" + name, raw))

        checksums = directory / nav.NAV_CHECKSUMS
        contents = checksums.read_bytes()
        checksum = f"{hashlib.sha256(raw).hexdigest()}  {name}\n".encode()
        checksums.chmod(0o600)
        checksums.write_bytes(checksum)
        self.assertFalse(nav.verify_nav_page_digest(base_fd, nav_fd, name, raw))
        checksums.write_bytes(contents)

        manifest["boundaries"] = self.boundaries | {"head_commit": "c" * 40}
        manifest_path.write_text(json.dumps(manifest))
        self.assertFalse(nav.verify_nav_page_digest(base_fd, nav_fd, name, raw))
        manifest_path.write_text('{"boundaries":')
        self.assertFalse(nav.verify_nav_page_digest(base_fd, nav_fd, name, raw))
        manifest_path.unlink()
        self.assertFalse(nav.verify_nav_page_digest(base_fd, nav_fd, name, raw))

    def test_page_digest_rejects_linked_manifest_or_checksums(self):
        """A pinned directory grants no access through a symlink or hard-link alias."""
        package, metadata = self.build(b"+original\n")
        directory = package / nav.NAV_DIR
        manifest_path = package / "manifest.json"
        manifest_path.write_text(json.dumps({"navigation": metadata, "boundaries": self.boundaries}))
        base_fd = os.open(package, os.O_RDONLY | os.O_DIRECTORY)
        self.addCleanup(os.close, base_fd)
        nav_fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
        self.addCleanup(os.close, nav_fd)
        name = "patch-000001.txt"
        raw = (directory / name).read_bytes()
        for source in (manifest_path, directory / nav.NAV_CHECKSUMS):
            with self.subTest(filename=source.name):
                saved = self.root / source.name
                source.rename(saved)
                source.symlink_to(saved)
                self.assertFalse(nav.verify_nav_page_digest(base_fd, nav_fd, name, raw))
                source.unlink()
                os.link(saved, source)
                self.assertFalse(nav.verify_nav_page_digest(base_fd, nav_fd, name, raw))
                source.unlink()
                saved.rename(source)
        self.assertTrue(nav.verify_nav_page_digest(base_fd, nav_fd, name, raw))

    def test_duplicate_checksum_entry_is_rejected_even_with_matching_digest(self):
        """The checksum inventory must describe unique files rather than duplicate receipts."""
        package, metadata = self.build(b"+original\n")
        directory = package / nav.NAV_DIR
        checksums = directory / nav.NAV_CHECKSUMS
        records = checksums.read_bytes().splitlines(keepends=True)
        duplicate = "patch-000002.txt"
        page = directory / "patch-000001.txt"
        page.rename(directory / duplicate)
        page.write_bytes((directory / duplicate).read_bytes())
        page.chmod(0o400)
        corrupted = records[0] + records[0] + records[1]
        checksums.chmod(0o600)
        checksums.write_bytes(corrupted)
        checksums.chmod(0o400)
        metadata["checksums_sha256"] = hashlib.sha256(corrupted).hexdigest()
        metadata["pages"] += 1
        with self.assertRaises(AgentBoxError):
            nav.verify_review_navigation(package, {"navigation": metadata, "boundaries": self.boundaries}, package)

    def test_manifest_boundaries_must_match_checksummed_page_scope(self):
        """Valid checksums cannot make pages from a different base or head acceptable."""
        package, metadata = self.build(b"+original\n")
        for commit in ("base_commit", "head_commit"):
            with self.subTest(commit=commit):
                boundaries = self.boundaries | {commit: "c" * 40}
                manifest = {"navigation": metadata, "boundaries": boundaries}
                with self.assertRaisesRegex(AgentBoxError, "Review navigation page scope mismatch"):
                    nav.verify_review_navigation(package, manifest, package)

    def test_manifest_paths_are_bound_to_the_recorded_round(self):
        """A mount alias can read the recorded package without granting another round's entry."""
        package, metadata = self.build(b"+original\n")
        recorded = self.root / "recorded-review"
        package.rename(recorded)
        manifest = {"navigation": metadata, "boundaries": self.boundaries}
        nav.verify_review_navigation(recorded, manifest, package)
        with self.assertRaises(AgentBoxError):
            nav.verify_review_navigation(recorded, manifest, recorded)

    def test_reconstruction_rejects_unsafe_links_and_missing_fragments(self):
        """A changed continuation cannot escape the package or skip part of a line."""
        for index, fault in enumerate(("unsafe link", "missing fragment")):
            with self.subTest(fault=fault):
                package, _ = self.build(b"+" + b"x" * 16000, package=self.root / f"review-{index}")
                directory = package / nav.NAV_DIR
                first = directory / "patch-000001.txt"
                data = first.read_bytes()
                if fault == "unsafe link":
                    data = data.replace(b"Next: patch-000002.txt", b"Next: ../patch-000002.txt")
                else:
                    data = re.sub(rb"^1:[1-9][0-9]*\+\t[^\n]*\n", b"", data, count=1, flags=re.MULTILINE)
                first.chmod(0o600)
                first.write_bytes(data)
                first.chmod(0o400)
                with self.assertRaises(AgentBoxError):
                    nav.reconstruct_patch(directory)

    def test_interrupted_stage_cleans_up_only_its_own_package(self):
        """An interruption after emitting pages leaves neighboring rounds available."""
        other, metadata = self.build(b"+other\n", package=self.root / "neighbor")
        package = self.root / "interrupted"
        package.mkdir()
        original = package / "full.diff"
        original.write_bytes(b"+new\n" * 700)
        assert_page = nav._assert_page
        seen = 0

        def interrupt(data):
            nonlocal seen
            seen += 1
            assert_page(data)
            if seen == 2:
                raise KeyboardInterrupt

        with patch.object(nav, "_assert_page", side_effect=interrupt):
            with self.assertRaises(KeyboardInterrupt):
                nav.build_review_navigation(package, original, b"", self.boundaries)
        self.assertEqual(list(package.iterdir()), [original])
        nav.verify_review_navigation(other, {"navigation": metadata, "boundaries": self.boundaries}, other)
        self.assertEqual(nav.reconstruct_patch(other / nav.NAV_DIR), b"+other\n")

    def test_numbered_scope_slices_report_only_visible_patch_positions(self):
        """A narrowed retry identifies the same diff positions without retaining the header."""
        package, _ = self.build(b"@@ -1 +1 @@\n-old\n+new\n")
        page = (package / nav.NAV_DIR / "patch-000001.txt").read_text().splitlines(keepends=True)
        numbered = [f"{i}\t{line}" for i, line in enumerate(page, 1)]
        self.assertEqual(nav.nav_patch_line_numbers("".join(numbered)), {1, 2, 3})
        self.assertEqual(nav.nav_patch_line_numbers("".join(numbered[6:8])), {1, 2})
        self.assertEqual(nav.nav_patch_line_numbers("7\t2:993+\tfragment\n"), {2})
        self.assertEqual(nav.nav_patch_line_numbers("".join(numbered[-2:])), set())

    def test_scope_patch_slice_counts_a_complete_row_after_an_exhausted_start(self):
        """A recovery slice can omit its starting line and still deliver the next changed row."""
        package, metadata = self.build(b"@@ -1 +1 @@\n-old\n+new\n")
        repository = self.root / "repo"
        repository.mkdir()
        page = package / nav.NAV_DIR / "patch-000001.txt"
        lines = page.read_text().splitlines(keepends=True)
        hunk = "1\t@@ -1 +1 @@\n"
        start = lines.index(hunk) + 1
        scope = f"{self.boundaries['base_commit']}...{self.boundaries['head_commit']}"
        binding = metadata["checksums_sha256"], scope

        text, delivered = role_tools.file_tool(
            repository, (package,), "inspect_path", {"path": str(page), "start": start, "limit": 2, "offset": len(hunk)},
            with_source=True, nav_binding=binding,
        )
        self.assertTrue(text.startswith(f"{start + 1}\t2\t-old\n"))
        self.assertTrue(delivered)

    def test_inventory_delivery_requires_inventory_content_in_the_visible_slice(self):
        """Reading headers or auxiliary index pages must leave the inventory receipt pending."""
        raw = b"diff --git a/x b/x\n" + b"@@ -1 +1 @@\n-old\n+new\n" * 10
        package, _ = self.build(raw, b"M\tx\n")
        directory = package / nav.NAV_DIR
        page = (directory / nav.NAV_ENTRY).read_text()
        numbered = [f"{i}\t{line}" for i, line in enumerate(page.splitlines(keepends=True), 1)]
        actual = next(i for i, line in enumerate(numbered) if "\tF1\t" in line)
        self.assertTrue(nav.nav_inventory_delivered(page))
        self.assertTrue(nav.nav_inventory_delivered("".join(numbered)))
        self.assertTrue(nav.nav_inventory_delivered(numbered[actual]))
        self.assertFalse(nav.nav_inventory_delivered("".join(numbered[:actual])))
        self.assertFalse(nav.nav_inventory_delivered("".join(numbered[actual + 1:])))
        self.assertFalse(nav.nav_inventory_delivered(page.partition("--- CONTENT ---")[0]))
        self.assertFalse(nav.nav_inventory_delivered("F1\tM\tx\n"))
        for kind in ("f0001-h000001.txt", "f0001-p000001.txt"):
            with self.subTest(kind=kind):
                self.assertFalse(nav.NAV_INDEX_PAGE_PATTERN.fullmatch(kind))
                self.assertFalse(nav.nav_inventory_delivered((directory / kind).read_text()))

        package, _ = self.build(raw, package=self.root / "unindexed")
        section_name = "sections-000001.txt"
        section = (package / nav.NAV_DIR / section_name).read_text()
        self.assertFalse(nav.NAV_INDEX_PAGE_PATTERN.fullmatch(section_name))
        self.assertFalse(nav.nav_inventory_delivered(section))
        self.assertFalse(nav.nav_inventory_delivered("5\tH\tL2 +1 -> patch-000001.txt\n"))

    def test_inventory_delivery_recognizes_fragments_and_empty_scopes(self):
        """A recovery slice may start at a display fragment or the empty inventory row."""
        package, _ = self.build(b"unindexed change\n", b"M\t" + b"x" * 1200)
        page = (package / nav.NAV_DIR / nav.NAV_ENTRY).read_text()
        fragments = [(i, line) for i, line in enumerate(page.splitlines(keepends=True), 1) if line.startswith("F1:")]
        self.assertEqual(len(fragments), 2)
        for i, row in fragments:
            self.assertTrue(nav.nav_inventory_delivered(f"{i}\t{row}"))
        package, _ = self.build(b"", package=self.root / "empty")
        page = (package / nav.NAV_DIR / nav.NAV_ENTRY).read_text()
        self.assertTrue(nav.nav_inventory_delivered(page))
        i, row = next((i, line) for i, line in enumerate(page.splitlines(keepends=True), 1)
                      if line.startswith("No changes in "))
        self.assertTrue(nav.nav_inventory_delivered(f"{i}\t{row}"))
