"""Jira uses native workflow and issue fields without weakening portable gates."""
import copy
import io
import json
import os
import unittest
import urllib.error
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch

from agent_box.config import Config, TrackerConnection
from agent_box.repo_binding import Binding
from agent_box.tracker import cli
from agent_box.tracker.core import ContextLinks, STATES, TrackerError, claim, ready_tasks, set_checkboxes, task_context
from agent_box.tracker.jira import JiraAdapter
from agent_box.tracker.jira_api import JiraClient
from tracker_fixtures import check_relation_scope


def issue(key="TEST-1", state="Ready", **fields):
    return {"key": key, "fields": {"project": {"key": key.split("-")[0]}, "summary": "A task",
            "description": "- [ ] Evidence", "status": {"id": state, "name": state}, "updated": "one",
            "labels": [], "subtasks": [], "issuelinks": [], "priority": {"name": "Medium"}, **fields}}


class Fixture:
    url = "https://jira.example"

    def __init__(self, cloud=False):
        self.cloud = cloud
        self.issues = {"TEST-1": issue(), "TEST-2": issue("TEST-2"), "OTHER-1": issue("OTHER-1")}
        self.journal = []
        self.writes = []
        self.statuses = [{"id": state, "name": state} for state in STATES]
        self.transitions = [{"id": state, "to": {"id": state}} for state in STATES]

    def request(self, method, path, body=None, params=None):
        if method != "GET":
            self.writes.append((method, path, body))
        if path == "/myself":
            return {"name": "alice", "accountId": "cloud-alice"}
        if path.startswith("/project/") and path.endswith("/statuses"):
            return [{"id": "task", "name": "Task", "subtask": False, "statuses": copy.deepcopy(self.statuses)},
                    {"id": "subtask", "name": "Sub-task", "subtask": True, "statuses": copy.deepcopy(self.statuses)}]
        if path.startswith("/project/"):
            key = path.split("/")[2]
            return {"key": key, "id": "100", "name": key}
        if path == "/priority":
            return [{"id": "medium", "name": "Medium"}, {"id": "high", "name": "High"}]
        if path == "/issue" and method == "POST":
            fields = body["fields"]
            key = "TEST-3"
            self.issues[key] = issue(key, "Backlog", summary=fields["summary"], description=fields["description"],
                                     parent=fields.get("parent"))
            return {"key": key}
        if path.startswith("/issue/"):
            key = path.split("/")[2]
            if path.endswith("/comment") and method == "POST":
                row = {"id": str(len(self.journal) + 1), "body": body["body"]}
                self.journal.append(row)
                return row
            elif path.endswith("/transitions"):
                if method == "GET":
                    return {"transitions": copy.deepcopy(self.transitions)}
                self.issues[key]["fields"]["status"] = {"id": body["transition"]["id"], "name": body["transition"]["id"]}
            elif method == "PUT":
                self.issues[key]["fields"].update(copy.deepcopy(body["fields"]))
            return copy.deepcopy(self.issues[key])
        raise AssertionError((method, path, body))

    def pages(self, path, key, params=None):
        return copy.deepcopy(self.journal)

    def search(self, jql):
        return [copy.deepcopy(row) for row in self.issues.values() if row["fields"]["project"]["key"] == "TEST"]


def adapter(cloud=False):
    fixture = Fixture(cloud)
    return JiraAdapter(fixture.url, "token", Binding("jira", fixture.url, "TEST"), client=fixture), fixture


class JiraContractTests(unittest.TestCase):
    def test_get_shows_the_journal_used_for_its_revision(self):
        """Another comment can arrive between two reads, leaving the printed revision stale."""
        tracker, fixture = adapter()
        args = cli.parser().parse_args(["get", "1", "--comments"])
        with (patch.object(cli, "context", return_value=(tracker, tracker.binding, None)),
              patch.object(fixture, "pages", wraps=fixture.pages) as pages):
            first = cli.dispatch(args)
            fixture.journal.append({"id": "1", "body": "New decision"})
            second = cli.dispatch(args)
        self.assertEqual(pages.call_count, 2)
        self.assertEqual(first["comments"], [])
        self.assertEqual(second["comments"][0]["comment"], "New decision")
        self.assertNotEqual(first["revision"], second["revision"])
        self.assertNotIn("revision_comments", second)

    def test_urgent_priority_checks_highest_in_the_same_list(self):
        """A Jira site can spell the fourth priority Highest."""
        tracker, fixture = adapter()
        with patch.object(fixture, "request", return_value=[{"id": "4", "name": "Highest"}]) as read:
            self.assertEqual(tracker.priority(4), {"id": "4"})
        read.assert_called_once_with("GET", "/priority")

    def test_journal_allows_description_and_revision_changes_on_the_final_issue_read(self):
        """An intervening text edit changes Jira's revision without invalidating the human note."""
        tracker, fixture = adapter()
        task = tracker.get("TEST-1")
        fixture.issues["TEST-1"]["fields"].update(description="changed", updated="two")
        result = tracker.comment(task.id, "journal", expected=task)
        self.assertIn("Confirm your edit", result["hint"])
        self.assertEqual(fixture.journal, [{"id": "1", "body": "journal"}])

    def test_description_change_cannot_hide_a_closed_issue_before_journaling(self):
        """A concurrent edit cannot grant permission to write to a task that left scope."""
        tracker, fixture = adapter()
        task = tracker.get("TEST-1")
        fixture.issues["TEST-1"] = issue(state="Done", description="changed")
        with self.assertRaisesRegex(TrackerError, "Task changed"):
            tracker.comment(task.id, "journal", expected=task)
        self.assertFalse(fixture.writes)

    def test_explicit_zero_clears_an_unrecognized_jira_priority(self):
        """An unknown priority reads as zero even while the Jira field still holds a value."""
        tracker, fixture = adapter()
        fixture.issues["TEST-1"]["fields"]["priority"] = {"name": "Custom"}
        self.assertEqual(tracker.get("TEST-1").priority, 0)
        args = cli.parser().parse_args(["update", "TEST-1", "--title", "A task", "--priority", "0"])
        with patch.object(cli, "context", return_value=(tracker, tracker.binding, Path("/tmp"))):
            cli.dispatch(args)
        self.assertEqual(fixture.writes, [("PUT", "/issue/TEST-1", {"fields": {"priority": None}})])

    def test_claim_and_checklists_keep_the_portable_workflow_contract(self):
        """A successful claim confirms the actor and state; comments invalidate stale checklist reads."""
        for cloud, user in ((False, "alice"), (True, "cloud-alice")):
            tracker, fixture = adapter(cloud)
            with patch.object(fixture, "request", wraps=fixture.request) as request:
                task, started = claim(tracker, "TEST-1")
                self.assertEqual(tracker.identity()["id"], user)
            # Who asks and which project it is cannot change under one command.
            asked = [call.args[1] for call in request.call_args_list if call.args[0] == "GET"]
            self.assertEqual((asked.count("/myself"), asked.count("/project/TEST")), (1, 1), asked)
            self.assertTrue(started)
            self.assertEqual((task.state, task.assignees), ("In progress", [user]))
            text = set_checkboxes(task.description, [1], True)
            changed = tracker.update(task, {"description": text})
            self.assertIn("[x]", changed.description)
            fixture.journal.append({"id": "1", "body": "New decision", "updated": "later"})
            with self.assertRaisesRegex(TrackerError, "changed"):
                tracker.update(changed, {"description": "stale overwrite"})

    def test_context_distinguishes_the_original_from_issues_that_duplicate_it(self):
        """Confusing the sides of native links would steer the coordinator toward superseded work."""
        tracker, fixture = adapter()
        fixture.issues["TEST-1"]["fields"]["issuelinks"] = [
            {"type": {"outward": "duplicates"}, "outwardIssue": {"key": "TEST-2"}},
            {"type": {"outward": "duplicates"}, "inwardIssue": {"key": "OTHER-1"}},
            {"type": {"outward": "blocks"}, "outwardIssue": {"key": "OTHER-1"}}]
        links = ContextLinks()
        tracker.context_relations("TEST-1", links)
        self.assertEqual(links.by_kind, {"duplicate": {"TEST-2"}, "duplicated-by": {"OTHER-1"}, "blocks": {"OTHER-1"}})
        self.assertEqual(fixture.writes, [])

    def test_unreadable_jira_link_endpoints_do_not_hide_readable_requirements(self):
        """Jira may omit a link's endpoint, while other links on the same issue still name their sources."""
        tracker, fixture = adapter()
        for endpoint in ({}, {"outwardIssue": None}, {"inwardIssue": {}}):
            fixture.issues["TEST-1"]["fields"]["issuelinks"] = [
                {"type": {"outward": "duplicates"}, **endpoint},
                {"type": {"outward": "blocks"}, "inwardIssue": {"key": "TEST-2"}}]
            graph = task_context(tracker.context_root("TEST-1"), tracker, 1)
            self.assertEqual((graph["known_total"], graph["total"], graph["tasks"][0]["id"]), (1, None, "TEST-2"))
            self.assertTrue(graph["discovery_errors"])

    def test_context_keeps_neighbor_evidence_when_its_journal_is_unreadable(self):
        """The neighbor's journal revision is only needed if it becomes the target of an ordinary get."""
        tracker, fixture = adapter()
        fixture.issues["TEST-1"]["fields"]["parent"] = {"key": "TEST-2"}
        fixture.issues["TEST-2"] = issue("TEST-2", "Done", description="Retain black ink.")
        root = tracker.get("TEST-1")
        with patch.object(tracker, "comments", side_effect=TrackerError("rate limited", "transport", True)) as journal:
            evidence, = task_context(root, tracker, 1)["tasks"]
            self.assertEqual((evidence["id"], evidence.get("description")), ("TEST-2", "Retain black ink."))
            journal.assert_not_called()
            with self.assertRaisesRegex(TrackerError, "rate limited"):
                tracker.get("TEST-2")

    def test_public_context_reads_root_and_parent_even_when_jira_comments_are_rate_limited(self):
        """Root identity and the exact parent requirement do not require a writable Jira revision."""
        tracker, fixture = adapter()
        fixture.issues["TEST-1"]["fields"].update(parent={"key": "TEST-2"}, summary="Requested change")
        with patch.object(cli, "context", return_value=(tracker, tracker.binding, None)), patch.object(
                fixture, "pages", side_effect=TrackerError("Jira API HTTP 429", "transport", True)) as journal:
            for ref in ("1", "TEST-1", "Requested change", fixture.url + "/browse/TEST-1"):
                result = cli.dispatch(cli.parser().parse_args(["get", ref, "--context", "--no-comments"]))
                self.assertEqual((result["id"], result["context"]["tasks"][0]["id"]), ("TEST-1", "TEST-2"))
            journal.assert_not_called()
            result = cli.dispatch(cli.parser().parse_args(["get", "TEST-1", "--context"]))
            self.assertTrue(result["comments_error"]["retryable"])
            journal.assert_called_once()
            with self.assertRaisesRegex(TrackerError, "HTTP 429"):
                cli.dispatch(cli.parser().parse_args(["get", "TEST-1"]))

    def test_cloud_context_rejects_a_title_that_became_ambiguous_since_indexing(self):
        """The search index enumerates keys, but a newer title on either issue decides uniqueness."""
        tracker, fixture = adapter(cloud=True)
        snapshot = fixture.search("")
        snapshot[1]["fields"]["summary"] = "Old name"
        with patch.object(fixture, "search", return_value=snapshot), patch.object(
                cli, "context", return_value=(tracker, tracker.binding, None)):
            for options in ([], ["--context"]):
                with self.assertRaisesRegex(TrackerError, "Ambiguous title.*TEST-1, TEST-2"):
                    cli.dispatch(cli.parser().parse_args(["get", "A task", "--no-comments", *options]))

    def test_context_preserves_jira_evidence_when_the_neighbor_project_is_unavailable(self):
        """A separate workflow status lookup cannot invalidate the linked issue's description."""
        tracker, fixture = adapter()
        fixture.issues["OTHER-1"]["fields"]["description"] = "docs/safety.md#Labels"
        with patch.object(tracker, "lifecycle", side_effect=TrackerError("status service unavailable")):
            task = tracker.context_neighbor("OTHER-1")
            self.assertEqual((task.project, task.state, task.description), ("OTHER", "Unknown", "docs/safety.md#Labels"))
            self.assertIn("status service unavailable", task.state_reason)
            with self.assertRaises(TrackerError):
                tracker.get("OTHER-1")

    def test_bad_workflow_is_visible_as_unknown_and_blocks_writes(self):
        """A default Jira workflow lacks Ready and must never be silently treated as the full lifecycle."""
        tracker, fixture = adapter()
        fixture.statuses = [row for row in fixture.statuses if row["name"] != "Ready"]
        fixture.issues["TEST-2"] = issue("TEST-2", "Done")
        self.assertEqual([tracker.get(key).state for key in ("TEST-1", "TEST-2")], ["Unknown", "Unknown"])
        self.assertIn("TEST-2", [task.id for task in tracker.search("TEST", open_only=True)])
        self.assertIn("Ready", tracker.lifecycle_report()[0]["problems"][0])
        with self.assertRaises(TrackerError):
            tracker.set_state(tracker.get("TEST-1"), "In progress")
        self.assertEqual(fixture.writes, [])

    def test_status_names_match_case_but_duplicate_transitions_are_refused(self):
        """Picking an arbitrary transition could bypass a screen or validator."""
        tracker, fixture = adapter()
        fixture.statuses[2]["name"] = "IN PROGRESS"
        fixture.transitions.append({"id": "alternate", "to": {"id": "In progress"}})
        with self.assertRaisesRegex(TrackerError, "found 2"):
            tracker.set_state(tracker.get("TEST-1"), "In progress")
        self.assertFalse(fixture.writes)

    def test_links_keep_blocker_direction_and_gate_ready(self):
        """Incoming Blocks links are dependencies; outgoing ones do not block their source."""
        tracker, fixture = adapter()
        fixture.issues["TEST-1"]["fields"]["issuelinks"] = [
            {"type": {"name": "Blocks", "outward": "blocks"}, "inwardIssue": {"key": "TEST-2"}},
            {"type": {"name": "Blocks", "outward": "blocks"}, "outwardIssue": {"key": "OTHER-1"}}]
        task = tracker.get("TEST-1")
        self.assertEqual(task.blockers, ["TEST-2"])
        self.assertEqual(ready_tasks([task], tracker.get, "alice"), [])

    def test_scope_protects_every_write_even_when_canonical_reads_are_allowed(self):
        """A canonical external key is useful for dependencies, never authorization to mutate it."""
        tracker, fixture = adapter()
        task = tracker.resolve("OTHER-1", "TEST", canonical=True)
        for action in (lambda: tracker.update(task, {"title": "bad"}), lambda: tracker.comment(task.id, "bad"),
                       lambda: tracker.set_tier(task.id, 1), lambda: tracker.set_state(task, "Done"),
                       lambda: tracker.relate("TEST-1", "blocks", task.id)):
            with self.assertRaises(TrackerError):
                action()
        check_relation_scope(self, tracker, "TEST-1", task.id)
        self.assertFalse(fixture.writes)

    def test_managed_sync_follows_only_linked_external_issue_urls(self):
        """The canonical key and a validated browser link should carry identical evidence."""
        tracker, fixture = adapter()
        url = "https://jira.example/browse/OTHER-1"
        with (patch.object(cli, "context", return_value=(tracker, tracker.binding, None)),
              patch.dict(os.environ, AGENT_BOX_SYNC_SOURCE="TEST-1", AGENT_BOX_SYNC_PARENT="")):
            args = cli.parser().parse_args(["get", url, "--no-comments"])
            with self.assertRaisesRegex(TrackerError, "read scope"):
                cli.dispatch(args)
            fixture.issues["TEST-1"]["fields"]["issuelinks"] = [
                {"type": {"outward": "blocks"}, "outwardIssue": {"key": "OTHER-1"}}]
            self.assertEqual(cli.dispatch(args)["id"], "OTHER-1")
            with patch.object(tracker, "lifecycle", side_effect=TrackerError("status service unavailable")):
                for reference in ("OTHER-1", url):
                    result = cli.dispatch(cli.parser().parse_args(["get", reference, "--no-comments"]))
                    self.assertEqual((result["id"], result["state"], result["description"]),
                                     ("OTHER-1", "Unknown", "- [ ] Evidence"))
                fixture.issues["TEST-1"]["fields"]["issuelinks"] = []
                with self.assertRaisesRegex(TrackerError, "read scope"):
                    cli.dispatch(cli.parser().parse_args(["get", "OTHER-1", "--no-comments"]))
        self.assertFalse(fixture.writes)
        with self.assertRaisesRegex(TrackerError, "outside"):
            tracker.resolve(url, "TEST")

    def test_references_never_confuse_numeric_ids_keys_and_other_servers(self):
        """Only project-local visible numbers expand; canonical keys retain their identity."""
        tracker, fixture = adapter()
        self.assertEqual(tracker.resolve("#1", "TEST").id, "TEST-1")
        self.assertEqual(tracker.resolve("https://jira.example/browse/TEST-1", "TEST").id, "TEST-1")
        with self.assertRaises(TrackerError):
            tracker.get("1")
        with self.assertRaises(TrackerError):
            tracker.resolve("https://other.example/browse/TEST-1", "TEST")
        with self.assertRaisesRegex(TrackerError, "Ambiguous") as error:
            tracker.resolve("A task", "TEST")
        self.assertCountEqual(error.exception.ids, ["TEST-1", "TEST-2"])

    def test_subtasks_are_created_natively_and_reparenting_is_explicitly_unsupported(self):
        """A label or issue link pretending to be a parent would break workflow integration."""
        tracker, fixture = adapter()
        child = tracker.create("TEST", "Child", parent="TEST-1")
        self.assertEqual(child.parent, "TEST-1")
        payload = next(body for method, path, body in fixture.writes if path == "/issue")
        self.assertEqual(payload["fields"]["issuetype"], {"id": "subtask"})
        with self.assertRaisesRegex(TrackerError, "unsupported"):
            tracker.relate(child.id, "parent", "TEST-2")

    def test_lossy_descriptions_and_multiple_assignees_are_refused_before_writes(self):
        """An unsupported field shape must not destroy content or silently drop an owner."""
        tracker, fixture = adapter()
        with self.assertRaisesRegex(TrackerError, "one assignee"):
            tracker.update(tracker.get("TEST-1"), {"assignees": ["alice", "bob"]})
        fixture.issues["TEST-1"]["fields"]["description"] = {"type": "doc", "content": []}
        with self.assertRaisesRegex(TrackerError, "lossy"):
            tracker.get("TEST-1")
        self.assertFalse(fixture.writes)

    def test_cloud_username_survives_config_and_registry_without_changing_old_connections(self):
        """Existing URL/token accounts retain their shape; Cloud identity reaches the private client."""
        from agent_box.tracker.registry import make_adapter
        config = Config()
        config.tracker.enabled = True
        config.tracker.provider = "jira"
        config.tracker.connections["jira"] = TrackerConnection("https://jira.example", "token", "me@example.com")
        restored = Config.from_dict(config.to_dict())
        with patch.dict("os.environ", {}, clear=True):
            tracker = make_adapter(Binding("jira", "https://jira.example", "TEST"), config=restored)
        self.assertEqual(tracker.client.username, "me@example.com")
        self.assertEqual(TrackerConnection("old", "secret").to_dict(), {"url": "old", "token": "secret"})

    def test_missing_transition_refuses_before_journaling_or_assigning(self):
        """One unavailable transition must leave even earlier issues in a batch untouched."""
        from agent_box import workflow_state

        for command in (["state", "TEST-1", "TEST-2", "Done", "--reason", "Cancelled"],
                        ["state", "TEST-1", "TEST-2", "In progress"], ["claim", "TEST-2"]):
            tracker, fixture = adapter()
            request = fixture.request

            def unavailable(method, path, *args, **kwargs):
                if method == "GET" and path == "/issue/TEST-2/transitions":
                    return {"transitions": []}
                return request(method, path, *args, **kwargs)

            with self.subTest(command=command), TemporaryDirectory() as tmp, \
                    patch.object(fixture, "request", side_effect=unavailable), \
                    patch.object(cli, "context", return_value=(tracker, tracker.binding, Path(tmp))), \
                    patch.object(workflow_state, "WORKFLOW_STATE", Path(tmp) / "state"), \
                    patch.object(cli, "unintegrated", return_value=None):
                with self.assertRaisesRegex(TrackerError, "available Jira transition"):
                    cli.dispatch(cli.parser().parse_args(command))
                self.assertEqual(fixture.writes, [])

    def test_backlog_task_starts_through_ready_when_the_board_requires_it(self):
        """A workflow that opens In progress only from Ready must not send the user to make that move by hand."""
        for ready_available in (True, False):
            tracker, fixture = adapter()
            fixture.issues["TEST-1"]["fields"]["status"] = {"id": "Backlog", "name": "Backlog"}
            request = fixture.request

            def staged(method, path, *args, **kwargs):
                if method == "GET" and path == "/issue/TEST-1/transitions":
                    current = fixture.issues["TEST-1"]["fields"]["status"]["id"]
                    target = {"Backlog": "Ready" if ready_available else "Done", "Ready": "In progress"}[current]
                    return {"transitions": [{"id": target, "to": {"id": target}}]}
                return request(method, path, *args, **kwargs)

            with self.subTest(ready_available=ready_available), patch.object(fixture, "request", side_effect=staged) as reads:
                if not ready_available:
                    with self.assertRaisesRegex(TrackerError, "available Jira transition"):
                        claim(tracker, "TEST-1")
                    self.assertEqual(fixture.writes, [])
                    self.assertEqual(sum(call.args[1].endswith("/transitions") for call in reads.call_args_list), 1)
                    continue
                task, started = claim(tracker, "TEST-1")
                self.assertTrue(started)
                self.assertEqual((task.state, task.assignees), ("In progress", ["alice"]))
                self.assertEqual([body["transition"]["id"] for method, path, body in fixture.writes
                                  if path.endswith("/transitions")], ["Ready", "In progress"])

    def test_ready_excludes_the_mapped_done_status_in_jql(self):
        """Cloud must not hydrate every completed issue to find the open ones."""
        tracker, fixture = adapter(cloud=True)
        fixture.statuses[-1]["id"] = "104"
        with patch.object(cli, "context", return_value=(tracker, tracker.binding, None)), \
                patch.object(fixture, "search", return_value=[{"key": "TEST-1"}]) as search:
            self.assertEqual(cli.dispatch(cli.parser().parse_args(["next"]))["id"], "TEST-1")
        self.assertIn('status != "104"', search.call_args.args[0])

    def test_ready_reports_a_broken_workflow_before_reading_any_issue(self):
        """Without Ready every issue is Unknown: reading the archive only to answer with an empty queue helps nobody."""
        tracker, fixture = adapter(cloud=True)
        fixture.statuses = [row for row in fixture.statuses if row["name"] != "Ready"]
        for command in ("ready", "next"):
            with self.subTest(command=command), \
                    patch.object(cli, "context", return_value=(tracker, tracker.binding, None)), \
                    patch.object(fixture, "search") as search:
                with self.assertRaisesRegex(TrackerError, "Configure Jira workflow statuses.*Ready"):
                    cli.dispatch(cli.parser().parse_args([command]))
                search.assert_not_called()

    def test_close_with_reason_rereads_after_its_own_journal_write(self):
        """A command's own reason changes the revision, but must not make its following transition stale."""
        from agent_box.tracker import cli
        tracker, fixture = adapter()
        args = cli.parser().parse_args(["state", "TEST-1", "Done", "--reason", "Cancelled before implementation"])
        with patch.object(cli, "context", return_value=(tracker, tracker.binding, Path("/tmp"))), \
                patch.object(cli, "unintegrated", return_value=None):
            rows = cli.dispatch(args)
        self.assertEqual(rows[0]["state"], "Done")
        self.assertEqual(fixture.journal[0]["body"], "Cancelled before implementation")

    def test_cloud_search_hydrates_text_instead_of_flattening_enhanced_search_adf(self):
        """Enhanced search may return rich text even in v2; the issue endpoint preserves wiki text."""
        tracker, fixture = adapter(cloud=True)
        fixture.search = Mock(return_value=[{"key": "TEST-1", "fields": {"description": {"type": "doc"}}}])
        self.assertEqual(tracker.search("TEST", "Evidence")[0].description, "- [ ] Evidence")

    def test_cloud_search_rechecks_project_after_hydrating_a_moved_issue(self):
        """A stale search hit must not make an external issue a scoped title match."""
        tracker, fixture = adapter(cloud=True)
        fixture.issues["TEST-9"] = issue("OTHER-1", summary="Moved task")
        fixture.search = Mock(return_value=[{"key": "TEST-1"}, {"key": "TEST-9"}])
        self.assertEqual([task.id for task in tracker.search("TEST")], ["TEST-1"])
        with self.assertRaises(TrackerError) as raised:
            tracker.resolve("Moved task", "TEST", title=True)
        self.assertEqual(raised.exception.category, "not-found")
        self.assertEqual(tracker.resolve("OTHER-1", "TEST", canonical=True).id, "OTHER-1")

    def test_relation_creation_direction_cycles_and_removal_match_jira(self):
        """The POST endpoints produce opposite GET views, as verified on local Jira."""
        for kind in ("blocks", "blocked-by"):
            with self.subTest(kind=kind):
                tracker, fixture = adapter()
                original = fixture.request
                link_type = {"id": "10000", "outward": "blocks", "inward": "is blocked by"}

                def request(method, path, body=None, params=None):
                    if path == "/issueLinkType":
                        return {"issueLinkTypes": [link_type]}
                    if path == "/issueLink" and method == "POST":
                        fixture.writes.append((method, path, body))
                        source, target = body["inwardIssue"]["key"], body["outwardIssue"]["key"]
                        for key, side, other in ((source, "outwardIssue", target), (target, "inwardIssue", source)):
                            fixture.issues[key]["fields"]["issuelinks"].append(
                                {"id": "1", "type": link_type, side: {"key": other}})
                        return None
                    if path == "/issueLink/1" and method == "DELETE":
                        fixture.writes.append((method, path, body))
                        for raw in fixture.issues.values():
                            raw["fields"]["issuelinks"] = []
                        return None
                    return original(method, path, body, params)

                fixture.request = Mock(side_effect=request)
                with patch.object(cli, "context", return_value=(tracker, tracker.binding, None)):
                    cli.dispatch(cli.parser().parse_args(["relation", "TEST-1", kind, "TEST-2"]))
                # Both endpoints are checked again for changes. Only the changed side needs confirmation.
                issues = [call.args[1] for call in fixture.request.call_args_list if call.args[1].startswith("/issue/")]
                self.assertEqual(len(issues), 5 if kind == "blocks" else 6)
                blocker, dependent = ("TEST-1", "TEST-2") if kind == "blocks" else ("TEST-2", "TEST-1")
                self.assertEqual(tracker.get(blocker).blockers, [])
                self.assertEqual(tracker.get(dependent).blockers, [blocker])
                self.assertEqual(ready_tasks([tracker.get(dependent)], tracker.get), [])
                with self.assertRaisesRegex(TrackerError, "cycle"):
                    tracker.relate(dependent, "blocks", blocker)
                self.assertEqual(len(fixture.writes), 1)
                tracker.relate("TEST-1", kind, "TEST-2", remove=True)
                self.assertEqual(tracker.get(dependent).blockers, [])
                self.assertEqual([task.id for task in ready_tasks([tracker.get(dependent)], tracker.get)], [dependent])

    def test_username_uses_the_private_snapshot_and_disabled_trackers_render_no_accounts(self):
        """Cloud identity follows the token into private snapshots without exposing disabled integrations."""
        from agent_box import runtime
        config = Config()
        config.tracker.enabled = True
        config.tracker.connections["jira"] = TrackerConnection("https://jira.example", "secret", "me@example.com")
        with TemporaryDirectory() as directory:
            target = Path(directory) / "snapshot"
            runtime.sync_tracker_runtime(config, directory=target, container=False)
            path = target / "config.json"
            data = json.loads(path.read_text())
            self.assertEqual(data["tracker"]["connections"]["jira"]["username"], "me@example.com")
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)
            config.tracker.enabled = False
            config.workflow.enabled = True
            runtime.sync_tracker_runtime(config, directory=target, container=False)
            self.assertEqual(json.loads(path.read_text())["tracker"]["connections"], {})


class JiraTransportTests(unittest.TestCase):
    def response(self, data, status=200):
        response = io.BytesIO(json.dumps(data).encode())
        response.status = status
        return response

    def test_authentication_is_in_headers_and_redirects_are_never_followed(self):
        """Site redirects must not forward credentials; both native auth forms stay out of URLs."""
        for username, prefix in (("", "Bearer "), ("a@example.com", "Basic ")):
            opener = Mock(return_value=self.response({"name": "me"}))
            client = JiraClient("https://jira.example/context", "secret", username, opener=opener)
            client.request("GET", "/myself")
            req = opener.call_args.args[0]
            self.assertTrue(req.get_header("Authorization").startswith(prefix))
            self.assertEqual(req.full_url, "https://jira.example/context/rest/api/2/myself")
            error = urllib.error.HTTPError(req.full_url, 302, "redirect", {}, io.BytesIO())
            with patch.object(client, "opener", side_effect=error):
                with self.assertRaises(TrackerError):
                    client.request("GET", "/myself")

    def test_lost_and_malformed_write_replies_are_unknown_without_retries_or_secret_echo(self):
        """Repeating a lost create/comment could duplicate user data."""
        for failure in (OSError("secret"), urllib.error.HTTPError("url", 503, "secret", {}, io.BytesIO(b"secret"))):
            opener = Mock(side_effect=failure)
            client = JiraClient("https://jira.example", "secret", opener=opener)
            with self.assertRaises(TrackerError) as raised:
                client.request("POST", "/issue", {})
            self.assertEqual((raised.exception.category, raised.exception.retryable), ("unknown-outcome", False))
            self.assertNotIn("secret", str(raised.exception))
            self.assertEqual(opener.call_count, 1)
        response = io.BytesIO(b"not json")
        response.status = 201
        client.opener = Mock(return_value=response)
        with self.assertRaises(TrackerError) as raised:
            client.request("POST", "/issue", {})
        self.assertEqual(raised.exception.category, "unknown-outcome")

    def test_cloud_cursor_and_dc_offset_search_read_every_page(self):
        """Cloud removed the legacy search endpoint; a first-page-only read could lose blockers."""
        for cloud in (True, False):
            client = JiraClient("https://jira.example", "secret", "me" if cloud else "")
            client._cloud = cloud
            pages = ([{"issues": [1], "nextPageToken": "next", "isLast": False}, {"issues": [2], "isLast": True}]
                     if cloud else [{"issues": [1], "total": 2}, {"issues": [2], "total": 2}])
            client.request = Mock(side_effect=pages)
            self.assertEqual(client.search('project = "TEST"'), [1, 2])
            last = client.request.call_args.kwargs["params"]
            self.assertEqual(last["nextPageToken"] if cloud else last["startAt"], "next" if cloud else 1)
            self.assertEqual(client.request.call_args.args[1], "/search/jql" if cloud else "/search")

    def test_incomplete_pagination_fails_instead_of_proving_absence(self):
        """A broken cursor or an empty partial page cannot prove absence."""
        client = JiraClient("https://jira.example", "secret", "me")
        client._cloud = True
        client.request = Mock(return_value={"issues": [], "isLast": False})
        with self.assertRaisesRegex(TrackerError, "incomplete"):
            client.search("query")
        client.request = Mock(return_value={"comments": [], "total": 2})
        with self.assertRaisesRegex(TrackerError, "before all"):
            client.pages("/issue/TEST-1/comment", "comments")

    def test_empty_link_created_reply_is_success_but_empty_issue_create_remains_unknown(self):
        """Jira link creation returns 201 without JSON; issue creation must still return its key."""
        response = io.BytesIO(b"")
        response.status = 201
        client = JiraClient("https://jira.example", "secret", opener=Mock(return_value=response))
        self.assertIsNone(client.request("POST", "/issueLink", {}))
        tracker, fixture = adapter()
        original = fixture.request
        fixture.request = lambda method, path, body=None, params=None: (
            None if method == "POST" and path == "/issue" else original(method, path, body, params))
        with self.assertRaises(TrackerError) as raised:
            tracker.create("TEST", "Created but no key")
        self.assertEqual(raised.exception.category, "unknown-outcome")

    def test_malformed_error_collections_preserve_uncertain_write_category(self):
        """A null/list error collection must never turn an uncertain write into an uncaught exception."""
        for payload in ({"errorMessages": None}, {"errorMessages": 7}, {"errors": []}, []):
            error = urllib.error.HTTPError("url", 503, "error", {}, io.BytesIO(json.dumps(payload).encode()))
            client = JiraClient("https://jira.example", "secret", opener=Mock(side_effect=error))
            with self.assertRaises(TrackerError) as raised:
                client.request("POST", "/issue", {})
            self.assertEqual((raised.exception.category, raised.exception.retryable), ("unknown-outcome", False))
            self.assertIn("Reread", str(raised.exception))
