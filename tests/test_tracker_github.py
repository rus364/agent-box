"""GitHub Projects read as the portable contract: lifecycle, relations, references and errors."""
import gzip
import io
import json
import os
import re
import threading
import unittest
from pathlib import Path
import urllib.error
from urllib.parse import parse_qs, urlsplit
from unittest.mock import patch

from agent_box.config import Config
from agent_box.repo_binding import Binding
from agent_box.tracker import cli, github_api as api
from agent_box.tracker.core import TrackerError, task_context
from agent_box.tracker.github import GitHubAdapter, repository_from_url
from github_fixtures import REPO, adapter, issue, project


class LifecycleReadTests(unittest.TestCase):
    def state(self, raw, **options):
        tracker, _ = adapter([raw], **options)
        task = tracker.get(str(raw["number"]))
        return task.state, task.state_reason

    def test_closed_issue_is_done_whatever_its_column_says(self):
        """GitHub keeps issue state and Status apart; closing is what finishes work."""
        self.assertEqual(self.state(issue(1, status="Ready", state="CLOSED", reason="COMPLETED")), ("Done", None))
        self.assertEqual(self.state(issue(1, state="CLOSED", reason="NOT_PLANNED")),
                         ("Done", "closed as not planned"))
        self.assertEqual(self.state(issue(1, state="CLOSED", reason="DUPLICATE", duplicate_of=9)),
                         ("Done", "closed as a duplicate of 9"))

    def test_reopened_issue_left_in_done_is_unknown_not_done(self):
        """Reopening leaves the card in Done; reading it as Done would unblock dependants of open work."""
        state, reason = self.state(issue(1, status="Done"))
        self.assertEqual(state, "Unknown")
        self.assertIn("open but its Status is Done", reason)

    def test_open_issue_reads_its_status_option_ignoring_case(self):
        board = project(status=("backlog", "Ready", "IN PROGRESS", "In review", "Done"))
        self.assertEqual(self.state(issue(1, status="IN PROGRESS"), projects={2: board}), ("In progress", None))

    def test_unmapped_missing_or_absent_status_names_the_reason(self):
        board = project(status=("Todo", "Backlog", "Ready", "In progress", "In review", "Done"))
        self.assertEqual(self.state(issue(1, status="Todo"), projects={2: board}),
                         ("Unknown", "Status 'Todo' maps to no lifecycle state"))
        self.assertEqual(self.state(issue(1, on=[2])), ("Unknown", "issue has no Status on the project"))
        self.assertEqual(self.state(issue(1)), ("Unknown", "issue is not on the project"))

    def test_board_without_every_state_cannot_be_written_but_still_reads(self):
        board = project(status=("Todo", "In Progress", "Done"))
        tracker, _ = adapter([issue(1, status="Todo")], projects={2: board})
        report = tracker.lifecycle_report()
        self.assertEqual(report[0]["problems"], ["no Status option for Backlog, Ready, In review"])
        self.assertEqual(tracker.get("1").state, "Unknown")
        with self.assertRaises(TrackerError) as raised:
            tracker.board("octo/2")
        self.assertEqual(raised.exception.category, "configuration")


class TaskShapeTests(unittest.TestCase):
    def test_relations_use_numbers_here_and_full_references_elsewhere(self):
        """A number is the canonical ID only inside this repository; elsewhere it names another issue."""
        tracker, _ = adapter([issue(5, status="Ready", parent=1, children=[6, ("other/lib", 6)],
                                    blocked_by=[("other/lib", 2)], related=[7])])
        task = tracker.get("5")
        self.assertEqual((task.id, task.number, task.project), ("5", 5, "octo/2"))
        self.assertEqual((task.parent, task.children, task.blockers, task.related),
                         ("1", ["6", "other/lib#6"], ["other/lib#2"], ["7"]))

    def test_context_finds_the_duplicate_original_and_every_issue_it_blocks(self):
        """A closed duplicate can carry no ordinary task links; retain the original's decision."""
        tracker, client = adapter([issue(1, state="CLOSED", reason="DUPLICATE", duplicate_of=("other/lib", 4),
                                         blocking=[3, 2]), issue(2), issue(3),
                                   issue(4, repo="other/lib", body="Keep black ink.")], list_page=1)
        root = tracker.get("1")
        self.assertNotIn("ContextLinks", [name for name, _ in client.operations])
        original, first, second = task_context(root, tracker, 1)["tasks"]
        self.assertEqual((original["id"], original["relations"], original["description"]),
                         ("other/lib#4", ["duplicate"], "Keep black ink."))
        self.assertEqual([(row["id"], row["relations"]) for row in (first, second)],
                         [("2", ["blocks"]), ("3", ["blocks"])])
        self.assertIn("IssueBlocking", [name for name, _ in client.operations])

    def test_unreadable_blocking_continuation_cannot_look_like_a_complete_graph(self):
        """A lost page can hide the very dependency the coordinator needs to inspect."""
        tracker, client = adapter([issue(1, parent=4, blocking=[2, 3]), issue(2), issue(3), issue(4)], list_page=1)
        root = tracker.get("1")
        with patch.object(client, "op_IssueBlocking", create=True, return_value={"node": None}):
            context = task_context(root, tracker, 1)
        self.assertEqual([row["id"] for row in context["tasks"]], ["4", "2"])
        self.assertIsNone(context["total"])
        self.assertEqual(context["known_total"], 2)
        self.assertIn("incomplete blocking", context["discovery_errors"][0]["error"])

    def test_public_context_keeps_earlier_blockers_and_independent_edges_after_a_failed_page(self):
        """A failure after page one cannot erase a known blocker or prevent other relation kinds from loading."""
        tracker, client = adapter([issue(1, status="Ready", blocked_by=[2, 3], related=[4], title="New design"),
                                   issue(2), issue(3), issue(4)], list_page=1)
        with patch.object(cli, "context", return_value=(tracker, tracker.binding, None)), patch.object(
                client, "op_IssueBlockedBy", create=True, return_value={"node": None}):
            for ref in ("#1", "1", "New design", "https://github.com/" + REPO + "/issues/1"):
                result = cli.dispatch(cli.parser().parse_args(["get", ref, "--context", "--no-comments"]))
                rows = result["context"]
                self.assertEqual(result["title"], "New design")
                self.assertEqual([row["id"] for row in rows["tasks"]], ["2", "4"])
                self.assertEqual((rows["total"], rows["known_total"]), (None, 2))
                self.assertEqual(rows["discovery_errors"][0]["source"], "blockedBy")
            with self.assertRaisesRegex(TrackerError, "incomplete blockedBy"):
                cli.dispatch(cli.parser().parse_args(["get", "#1"]))

    def test_scoped_context_stops_after_finding_the_bound_card(self):
        """Later projects cannot invalidate membership, while a failed search before the match cannot prove it."""
        tracker, client = adapter([issue(1, on=[2, 9], status="Ready", parent=2), issue(2),
                                   issue(3, on=[9, 2], status="Ready")],
                                  projects={2: project(), 9: project(number=9)}, list_page=1)
        fetch = client.graphql

        def lose_continuation(query, variables, **options):
            if "projectItems(" in query and variables.get("after"):
                raise TrackerError("unavailable next project page", "transport", True)
            return fetch(query, variables, **options)

        with patch.object(client, "graphql", side_effect=lose_continuation), patch.object(
                cli, "context", return_value=(tracker, tracker.binding, None)):
            for ref in ("#1", "https://github.com/" + REPO + "/issues/1"):
                root = cli.dispatch(cli.parser().parse_args(["get", ref, "--context", "--no-comments"]))
                self.assertEqual((root["state"], root["context"]["tasks"][0]["id"]), ("Ready", "2"))
            with self.assertRaisesRegex(TrackerError, "unavailable next project page"):
                cli.dispatch(cli.parser().parse_args(["get", "#3", "--context"]))

    def test_linked_duplicate_names_its_original_without_hydrating_a_second_hop(self):
        """The original is closure provenance even when only the direct neighbor's body should be fetched."""
        tracker, client = adapter([issue(1, related=[2]), issue(2, state="CLOSED", reason="DUPLICATE",
                                                                 duplicate_of=("other/lib", 3), body="Previous design.")])
        with patch.object(cli, "context", return_value=(tracker, tracker.binding, None)):
            root = cli.dispatch(cli.parser().parse_args(["get", "1", "--context", "--no-comments"]))
        row, = root["context"]["tasks"]
        self.assertEqual((row["state"], row["state_reason"], row["description"]),
                         ("Done", "closed as a duplicate of other/lib#3", "Previous design."))
        self.assertFalse(any(variables.get("number") == 3 for _, variables in client.operations))

    def test_missing_duplicate_reference_is_visible_for_root_and_neighbor(self):
        """GitHub can report duplicate closure without returning the original issue reference."""
        tracker, _ = adapter([issue(1, related=[2]), issue(2, state="CLOSED", reason="DUPLICATE", body="Decision")])
        with patch.object(cli, "context", return_value=(tracker, tracker.binding, None)):
            first = cli.dispatch(cli.parser().parse_args(["get", "1", "--context", "--no-comments"]))
            second = cli.dispatch(cli.parser().parse_args(["get", "2", "--context", "--no-comments"]))
        row, = first["context"]["tasks"]
        self.assertEqual((row["state"], row["description"]), ("Done", "Decision"))
        self.assertIn("no original", row["state_reason"])
        self.assertIsNone(second["context"]["total"])
        self.assertIn("no original", second["context"]["discovery_errors"][0]["error"])

    def test_repeated_blocker_on_a_later_page_cannot_prove_a_complete_connection(self):
        """A changing paged list can agree with its count while returning the same issue twice."""
        tracker, client = adapter([issue(1, blocked_by=[2, 3]), issue(2), issue(3)], list_page=1)
        repeated = client.connection([client.ref(2), client.ref(2)], after="1")
        with patch.object(client, "op_IssueBlockedBy", create=True, return_value={"node": {"blockedBy": repeated}}):
            graph = task_context(tracker.context_root("1"), tracker, 1)
        self.assertEqual((graph["known_total"], graph["total"], graph["tasks"][0]["id"]), (1, None, "2"))
        self.assertIn("repeated", graph["discovery_errors"][0]["error"])

    def test_terminal_page_count_mismatch_preserves_visible_links_and_marks_discovery_incomplete(self):
        """The last page can contradict the provider's own count after pagination or access changes."""
        tracker, client = adapter([issue(1, blocked_by=[2, 3]), issue(2), issue(3)], list_page=1)
        response = client.op_ContextLinks(*REPO.split("/"), 1)
        response["repository"]["issue"]["blockedBy"]["pageInfo"]["hasNextPage"] = False
        with patch.object(client, "op_ContextLinks", return_value=response), patch.object(
                cli, "context", return_value=(tracker, tracker.binding, None)):
            root = cli.dispatch(cli.parser().parse_args(["get", "1", "--context", "--no-comments"]))
        graph = root["context"]
        self.assertEqual((graph["known_total"], graph["total"], graph["tasks"][0]["id"]), (1, None, "2"))
        self.assertIn("blockedBy", graph["discovery_errors"][0]["error"])

    def test_unreadable_duplicate_original_preserves_the_closed_neighbor(self):
        """An unavailable original cannot erase the direct source or its independently known closure."""
        tracker, client = adapter([issue(1, state="CLOSED", reason="DUPLICATE", body="Previous design.")])
        with patch.object(client, "op_ContextOriginal", side_effect=TrackerError("reference unavailable")):
            neighbor = tracker.context_neighbor("1")
        self.assertEqual((neighbor.state, neighbor.description), ("Done", "Previous design."))
        self.assertIn("reference unavailable", neighbor.state_reason)

    def test_root_duplicate_survives_an_unavailable_github_connections_query(self):
        """The original decision is independently readable when the list-valued fields are forbidden."""
        tracker, client = adapter([issue(1, state="CLOSED", reason="DUPLICATE", duplicate_of=2),
                                   issue(2, body="Keep black ink.")])
        with patch.object(cli, "context", return_value=(tracker, tracker.binding, None)), patch.object(
                client, "op_ContextLinks", side_effect=TrackerError("connections unavailable")):
            root = cli.dispatch(cli.parser().parse_args(["get", "1", "--context", "--no-comments"]))
        row, = root["context"]["tasks"]
        self.assertEqual((row["id"], row["relations"], row["description"]), ("2", ["duplicate"], "Keep black ink."))
        self.assertEqual(root["context"]["known_total"], 1)
        self.assertIsNone(root["context"]["total"])

    def test_context_keeps_neighbor_description_when_its_second_hop_is_unavailable(self):
        """A direct blocker remains readable even if its own relations cannot be paged."""
        tracker, client = adapter([issue(1, blocked_by=[2]), issue(2, body="Use blue.", status="Ready",
                                                                   related=[3, 4])], list_page=1)
        root = tracker.get("1")
        with patch.object(client, "op_IssueRelatesTo", create=True, return_value={"node": None}) as second_hop:
            row, = task_context(root, tracker, 1)["tasks"]
            self.assertEqual((row.get("description"), row.get("state")), ("Use blue.", "Ready"))
            second_hop.assert_not_called()

    def test_context_preserves_github_evidence_when_the_board_lookup_fails(self):
        """Project metadata can disappear while the linked issue and its references stay readable."""
        tracker, _ = adapter([issue(1, status="Ready", body="docs/safety.md#Labels")])
        with patch.object(tracker, "lifecycle", side_effect=TrackerError("status service unavailable")):
            task = tracker.context_neighbor("1")
            self.assertEqual((task.project, task.state, task.description), ("octo/2", "Unknown", "docs/safety.md#Labels"))
            self.assertIn("status service unavailable", task.state_reason)
            with self.assertRaises(TrackerError):
                tracker.get("1")

    def test_initial_project_items_failure_preserves_the_issue_and_native_closure(self):
        """A failed project field must never discard the successful issue read or reopen a closed issue."""
        tracker, client = adapter([issue(1, status="Ready", body="docs/spec.md#decision"), issue(2, state="CLOSED",
                                    reason="NOT_PLANNED", body="Superseded plan")])
        fetch = client.graphql

        def board_unavailable(query, variables, **options):
            if "projectItems(" in query:
                raise api.APIError(200, "project items unavailable", kind="FORBIDDEN")
            return fetch(query, variables, **options)

        with patch.object(client, "graphql", side_effect=board_unavailable):
            current = tracker.context_neighbor("1")
            self.assertEqual((current.state, current.description), ("Unknown", "docs/spec.md#decision"))
            closed = tracker.context_neighbor("2")
            self.assertEqual((closed.state, closed.description), ("Done", "Superseded plan"))
            self.assertIn("closed as not planned", closed.state_reason)
            for task in (current, closed):
                self.assertIn("project items unavailable", task.state_reason)
                self.assertTrue(task.url.endswith("/" + task.id))

    def test_other_repository_issue_is_readable_but_outside_the_binding(self):
        tracker, _ = adapter([issue(2, repo="other/lib", status="Ready")])
        task = tracker.get("other/lib#2")
        self.assertEqual((task.id, task.project, task.state), ("other/lib#2", "", "Ready"))

    def test_priority_comes_from_named_options_and_p_scale_reads_unset(self):
        """P0-P2 mean different things on different boards; only the agreed names carry a value."""
        tracker, _ = adapter([issue(1, status="Ready", priority="Urgent"), issue(2, status="Ready", priority="Low"),
                              issue(3, status="Ready")])
        self.assertEqual([tracker.get(n).priority for n in ("1", "2", "3")], [4, 1, 0])
        legacy, _ = adapter([issue(1, status="Ready", priority="P0")], projects={2: project(priority=("P0", "P1"))})
        self.assertEqual(legacy.get("1").priority, 0)

    def test_revision_moves_with_the_issue_and_with_its_card(self):
        """A Status change does not touch the issue's own timestamp, so the card's must count too."""
        first, _ = adapter([issue(1, status="Ready")])
        moved, _ = adapter([issue(1, status="Ready", item_updated="2026-02-02T00:00:00Z")])
        self.assertNotEqual(first.get("1").revision, moved.get("1").revision)

    def test_long_lists_are_read_to_their_end(self):
        """A list read in part would make a blocker, a child or the bound card silently vanish."""
        tracker, client = adapter([issue(1, status="Ready", priority="High", blocked_by=[2, 3, 4], children=[5, 6, 7],
                                         labels=["a", "b", "c"], on=[9, 2])],
                                  projects={2: project(), 9: project(number=9)}, list_page=2)
        task = tracker.get("1")
        self.assertEqual((task.blockers, task.children, task.labels), (["2", "3", "4"], ["5", "6", "7"], ["a", "b", "c"]))
        self.assertEqual((task.state, task.priority), ("Ready", 3))
        self.assertIn("IssueBlockedBy", [operation for operation, _ in client.operations])


class ReferenceTests(unittest.TestCase):
    def setUp(self):
        self.tracker, _ = adapter([issue(7, status="Ready", title="Seven"), issue(8, title="Off board"),
                                   issue(9, status="Ready", title="Twin"), issue(10, status="Backlog", title="Twin"),
                                   issue(3, repo="other/lib", status="Ready")])

    def resolve(self, reference, **options):
        return self.tracker.resolve(reference, "octo/2", **options)

    def test_number_hash_url_and_title_name_the_same_issue(self):
        for reference in ("7", "#7", "https://github.com/octo/app/issues/7", "Seven"):
            with self.subTest(reference=reference):
                self.assertEqual(self.resolve(reference).id, "7")

    def test_bare_number_is_never_ambiguous_with_a_canonical_id(self):
        """IDs are the visible numbers, so tracker get needs no #N to disambiguate."""
        self.assertEqual(self.resolve("7", canonical=True).id, "7")

    def test_canonical_id_of_an_issue_off_the_board_still_reads(self):
        """A blocker off the board is returned as ID 8; tracker get 8 must then read it."""
        self.assertEqual(self.resolve("8", canonical=True).project, "")
        with self.assertRaises(TrackerError):
            self.resolve("#8", canonical=True)

    def test_managed_sync_can_follow_a_blocker_url_in_another_repository(self):
        """An unrelated issue in the same foreign repository still needs its own link."""
        tracker, client = adapter([issue(7, status="Ready", blocked_by=[("Other/Lib", 3)]),
                                   issue(3, repo="Other/Lib"), issue(4, repo="other/lib")])
        # GitHub accepts either spelling and responds with the canonical repository.
        client.issues["other/lib", 3] = client.issues["Other/Lib", 3]
        with (patch.object(cli, "context", return_value=(tracker, tracker.binding, None)),
              patch.dict(os.environ, AGENT_BOX_SYNC_SOURCE="7", AGENT_BOX_SYNC_PARENT="7")):
            base = "https://github.com/other/lib/issues/"
            self.assertEqual(cli.dispatch(cli.parser().parse_args(["get", base + "3", "--no-comments"]))["id"],
                             "Other/Lib#3")
            with self.assertRaisesRegex(TrackerError, "exact canonical"):
                cli.dispatch(cli.parser().parse_args(["get", "other/lib#3", "--canonical-id"]))
            with self.assertRaisesRegex(TrackerError, "read scope"):
                cli.dispatch(cli.parser().parse_args(["get", base + "4", "--no-comments"]))

    def test_other_repository_reads_by_canonical_id_but_not_by_url(self):
        self.assertEqual(self.resolve("other/lib#3").id, "other/lib#3")
        with self.assertRaisesRegex(TrackerError, "outside the selected project scope"):
            self.resolve("https://github.com/other/lib/issues/3")

    def test_issue_off_the_board_or_unknown_is_not_found(self):
        for reference in ("8", "#404"):
            with self.subTest(reference=reference), self.assertRaises(TrackerError) as raised:
                self.resolve(reference)
            self.assertEqual(raised.exception.category, "not-found")

    def test_duplicate_title_and_foreign_host_are_refused(self):
        with self.assertRaisesRegex(TrackerError, "Ambiguous") as error:
            self.resolve("Twin")
        self.assertCountEqual(error.exception.ids, ["9", "10"])
        with self.assertRaisesRegex(TrackerError, "issue URL from github.com"):
            self.resolve("https://example.com/octo/app/issues/7")

    def test_projects_are_named_by_owner_and_number_or_url(self):
        for reference in ("octo/2", "https://github.com/users/octo/projects/2/views/1", "https://github.com/orgs/octo/projects/2"):
            with self.subTest(reference=reference):
                self.assertEqual(self.tracker.project(reference)["id"], "octo/2")
        with self.assertRaisesRegex(TrackerError, "owner/number"):
            self.tracker.project("2")


class SearchTests(unittest.TestCase):
    def test_search_returns_this_repositorys_issues_only(self):
        """Drafts and pull requests are not tasks; other repositories' issues are not ours to pick up."""
        tracker, _ = adapter([issue(1, status="Ready", body="mentions widget"), issue(2, status="Ready"),
                              issue(3, repo="other/lib", status="Ready", title="widget")], drafts=2, pulls=1)
        self.assertEqual([t.id for t in tracker.search("octo/2")], ["1", "2"])
        self.assertEqual([t.id for t in tracker.search("octo/2", "WIDGET")], ["1"])

    def test_open_only_drops_closed_issues_on_the_server_and_every_page_is_read(self):
        issues = [issue(n, status="Ready") for n in range(1, 8)] + [issue(8, status="Done", state="CLOSED")]
        tracker, client = adapter(issues, page=3)
        self.assertEqual(len(tracker.search("octo/2", open_only=True)), 7)
        self.assertEqual(len(tracker.search("octo/2")), 8)
        self.assertEqual([v["query"] for op, v in client.operations if op == "Items"][0], "is:open")

    def test_selected_project_supplies_the_columns_bound_or_not(self):
        """Searching another board must read that board's Status and Priority, not the bound one's."""
        issues = [issue(1, status="Ready", priority="High", on=[9])]
        boards = {2: project(), 9: project(number=9)}
        for bound in (None, "octo/2"):
            tracker, _ = adapter(issues, bound=bound, projects=boards)
            with self.subTest(bound=bound):
                found = tracker.search("octo/9")
                self.assertEqual([(t.project, t.state, t.priority) for t in found], [("octo/9", "Ready", 3)])

    def test_recursive_scope_is_refused(self):
        """GitHub projects have no children; quietly ignoring the flag would misreport the scope."""
        tracker, _ = adapter([])
        with self.assertRaisesRegex(TrackerError, "no subprojects"):
            tracker.search("octo/2", recursive=True)
        with self.assertRaisesRegex(TrackerError, "no subprojects"):
            GitHubAdapter("https://api.github.com", "t", Binding("github", "https://api.github.com", "octo/2", True))

    def test_history_search_scans_rest_pages_skips_prs_and_preserves_board_order(self):
        """Non-empty history searches use REST with creation order, skip PRs/off-board items and keep board order."""
        # Deliberately put board order [5, 2, 4] different from REST creation order [1, 2, 3, 4, 5].
        issues = [
            issue(5, status="Ready", title="Alpha WIDGET"),
            issue(2, status="Done", state="CLOSED", body="mentions widget in body"),
            issue(4, status="In progress", title="Widget four", body=None),
            issue(1, status="Backlog", title="Unrelated"),
            issue(3, title="Widget off board"),
            issue(6, repo="other/lib", status="Ready", title="Widget foreign"),
        ]
        tracker, client = adapter(issues, rest_pulls=[{"title": "Widget PR", "body": "widget"}])
        real_request = client.request
        injected_dup = False

        def paged_with_dup(method, url, body=None, *, write=False):
            nonlocal injected_dup
            rows = real_request(method, url, body=body, write=write)
            page_num = parse_qs(urlsplit(url).query)["page"][0]
            if not injected_dup and page_num == "2" and rows:
                injected_dup = True
                # Simulate a duplicate row across pages; deduplication by number must prevent double hits.
                return [{"number": 2, "node_id": f"N-{REPO}-2", "title": "Issue 2",
                         "body": "mentions widget in body"}, *rows]
            return rows

        with patch.object(api, "REST_ISSUES_PAGE_SIZE", 2), patch.object(client, "request", side_effect=paged_with_dup):
            found = tracker.search("octo/2", "WiDgEt")
        self.assertEqual([task.id for task in found], ["5", "2", "4"])
        self.assertEqual([task.state for task in found], ["Ready", "Done", "In progress"])
        self.assertEqual([task.description for task in found], ["", "mentions widget in body", ""])
        self.assertTrue(len(client.rest_requests) >= 3)
        for method, path, query in client.rest_requests:
            self.assertEqual((method, path), ("GET", "/repositories/101/issues"))
            self.assertEqual((query["state"], query["sort"], query["direction"]), ("all", "created", "asc"))
        ops = [name for name, _ in client.operations]
        self.assertNotIn("Items", ops)
        self.assertIn("RepositoryId", ops)
        self.assertIn("BoardIssueIds", ops)
        hydrated = [ids for name, vars in client.operations if name == "IssuesByIds" for ids in vars["ids"]]
        self.assertEqual(hydrated, [f"N-{REPO}-5", f"N-{REPO}-2", f"N-{REPO}-4"])

    def test_history_search_with_no_matches_makes_no_graphql_issue_read(self):
        """Board IDs load alongside REST, while zero REST or board matches must still skip IssuesByIds hydration."""
        tracker, client = adapter([issue(1, status="Ready", title="Alpha"), issue(2, title="Offboard needle")])
        self.assertEqual(tracker.search("octo/2", "missing-term"), [])
        self.assertIn("BoardIssueIds", [name for name, _ in client.operations])
        self.assertNotIn("IssuesByIds", [name for name, _ in client.operations])
        client.operations.clear()
        self.assertEqual(tracker.search("octo/2", "Offboard needle"), [])
        self.assertIn("BoardIssueIds", [name for name, _ in client.operations])
        self.assertNotIn("IssuesByIds", [name for name, _ in client.operations])

    def test_history_search_uses_rest_bodies_and_omits_body_from_hydration(self):
        """Hydration omits body to avoid re-downloading uncompressed GraphQL text; results keep exact REST bodies."""
        self.assertIsNone(re.search(r"\bbody\b", api.QUERIES["IssuesByIds"]))
        issues = [
            issue(1, status="Ready", title="GraphQL title one", body="Exact REST body\nwith newline"),
            issue(2, status="Done", state="CLOSED", title="Null body Needle", body=None),
        ]
        tracker, client = adapter(issues)
        real_request = client.request

        def rest_with_distinct_title(method, url, body=None, *, write=False):
            rows = real_request(method, url, body=body, write=write)
            for row in rows:
                if row["number"] == 1:
                    row["title"] = "Stale REST title"
                    row["body"] = "Exact REST body\nwith newline and needle"
            return rows

        with patch.object(client, "request", side_effect=rest_with_distinct_title):
            found = tracker.search("octo/2", "needle")
        self.assertEqual([(t.id, t.title, t.description) for t in found], [
            ("1", "GraphQL title one", "Exact REST body\nwith newline and needle"),
            ("2", "Null body Needle", ""),
        ])

    def test_history_search_reads_overflow_pages_when_last_planned_page_is_full(self):
        """Issues created after RepositoryId reports counts must not disappear when the last planned page is full."""
        issues = [issue(n, status="Ready", title=f"Needle {n}") for n in range(1, 8)]
        tracker, client = adapter(issues)

        def stale_count(owner, name):
            return {"repository": {"id": f"R-{owner}/{name}", "databaseId": client.repo_id,
                                   "nameWithOwner": f"{owner}/{name}",
                                   "issues": {"totalCount": 2}, "pullRequests": {"totalCount": 0}}}

        with patch.object(api, "REST_ISSUES_PAGE_SIZE", 2), \
                patch.object(client, "op_RepositoryId", side_effect=stale_count):
            found = tracker.search("octo/2", "Needle")
        self.assertEqual([t.number for t in found], [1, 2, 3, 4, 5, 6, 7])
        requested_pages = sorted(int(query["page"]) for _, _, query in client.rest_requests)
        self.assertEqual(requested_pages, [1, 2, 3, 4])

    def test_history_search_fails_with_original_error_and_cancels_queued_pages(self):
        """A failing page must fail the whole search with its APIError category and stop queued pages from running."""
        issues = [issue(n, status="Ready", title=f"Needle {n}") for n in range(1, 7)]
        tracker, client = adapter(issues)
        real_request = client.request
        real_board = client.op_BoardIssueIds
        failed = threading.Event()

        def hold_board(project, query, after):
            failed.wait(timeout=5)
            return real_board(project, query, after)

        def fail_first_page(method, url, body=None, *, write=False):
            page_num = parse_qs(urlsplit(url).query)["page"][0]
            if page_num == "1":
                failed.set()
                raise api.APIError(403, "API rate limit exceeded", rate_limited=True)
            return real_request(method, url, body=body, write=write)

        with patch.object(api, "REST_ISSUES_PAGE_SIZE", 1), \
                patch.object(api, "SEARCH_CONCURRENCY", 2), \
                patch.object(client, "op_BoardIssueIds", side_effect=hold_board), \
                patch.object(client, "request", side_effect=fail_first_page), \
                self.assertRaises(api.APIError) as raised:
            tracker.search("octo/2", "Needle")
        self.assertEqual((raised.exception.category, raised.exception.retryable), ("transport", True))
        self.assertLess(len(client.rest_requests), len(issues) - 1)
        self.assertNotIn("6", [q["page"] for _, _, q in client.rest_requests])

        # A non-retryable auth failure on a hydration batch must also keep its category and cancel queued batches.
        tracker2, client2 = adapter(issues)
        real_graphql = client2.graphql
        hydrated_batches = []
        batch_lock = threading.Lock()
        batch_failed = threading.Event()

        def fail_hydration(query, variables=None, **options):
            if "IssuesByIds" in query:
                ids = variables["ids"]
                with batch_lock:
                    first = not hydrated_batches
                    hydrated_batches.append(ids)
                if first:
                    batch_failed.set()
                    raise api.APIError(401, "Bad credentials")
                batch_failed.wait(timeout=5)
            return real_graphql(query, variables, **options)

        with patch.object(api, "NODES_BATCH_SIZE", 1), \
                patch.object(api, "SEARCH_CONCURRENCY", 2), \
                patch.object(client2, "graphql", side_effect=fail_hydration), \
                self.assertRaises(api.APIError) as auth_raised:
            tracker2.search("octo/2", "Needle")
        self.assertEqual((auth_raised.exception.category, auth_raised.exception.retryable), ("authentication", False))
        self.assertLess(len(hydrated_batches), len(issues))

    def test_history_search_keeps_order_and_deduplication_when_pages_finish_out_of_order(self):
        """Concurrent REST pages finishing out of order must still deduplicate in page order and keep board order."""
        # Board order [5, 1, 3, 4] differs from REST creation order [1, 2, 3, 4, 5].
        issues = [
            issue(5, status="Ready", title="Needle five", body="body 5"),
            issue(1, status="Ready", title="Needle one", body="body from page 1"),
            issue(3, status="Ready", title="Needle three", body="body 3"),
            issue(4, status="Ready", title="Needle four", body="body 4"),
            issue(2, status="Backlog", title="Other"),
        ]
        tracker, client = adapter(issues)
        real_request = client.request
        page3_done = threading.Event()
        page2_done = threading.Event()

        def reversed_pages(method, url, body=None, *, write=False):
            rows = real_request(method, url, body=body, write=write)
            page_num = parse_qs(urlsplit(url).query)["page"][0]
            if page_num == "3":
                page3_done.set()
                return rows
            if page_num == "2":
                page3_done.wait(timeout=5)
                dup = {"number": 1, "node_id": f"N-{REPO}-1", "title": "Needle one",
                       "body": "stale duplicate from page 2"}
                page2_done.set()
                return [dup, *rows]
            if page_num == "1":
                page2_done.wait(timeout=5)
            return rows

        with patch.object(api, "REST_ISSUES_PAGE_SIZE", 2), \
                patch.object(client, "request", side_effect=reversed_pages):
            found = tracker.search("octo/2", "Needle")
        self.assertEqual([(t.id, t.description) for t in found], [
            ("5", "body 5"),
            ("1", "body from page 1"),
            ("3", "body 3"),
            ("4", "body 4"),
        ])

    def test_history_search_handles_deleted_node_and_rejects_access_error(self):
        """A deleted node in nodes(ids) is skipped as absent, while an access error still fails the search."""
        tracker, client = adapter([issue(1, status="Ready", title="Needle one"),
                                   issue(2, status="Ready", title="Needle two")])
        original = client.graphql

        def deleted_second(query, variables=None, **options):
            if "IssuesByIds" in query:
                data = original(query, variables, **options)
                data["nodes"][1] = None
                if partial_error := options.get("partial_error"):
                    partial_error(api.APIError(200, "IssuesByIds: Could not resolve", kind="NOT_FOUND"))
                return data
            return original(query, variables, **options)

        with patch.object(client, "graphql", side_effect=deleted_second):
            self.assertEqual([t.id for t in tracker.search("octo/2", "Needle")], ["1"])

        def forbidden_node(query, variables=None, **options):
            if "IssuesByIds" in query:
                if partial_error := options.get("partial_error"):
                    partial_error(api.APIError(200, "IssuesByIds: Resource not accessible", kind="FORBIDDEN"))
                return {"nodes": [None, None]}
            return original(query, variables, **options)

        with patch.object(client, "graphql", side_effect=forbidden_node), \
                self.assertRaises(api.APIError) as raised:
            tracker.search("octo/2", "Needle")
        self.assertEqual(raised.exception.category, "authentication")

    def test_history_search_batches_nodes_on_an_enterprise_address(self):
        """Large match sets batch nodes(ids) queries, and REST pages keep the enterprise API prefix."""
        issues = [issue(n, status="Ready", title=f"Needle {n}") for n in range(1, 6)]
        tracker, client = adapter(issues, repo_id=777)
        client.url = "https://ghe.example/api/v3"
        with patch.object(api, "NODES_BATCH_SIZE", 2):
            found = tracker.search("octo/2", "Needle")
        self.assertEqual([t.number for t in found], [1, 2, 3, 4, 5])
        batches = [vars["ids"] for op, vars in client.operations if op == "IssuesByIds"]
        self.assertCountEqual([len(batch) for batch in batches], [2, 2, 1])
        self.assertEqual(client.rest_requests[0][1], "/api/v3/repositories/777/issues")

    def test_history_and_open_search_agree_in_a_renamed_repository(self):
        """Issues found under the new name could not be written through a binding to the old one."""
        tracker, _ = adapter([issue(1, status="Ready", title="Needle")], canonical_repo="octo/app")
        tracker._repository = "octo/renamed-old"
        self.assertEqual(tracker.search("octo/2", "Needle"), [])
        self.assertEqual(tracker.search("octo/2", "Needle", open_only=True), [])

    def test_empty_history_search_keeps_board_graphql_path(self):
        """An empty history query matches everything, so keeping the direct board read avoids double work."""
        tracker, client = adapter([issue(1, status="Ready"), issue(2, status="Done", state="CLOSED")])
        found = tracker.search("octo/2", "")
        self.assertEqual([t.id for t in found], ["1", "2"])
        self.assertIn("Items", [name for name, _ in client.operations])
        self.assertEqual(client.rest_requests, [])


class TransportTests(unittest.TestCase):
    def client(self, outcome):
        def opener(request, timeout):
            if isinstance(outcome, Exception):
                raise outcome
            body = io.BytesIO(json.dumps(outcome).encode())
            body.status = 200
            return body
        return api.GitHubClient(api.DEFAULT_API, "secret-token", opener=opener)

    def http_error(self, code, message, headers=None):
        return urllib.error.HTTPError("https://api.github.com/graphql", code, message, headers or {},
                                      io.BytesIO(json.dumps({"message": message}).encode()))

    def test_errors_are_categorized_for_the_command_that_made_them(self):
        cases = [(self.http_error(401, "Bad credentials"), "query Viewer {}", "authentication", False),
                 (self.http_error(403, "API rate limit exceeded", {"x-ratelimit-remaining": "0"}), "query Viewer {}",
                  "transport", True),
                 ({"errors": [{"type": "NOT_FOUND", "message": "Could not resolve"}]}, "query Issue {}", "not-found", False),
                 ({"errors": [{"type": "INSUFFICIENT_SCOPES", "message": "needs project"}]}, "query Project {}",
                  "authentication", False),
                 (OSError("timed out"), "mutation AddComment {}", "unknown-outcome", False),
                 (OSError("timed out"), "query Viewer {}", "transport", True)]
        for outcome, query, category, retryable in cases:
            with self.subTest(query=query, category=category), self.assertRaises(api.APIError) as raised:
                self.client(outcome).graphql(query)
            self.assertEqual((raised.exception.category, raised.exception.retryable), (category, retryable))

    def test_partial_graphql_data_preserves_readable_connections_and_the_error(self):
        """GitHub may return relation data alongside field-level errors in the same HTTP 200."""
        outcome = {"data": {"repository": {"issue": {"parent": {"number": 5}, "duplicateOf": None}}},
                   "errors": [{"type": "FORBIDDEN", "message": "Cannot read duplicateOf"}]}
        client = self.client(outcome)
        errors = []
        self.assertEqual(client.graphql(api.QUERIES["ContextHierarchy"], partial_error=errors.append), outcome["data"])
        self.assertIn("Cannot read duplicateOf", str(errors[0]))
        with self.assertRaisesRegex(api.APIError, "Cannot read duplicateOf"):
            client.graphql(api.QUERIES["ContextHierarchy"])

    def test_partial_graphql_errors_are_reported_once_each(self):
        """One refusal repeated per linked issue would only pad the context an agent reads."""
        forbidden = {"type": "FORBIDDEN", "message": "Resource not accessible"}
        outcome = {"data": {"repository": {"issue": {"parent": None}}},
                   "errors": [forbidden, {"type": "NOT_FOUND", "message": "Could not resolve"}, forbidden]}
        errors = []
        self.client(outcome).graphql(api.QUERIES["ContextHierarchy"], partial_error=errors.append)
        self.assertEqual([error.category for error in errors], ["authentication", "not-found"])

    def test_unreadable_success_of_a_mutation_is_an_unknown_outcome(self):
        """A create whose reply cannot be read may exist; a retry would duplicate it."""
        def opener(request, timeout):
            body = io.BytesIO(b"<html>proxy</html>")
            body.status = 200
            return body
        client = api.GitHubClient(api.DEFAULT_API, "t", opener=opener)
        for query, category in (("mutation CreateIssue {}", "unknown-outcome"), ("query Viewer {}", "provider")):
            with self.subTest(query=query), self.assertRaises(api.APIError) as raised:
                client.graphql(query)
            self.assertEqual(raised.exception.category, category)
        refused = self.client({"errors": [{"type": "UNPROCESSABLE", "message": "no"}]})
        with self.assertRaises(api.APIError) as raised:
            refused.graphql("mutation CreateIssue {}")
        self.assertEqual(raised.exception.category, "provider")

    def test_token_never_reaches_a_message(self):
        with self.assertRaises(api.APIError) as raised:
            self.client(OSError("connection to secret-token failed")).graphql("query Viewer {}")
        self.assertNotIn("secret-token", str(raised.exception))

    def test_enterprise_server_endpoints_derive_from_the_api_url(self):
        self.assertEqual(api.endpoints("https://ghe.example/api/v3"),
                         ("https://ghe.example/api/v3", "https://ghe.example/api/graphql", "ghe.example"))
        with self.assertRaises(TrackerError):
            api.endpoints("https://ghe.example")

    def test_gzip_responses_and_http_error_bodies_are_decoded(self):
        """REST replies and compressed HTTP errors must decode cleanly when Content-Encoding is gzip."""
        seen_headers = []

        def opener(request, timeout):
            seen_headers.append(dict(request.header_items()))
            if "error" in request.full_url:
                compressed = gzip.compress(json.dumps({"message": "API rate limit exceeded"}).encode())
                raise urllib.error.HTTPError(request.full_url, 403, "Forbidden",
                                             {"Content-Encoding": "gzip"}, io.BytesIO(compressed))
            payload = json.dumps({"data": {"viewer": {"login": "octocat"}}}).encode()
            compressed = "plain" not in request.full_url
            body = io.BytesIO(gzip.compress(payload) if compressed else payload)
            body.status = 200
            body.headers = {"Content-Encoding": "gzip"} if compressed else {}
            return body

        client = api.GitHubClient(api.DEFAULT_API, "t", opener=opener)
        self.assertEqual(client.graphql("query Viewer { viewer { login } }"), {"viewer": {"login": "octocat"}})
        self.assertEqual(seen_headers[0].get("Accept-encoding"), "gzip")
        self.assertEqual(client.request("GET", "https://api.github.com/plain"),
                         {"data": {"viewer": {"login": "octocat"}}})
        with self.assertRaises(api.APIError) as raised:
            client.request("GET", "https://api.github.com/error")
        self.assertEqual((raised.exception.category, raised.exception.retryable), ("transport", True))
        self.assertIn("rate limit", str(raised.exception).lower())

    def test_damaged_gzip_reports_invalid_response_and_preserves_write_unknown_outcome(self):
        """A truncated or corrupt compressed body must fail as invalid JSON and keep writes unknown-outcome."""
        corrupt_samples = (b"not-a-gzip-stream", gzip.compress(b'{"data":{"ok":true}}')[:-4])
        for sample in corrupt_samples:
            def opener(request, timeout, raw=sample):
                body = io.BytesIO(raw)
                body.status = 200
                body.headers = {"Content-Encoding": "gzip"}
                return body

            client = api.GitHubClient(api.DEFAULT_API, "t", opener=opener)
            with self.subTest(sample=len(sample), kind="read"), self.assertRaises(api.APIError) as read_err:
                client.graphql("query Viewer {}")
            self.assertEqual(read_err.exception.category, "provider")
            self.assertIn("invalid JSON response", str(read_err.exception))
            with self.subTest(sample=len(sample), kind="write"), self.assertRaises(api.APIError) as write_err:
                client.graphql("mutation CreateIssue {}")
            self.assertEqual((write_err.exception.category, write_err.exception.retryable), ("unknown-outcome", False))
            self.assertIn("invalid JSON response", str(write_err.exception))


class CommandTests(unittest.TestCase):
    def run_command(self, *argv):
        from agent_box.tracker import cli
        tracker, _ = adapter([issue(1, status="Ready", title="One"), issue(2, status="Backlog")])
        binding = Binding("github", api.DEFAULT_API, "octo/2")
        with patch.object(cli, "make_adapter", return_value=tracker), \
                patch.object(cli, "repository_root", return_value=Path("/repo")), \
                patch.object(cli.Binding, "session", return_value=binding):
            return cli.dispatch(cli.parser().parse_args(list(argv)))

    def test_status_reports_account_binding_and_lifecycle(self):
        status = self.run_command("--provider", "github", "status")
        self.assertEqual((status["provider"], status["user"]["id"], status["binding"]["project"]),
                         ("github", "octocat", "octo/2"))
        self.assertNotIn("move", status["capabilities"])
        self.assertEqual(status["lifecycle"][0]["problems"], [])

    def test_comments_does_not_require_a_readable_project_board(self):
        """A journal can supply the missing decision even if issue lifecycle is unavailable."""
        with patch.object(GitHubAdapter, "get", side_effect=TrackerError("board forbidden")):
            self.assertIsInstance(self.run_command("comments", "1"), list)

    def test_ready_and_next_share_open_rows_and_fetch_each_missing_dependency_once(self):
        """Closed dependencies still gate work, but siblings must share the same read."""
        tracker, client = adapter([issue(1, status="In progress"),
                                   issue(2, status="Ready", parent=1, blocked_by=[4]),
                                   issue(3, status="Ready", parent=1, blocked_by=[4]),
                                   issue(4, status="Done", state="CLOSED")], page=2)
        with patch.object(cli, "context", return_value=(tracker, tracker.binding, None)):
            for command in ("ready", "next"):
                client.operations.clear()
                result = cli.dispatch(cli.parser().parse_args([command]))
                self.assertEqual(result["id"] if command == "next" else [r["id"] for r in result],
                                 "2" if command == "next" else ["2", "3"])
                self.assertEqual([v["query"] for op, v in client.operations if op == "Items"],
                                 ["is:open", "is:open"])
                self.assertEqual([v["number"] for op, v in client.operations if op == "Issue"], [4])

    def test_get_ready_and_next_work_through_the_portable_commands(self):
        self.assertEqual(self.run_command("get", "#1", "--no-comments")["title"], "One")
        self.assertEqual([row["id"] for row in self.run_command("ready")], ["1"])
        self.assertEqual(self.run_command("next")["id"], "1")


class ConfigurationTests(unittest.TestCase):
    def test_github_connection_needs_only_a_token(self):
        config = Config.from_dict({"tracker": {"enabled": True, "provider": "github",
                                               "connections": {"github": {"token": "t"}}}})
        connection = config.tracker.connection()
        self.assertEqual((connection.url, connection.usable), (api.DEFAULT_API, True))

    def test_registry_builds_the_github_adapter(self):
        from agent_box.tracker.registry import make_adapter
        config = Config.from_dict({"tracker": {"enabled": True, "provider": "github",
                                               "connections": {"github": {"token": "t"}}}})
        with patch.dict("os.environ", {}, clear=False) as env:
            env.pop("AGENT_BOX_RUNTIME_CONFIG", None)
            tracker = make_adapter(Binding("github", api.DEFAULT_API, "octo/2"), config=config)
        self.assertIsInstance(tracker, GitHubAdapter)

    def test_launch_and_apply_do_not_call_github_unimplemented(self):
        from agent_box.runtime import tracker_warnings
        for provider, warned in (("github", False), ("jira", False)):
            config = Config.from_dict({"tracker": {"enabled": True, "provider": provider,
                                                   "connections": {provider: {"url": "https://jira.example", "token": "t"}}}})
            with self.subTest(provider=provider):
                self.assertEqual(any("not implemented" in line for line in tracker_warnings(config)), warned)

    def test_repository_comes_from_an_origin_on_the_same_instance(self):
        for url in ("git@github.com:octo/app.git", "https://github.com/octo/app", "ssh://git@github.com/octo/app.git"):
            with self.subTest(url=url):
                self.assertEqual(repository_from_url(url, "github.com"), REPO)
        self.assertEqual(repository_from_url("ssh://git@ghe.example:2222/octo/app.git", "ghe.example"), REPO)
        self.assertIsNone(repository_from_url("https://gitlab.com/octo/app.git", "github.com"))
        self.assertIsNone(repository_from_url("https://user:pw@github.com/octo/app.git", "github.com"))


if __name__ == "__main__":
    unittest.main()
