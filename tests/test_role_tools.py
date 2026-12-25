"""Scoped source reads honor the role's recorded commit."""
import contextlib
import io
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from agent_box import git_workflow as gw, role_tools, text_delivery, workflow_state
from workflow_fixtures import repository


class RecordedSourceTests(unittest.TestCase):
    def test_uses_scope_follows_worker_grants_and_keeps_other_roles_scoped(self):
        """Only granted workers and Freehand stay scoped for workers; other roles stay scoped for SCOPED_PROVIDERS."""
        for provider in ("codex", "claude", "agy", "mcode"):
            self.assertFalse(role_tools.uses_scope({"provider": provider}, "worker"))
            self.assertFalse(role_tools.uses_scope({"provider": provider}, "worker", {"writes": []}))
            self.assertTrue(role_tools.uses_scope({"provider": provider}, "worker", {"writes": ["src/"]}))
            self.assertTrue(role_tools.uses_scope({"provider": provider, "scope_required": True}, "worker"))
        self.assertTrue(role_tools.uses_scope({"provider": "freehand"}, "worker"))
        for provider in ("agy", "mcode", "freehand"):
            for role in ("scout", "reviewer", "sync"):
                self.assertTrue(role_tools.uses_scope({"provider": provider}, role))
        self.assertTrue(role_tools.uses_scope({"provider": "claude"}, "sync"))
        self.assertTrue(role_tools.uses_scope({"provider": "codex"}, "reviewer", {"required_reads": {}}))
        self.assertFalse(role_tools.uses_scope({"provider": "codex"}, "reviewer"))
    @staticmethod
    def calls(root, failed, role, calls, **assignment):
        config = dict(role=role, root=str(root), paths=[], failed=str(failed), protected=[], assignment=assignment)
        return RecordedSourceTests.serve(config, calls)

    @staticmethod
    def serve(config, calls):
        requests = [dict(id=i, method="tools/call", params=dict(name=name, arguments=args))
                    for i, (name, args) in enumerate(calls)]
        output = io.StringIO()
        with patch.object(sys, "stdin", io.StringIO("".join(json.dumps(row) + "\n" for row in requests))), \
                contextlib.redirect_stdout(output):
            role_tools.serve(config)
        return [json.loads(line)["result"] for line in output.getvalue().splitlines()]

    def test_mistaken_reads_return_fixed_hints_without_receipts_or_failure(self):
        """A bad path, page or history selector must allow a subsequent read in the same run."""
        with tempfile.TemporaryDirectory() as temp:
            root = repository(temp, remote=False)
            (root / "source").write_text("first\nsecond\n")
            failed = Path(temp) / "failed"
            for role in ("worker", "scout", "reviewer", "sync"):
                requests = [("inspect_path", args) for args in (
                    {}, {"entry": 12}, {"entry": "mistyped"}, {"entry": "source/private"},
                    {"entry": "source", "offset": 999}, {"entry": "source", "start": 500},
                    {"entry": "source", "limit": 0})]
                if role in ("reviewer", "sync"):
                    requests += [("history", args) for args in (
                        {"commit": "a" * 42}, {"head": "private-ref"}, {"skip": -1}, {"start": 0})]
                requests.append(("inspect_path", {"entry": "unopened/../source", "limit": 1}))
                with self.subTest(role=role):
                    results = self.calls(root, failed, role, requests)
                    self.assertEqual(len(results), len(requests))
                    self.assertFalse(any(reply.get("isError") for reply in results))
                    for reply in results[:-1]:
                        hint = reply["content"][0]["text"]
                        self.assertTrue(hint)
                        self.assertNotIn("private", hint)
                        self.assertNotIn("second", hint)
                    self.assertIn("first", results[-1]["content"][0]["text"])
                    self.assertFalse(failed.exists())
                    self.assertEqual(role_tools.read_diagnostics(failed.parent), [])

    def test_outside_reads_return_only_a_diagnostic_hint_for_every_role(self):
        """A refused read delivers no source and must leave the role free to finish."""
        for role, tool in (("worker", "inspect_path"), ("scout", "inspect_path"), ("sync", "inspect_path"),
                           ("reviewer", "inspect_path"), ("reviewer", "history")):
            with self.subTest(role=role, tool=tool), tempfile.TemporaryDirectory() as temp:
                root = Path(temp) / "repo"
                root.mkdir()
                outside = root.parent / "private-name"
                outside.write_text("private contents")
                failed = root.parent / "failed"
                entries = (str(outside), "../private-name", "missing/../../private-name", str(root / "../private-name"))
                replies = self.calls(root, failed, role, [(tool, {"entry": entry}) for entry in entries],
                                     review_head="a" * 40)
                message = "File operation is outside the assigned scope"
                self.assertEqual(replies, [{"content": [{"type": "text", "text": message}]}] * len(entries))
                self.assertFalse(failed.exists())
                self.assertEqual(role_tools.read_diagnostics(failed.parent), [
                    dict(tool=tool, code="path_outside_scope", path="outside the checkout", message=message)
                    for _ in entries])

    def test_focused_review_requires_the_delta_even_when_the_full_diff_is_read(self):
        """Only the assigned changes or their navigation pages prove coverage of the focused question."""
        with tempfile.TemporaryDirectory() as temp:
            private = Path(temp)
            pages = list(text_delivery.page_files(private, b"previous findings", 4096))
            reading = {**text_delivery.required_reads(pages, changes=True), "focused": True}
            name, data = pages[0]
            role_tools.record_delivery(private, reading, name, data.decode())
            for entry in ("changed-paths.txt", "full.diff", "delta-paths.txt"):
                role_tools.record_delivery(private, reading, entry, "content")
                self.assertFalse(role_tools.reading_delivered(private, reading))
            role_tools.record_delivery(private, reading, "delta.diff", "content")
            self.assertTrue(role_tools.reading_delivered(private, reading))

    def test_overlap_and_fix_patch_slices_earn_independent_receipts_in_either_order(self):
        """One patch must never satisfy or suppress the other, including when Git emits non-UTF-8 text."""
        for first in ("delta.diff", "base-overlap.diff"):
            with self.subTest(first=first), tempfile.TemporaryDirectory() as temp:
                private = Path(temp)
                package = private / "evidence"
                package.mkdir()
                pages = list(text_delivery.page_files(package, b"findings", 4096))
                reading = dict(text_delivery.required_reads(pages, changes=True), focused=True, base_overlap=True)
                scope = dict(role="reviewer", root=str(private / "repo"), paths=[str(package)],
                             failed=str(private / "failed"), protected=[], evidence_protected=[],
                             assignment={"required_reads": reading})
                name, data = pages[0]
                (package / name).write_bytes(data)
                (package / "delta-paths.txt").write_text("M\tx\n")
                header = b"diff --git a/x b/x\n@@ -1 +1 @@\n-old\n"
                (package / "delta.diff").write_bytes(header + b"+fix\n")
                (package / "base-overlap.diff").write_bytes(header + b"+caf\xe9 and \\xe9\n")
                (package / "full.diff").write_bytes(header + b"+whole \xe9\n")

                def inspect(entry, **options):
                    reply, = self.serve(scope, [("inspect_path", dict(entry=str(package / entry), **options))])
                    self.assertFalse(reply.get("isError"))
                    return reply["content"][0]["text"]

                inspect(name)
                inspect("delta-paths.txt")
                second = "delta.diff" if first == "base-overlap.diff" else "base-overlap.diff"
                # The reference patch must stay readable without counting as assigned reading.
                self.assertIn(r"+whole \xe9", inspect("full.diff"))
                shown = {first: inspect(first, start=4, limit=1)}
                self.assertIn("[more at line 3]", inspect(second, limit=2))
                self.assertFalse(role_tools.reading_delivered(private, reading))
                shown[second] = inspect(second, start=4, limit=1)
                self.assertIn("+fix", shown["delta.diff"])
                self.assertIn(r"+caf\xe9 and \\xe9", shown["base-overlap.diff"])
                self.assertTrue(role_tools.reading_delivered(private, reading))
                self.assertFalse((private / "damaged-evidence").exists())

    def test_missing_workflow_page_points_to_grant_without_credit_or_denial(self):
        """Omitting the round directory must allow a retry, and only the real page earns credit."""
        for inside in (False, True):
            with self.subTest(inside=inside), tempfile.TemporaryDirectory() as temp:
                root = Path(temp) / "repo"
                root.mkdir()
                state = (root if inside else Path(temp)) / "workflow"
                current = state / "families/project/review-inputs/task/round"
                current.mkdir(parents=True)
                pages = list(text_delivery.page_files(current, b"required reading", 4096))
                name, data = pages[0]
                (current / name).write_bytes(data)
                reading = text_delivery.required_reads(pages)
                route = {"assignment": {"review_head": "a" * 40, "required_reads": reading}}
                with patch.object(workflow_state, "WORKFLOW_STATE", state):
                    server, failed = role_tools.server(route, "reviewer", Path(temp), root, [current])
                scope = json.loads(Path(server["args"][-1]).read_bytes())
                entries = (current.parent / name, current.parent.parent / "missing", current / "typo",
                           Path(os.path.relpath(current.parent, root)) / "unused/.." / name)
                replies = self.serve(scope, [("inspect_path", {"entry": str(entry)}) for entry in entries])
                for reply in replies:
                    self.assertFalse(reply.get("isError"))
                    self.assertIn(str(current), reply["content"][0]["text"])
                    self.assertNotIn("required reading", reply["content"][0]["text"])
                self.assertFalse(failed.exists())
                self.assertFalse(role_tools.reading_delivered(failed.parent, reading))
                self.assertEqual(role_tools.read_diagnostics(failed.parent), [])

                page, = self.serve(scope, [("inspect_path", {"entry": str(current / name)})])
                self.assertEqual(page["content"][0]["text"].encode(), data)
                self.assertTrue(role_tools.reading_delivered(failed.parent, reading))
                self.assertFalse(failed.exists())

    def test_missing_page_hint_needs_only_search_permission_on_ancestors(self):
        """A searchable but unlistable parent, as in a shared home, must still yield the retry hint."""
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp) / "repo"
            root.mkdir()
            state = Path(temp) / "workflow"
            current = state / "families/project/review-inputs/task/round"
            current.mkdir(parents=True)
            route = {"assignment": {"review_head": "a" * 40}}
            with patch.object(workflow_state, "WORKFLOW_STATE", state):
                server, failed = role_tools.server(route, "reviewer", Path(temp), root, [current])
            scope = json.loads(Path(server["args"][-1]).read_bytes())
            locked = state / "families"
            locked.chmod(0o311)
            try:
                reply, = self.serve(scope, [("inspect_path", {"entry": str(current.parent / "page-000001.txt")})])
            finally:
                locked.chmod(0o700)
            self.assertFalse(reply.get("isError"))
            self.assertIn(str(current), reply["content"][0]["text"])
            self.assertFalse(failed.exists())

    def test_protected_workflow_reads_give_no_evidence_or_private_data(self):
        """Refused reads can leave the run intact only if they reveal nothing about other grants."""
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp) / "repo"
            root.mkdir()
            state = Path(temp) / "workflow"
            family = state / "review-inputs/task"
            current, prior = family / "current", family / "prior"
            current.mkdir(parents=True)
            prior.mkdir()
            name = "page-000001.txt"
            (prior / name).write_text("other review")
            (family / name).write_text("private file")
            (family / "dangling").symlink_to(family / "absent")
            with patch.object(workflow_state, "WORKFLOW_STATE", state), \
                    patch.dict(os.environ, CODEX_AUTH_PATH=str(family / "login")):
                route = {"assignment": {"review_head": "a" * 40}}
                server, failed = role_tools.server(route, "reviewer", Path(temp), root, [current])
            scope = json.loads(Path(server["args"][-1]).read_bytes())
            entries = (prior / name, prior / "missing", prior, family / name, family / "dangling",
                       family / "login", family / ".git", family / ".agent-box.json")
            calls = [("inspect_path", {"entry": str(entry)}) for entry in entries]
            calls.append(("history", {"entry": str(family / "absent")}))
            calls.append(("inspect_path", {"entry": str(family / "absent")}))
            *denials, history, hint = self.serve(scope, calls)
            for entry, reply in zip(entries, denials, strict=True):
                with self.subTest(entry=entry):
                    self.assertFalse(reply.get("isError"))
                    self.assertEqual(reply["content"][0]["text"], "File operation is outside the assigned scope")
            self.assertFalse(history.get("isError"))
            self.assertFalse(hint.get("isError"))
            self.assertFalse(failed.exists())
            self.assertEqual([row["path"] for row in role_tools.read_diagnostics(failed.parent)],
                             ["protected path"] * (len(entries) + 1))

    def test_history_distinguishes_private_refusals_from_ordinary_outside_reads(self):
        """An absolute selector must not leak the private path in its diagnostic."""
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp) / "repo"
            root.mkdir()
            failed = root.parent / "failed"
            denied, hint = self.calls(root, failed, "reviewer", [
                ("history", {"entry": str(root / ".git/config")}),
                ("history", {"entry": str(root.parent / "other")})], review_head="a" * 40)
            self.assertFalse(denied.get("isError"))
            self.assertFalse(hint.get("isError"))
            self.assertFalse(failed.exists())
            self.assertEqual([row["path"] for row in role_tools.read_diagnostics(failed.parent)],
                             ["protected path", "outside the checkout"])

    def test_private_locations_deny_in_every_spelling(self):
        """A probe of credentials or a sibling's Git metadata must deny even when spelled to look ordinary."""
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp) / "repo"
            (root / ".agent-box/worktrees/8-child").mkdir(parents=True)
            secret = Path(temp) / "launch-private"
            for target in (Path("//" + str(secret).lstrip("/")) / "settings.json", secret / "settings.json"):
                with self.subTest(target=str(target)), self.assertRaisesRegex(role_tools.ScopeRejection, "outside"):
                    try:
                        role_tools.outside_path(root, target, (str(secret),), None)
                    except role_tools.ScopeRejection as exc:
                        self.assertEqual(exc.path, "protected path")
                        raise
            with self.assertRaises(role_tools.ScopeRejection) as caught:
                role_tools.file_tool(root, [], "inspect_path", {"path": ".agent-box/worktrees/8-child/.git"})
            self.assertEqual(caught.exception.path, "protected path")
            self.assertEqual(role_tools.file_tool(root, [], "inspect_path", {"path": ".agent-box/worktrees/8-child/a.txt"}),
                             role_tools.OTHER_WORKTREE_HINT)

    def test_edit_replaces_only_the_exact_fragment_and_records_the_granted_path(self):
        """A small edit must keep the surrounding bytes and mode and leave a matching write receipt."""
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp) / "repo"
            root.mkdir()
            path = root / "run"
            path.write_bytes("café\r\nold\r\nline\nold\rend".encode())
            path.chmod(0o751)
            failed = root.parent / "failed"
            args = dict(entry="dir/../run", old="old\r\nline", new="it's €\r\nnew")
            reply, = self.calls(root, failed, "worker", [("edit_file", args)], writes=["run"])
            self.assertFalse(reply.get("isError"))
            self.assertEqual(path.read_bytes(), "café\r\nit's €\r\nnew\nold\rend".encode())
            self.assertEqual(path.stat().st_mode & 0o777, 0o751)
            key = role_tools.file_write_key(root, "edit_file", {"entry": "run"})
            self.assertEqual(role_tools.worker_attempts(failed.parent), {"edit_file": {key}})
            self.assertFalse(failed.exists())

    def test_missing_ambiguous_or_invalid_edits_do_not_write_or_claim_a_write(self):
        """Workers can retry with exact context, including when two matches overlap."""
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp) / "repo"
            root.mkdir()
            path = root / "file"
            path.write_bytes(b"aaa\r\nsame\nsame")
            original = path.stat()
            failed = root.parent / "failed"
            for old, new, hint in (("absent", "x", "reread"), ("aaa\n", "x", "reread"),
                                   ("same", "x", "context"), ("aa", "", "context"),
                                   ("", "x", "non-empty"), (1, "x", "string"), ("aaa", None, "string")):
                with self.subTest(old=old, new=new):
                    args = dict(entry="file", old=old, new=new)
                    reply, = self.calls(root, failed, "worker", [("edit_file", args)], writes=["."])
                    self.assertIn(hint, reply["content"][0]["text"].lower())
                    self.assertTrue(os.path.samestat(original, path.stat()))
                    self.assertEqual(path.read_bytes(), b"aaa\r\nsame\nsame")
            self.calls(root, failed, "worker", [
                ("edit_file", dict(entry="missing/file", old="x", new="y"))], writes=["."])
            self.assertFalse((root / "missing").exists())
            self.assertFalse(failed.exists())
            self.assertEqual(role_tools.worker_attempts(failed.parent), {})
            self.calls(root, failed, "worker", [
                ("edit_file", dict(entry="file", old="same\n", new=""))], writes=["file"])
            self.assertEqual(path.read_bytes(), b"aaa\r\nsame")

    def test_edit_requires_the_entire_source_to_be_utf8(self):
        """A matching prefix cannot authorize a partial rewrite of undecodable content."""
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp) / "repo"
            root.mkdir()
            path = root / "file"
            path.write_bytes(b"original\xff")
            failed = root.parent / "failed"
            reply, = self.calls(root, failed, "worker", [
                ("edit_file", dict(entry="file", old="original", new="changed"))], writes=["file"])
            self.assertTrue(reply["isError"])
            diagnostic, = role_tools.read_diagnostics(failed.parent)
            self.assertEqual((diagnostic["tool"], diagnostic["code"]), ("edit_file", "source_encoding"))
            self.assertEqual(path.read_bytes(), b"original\xff")
            self.assertEqual(role_tools.worker_attempts(failed.parent), {})

    def test_empty_save_can_create_an_empty_file_but_cannot_erase_work(self):
        """An accidental empty body must leave existing content and permissions intact."""
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp) / "repo"
            root.mkdir()
            path = root / "existing"
            path.write_bytes(b"\n")
            original = path.stat()
            failed = root.parent / "failed"
            refused, created = self.calls(root, failed, "worker", [
                ("save_file", dict(entry="existing", text="", executable=True)),
                ("save_file", dict(entry="empty", text=""))], writes=["."])
            self.assertIn("edit_file", refused["content"][0]["text"])
            self.assertIn("remove_file", refused["content"][0]["text"])
            self.assertTrue(os.path.samestat(original, path.stat()))
            self.assertEqual(path.read_bytes(), b"\n")
            self.assertEqual(path.stat().st_mode, original.st_mode)
            self.assertFalse(created.get("isError"))
            self.assertEqual((root / "empty").read_bytes(), b"")
            self.assertFalse(failed.exists())
            key = role_tools.file_write_key(root, "save_file", {"entry": "empty"})
            self.assertEqual(role_tools.worker_attempts(failed.parent), {"save_file": {key}})

    def test_normalized_paths_obey_both_move_grants_and_private_exclusions(self):
        """A lexical shortcut can select an assigned file, never an unassigned destination."""
        with tempfile.TemporaryDirectory() as temp:
            root = repository(temp, remote=False)
            failed = Path(temp) / "failed"
            path = "ignored/../docs/file"
            results = self.calls(root, failed, "worker", [
                ("save_file", dict(entry=path, text="kept")),
                ("move_file", dict(entry=path, destination="docs/other/../moved")),
                ("inspect_path", dict(entry="docs/../docs/moved"))], writes=["docs/"])
            self.assertFalse(failed.exists())
            self.assertEqual(results[-1]["content"][0]["text"], "1\tkept")
            rejected = self.calls(root, failed, "worker", [
                ("move_file", dict(entry="docs/moved", destination="docs/../outside")),
                ("save_file", dict(entry="docs/../../outside", text="no")),
                ("edit_file", dict(entry="docs/../outside", old="kept", new="no")),
                ("inspect_path", dict(entry="docs/../.git/config", limit=0)),
                ("history", {})], writes=["docs/"])
            self.assertEqual([bool(reply.get("isError")) for reply in rejected], [True, True, True, False, True])
            self.assertTrue(failed.exists())
            self.assertEqual((root / "docs/moved").read_text(), "kept")
            self.assertFalse((root / "outside").exists())
            self.assertFalse((root.parent / "outside").exists())

    def test_unexpected_read_errors_are_not_mistakes(self):
        """Neither a broken Git executable nor a failed source read can look like an absent entry."""
        with tempfile.TemporaryDirectory() as temp:
            root = repository(temp, remote=False)
            failed = Path(temp) / "failed"
            with patch.object(role_tools, "git_reader", side_effect=FileNotFoundError), \
                    patch.object(role_tools, "file_tool", side_effect=OSError("private failure")):
                replies = self.calls(root, failed, "reviewer", [
                    ("history", {}), ("inspect_path", dict(entry="source"))])
            self.assertTrue(all(reply.get("isError") for reply in replies))
            self.assertTrue(failed.exists())
            self.assertNotIn("private failure", repr(replies))
            self.assertEqual(len(role_tools.read_diagnostics(failed.parent)), 2)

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
                        self.assertFalse(result.get("isError", False))
                        self.assertEqual(result["content"][0]["text"],
                                         expected or "File operation is outside the assigned scope")
                self.assertFalse(failed.exists())

            # History entries read the same recorded tree, including a directory listing.
            self.assertEqual(role_tools.history(root, {"entry": "src"}, review_head=head, protected=[str(private)],
                                                profiles=str(Path(temp) / "profiles")),
                             "1\tchanged.txt\n2\tdeleted.txt\n")


    def test_absolute_history_selector_cannot_downgrade_a_private_blob_to_a_hint(self):
        """A public filename can still identify the recorded bytes of a private login."""
        with tempfile.TemporaryDirectory() as temp:
            root = repository(temp, remote=False)
            login = root / "login"
            login.write_text("synthetic login")
            copy = root / "copy"
            copy.write_bytes(login.read_bytes())
            gw.git(root, "add", "login", "copy")
            gw.git(root, "commit", "-qm", "Record a private copy")
            head = gw.head_sha(root)
            copy.write_text("public replacement")
            for entry in (copy.name, str(copy), "/" + str(copy)):
                with self.subTest(entry=entry), self.assertRaises(role_tools.ScopeRejection) as refusal:
                    role_tools.history(root, {"entry": entry}, review_head=head, protected=[str(login)])
                self.assertEqual(refusal.exception.path, "protected path")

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
                     ("edit_file", {"entry": other, "old": "another", "new": "edited"}),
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
            initial = gw.head_sha(root)
            gw.git(root, "switch", "-c", "ab/7-task")
            (root / "task.txt").write_text("task\n")
            gw.git(root, "add", "task.txt")
            gw.git(root, "commit", "-m", "task commit")
            head = gw.head_sha(root)
            gw.git(root, "switch", "main")
            self.assertIn(head, role_tools.history(root, {"head": head[:12]}, sync_head=initial))
            gw.git(root, "branch", "-D", "ab/7-task")
            self.assertNotIn(head, role_tools.history(root, {}))
            self.assertIn(head, role_tools.history(root, {}, review_head=head))
            self.assertIn(head, role_tools.history(root, {}, sync_head=head))
            for pin in (dict(review_head=head), dict(sync_head=head)):
                for commit in ("HEAD", head[:12]):
                    self.assertIn("+task", role_tools.history(root, {"commit": commit}, **pin))
                self.assertIn(head, role_tools.history(root, {"base": initial[:12]}, **pin))
            self.assertIn(head, role_tools.history(root, {"base": initial, "head": "HEAD"}, sync_head=head))
            self.assertEqual(role_tools.history(root, {"entry": "unused/../task.txt"}, review_head=head), "1\ttask\n")
            failed = Path(temp) / "failed"
            denied, = self.calls(root, failed, "sync", [("history", {"commit": head})], pinned_head=initial)
            self.assertTrue(denied.get("isError"))
            self.assertTrue(failed.exists())

    def test_parent_traversal_distinguishes_hidden_worktrees_from_other_outside_reads(self):
        """The normalized target determines the hint, and neither refusal invalidates the run."""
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
                    self.assertFalse(result.get("isError"))
                    self.assertFalse(failure.exists())
                    expected = role_tools.OTHER_WORKTREE_HINT if hidden else "File operation is outside the assigned scope"
                    self.assertEqual(result["content"][0]["text"], expected)
                    if hidden:
                        # A history entry with the same spelling must not fail a managed review either.
                        self.assertEqual(role_tools.history(checkout, {"entry": entry}, review_head="0" * 40),
                                         role_tools.OTHER_WORKTREE_HINT)

    def test_worker_scope_notice_appends_once_and_updates_freehand_receipt(self):
        """Scoped workers without a hook receive the wrap-up notice once and keep a matching Freehand receipt."""
        import time
        from agent_box import freehand_result

        with tempfile.TemporaryDirectory() as temp:
            private = Path(temp) / "private"
            private.mkdir(mode=0o700)
            root = Path(temp) / "repo"
            root.mkdir()
            (root / "a.txt").write_text("hello\n")
            notice_state = private / "timeout-notice.json"
            sent = private / "timeout-notice.sent"
            now = time.monotonic()
            notice_state.write_text(json.dumps({
                "notice_at": now - 1, "deadline": now + 120, "sent_path": str(sent),
            }))
            failed = private / "tool-failed"
            worker_cfg = dict(role="worker", root=str(root), paths=[], failed=str(failed),
                              protected=[], evidence_protected=[], freehand=True,
                              timeout_notice=str(notice_state), assignment={"writes": ["a.txt"]})
            calls = [
                ("inspect_path", {"entry": "a.txt"}),
                ("save_file", {"entry": "a.txt", "text": "updated\n"}),
            ]
            replies = self.serve(worker_cfg, calls)
            self.assertIn("Time limit notice:", replies[0]["content"][0]["text"])
            self.assertNotIn("Time limit notice:", replies[1]["content"][0]["text"])
            self.assertTrue(sent.exists())

            receipts = (private / "freehand-replies").read_bytes()
            lines = receipts.splitlines()
            self.assertEqual(len(lines), 2)
            first_receipt = json.loads(lines[0])
            self.assertIn("Time limit notice:", first_receipt[1])
            self.assertIsNone(json.loads(lines[1])[1])
            self.assertTrue(freehand_result._confirmed(
                io.BytesIO(lines[0] + b"\n"), *calls[0], replies[0]["content"][0]["text"]))
            self.assertFalse(freehand_result._confirmed(
                io.BytesIO(lines[0] + b"\n"), *calls[0], "1\thello\n"))

            scout_sent = private / "scout-notice.sent"
            notice_state.write_text(json.dumps({
                "notice_at": now - 1, "deadline": now + 120, "sent_path": str(scout_sent),
            }))
            scout_cfg = dict(worker_cfg, role="scout")
            scout_reply, = self.serve(scout_cfg, [("inspect_path", {"entry": "a.txt"})])
            self.assertNotIn("Time limit notice:", scout_reply["content"][0]["text"])
            self.assertFalse(scout_sent.exists())
