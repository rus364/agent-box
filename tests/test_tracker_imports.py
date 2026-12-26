import csv
import io
import json
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path


from agent_box.tracker import vikunja_api as vikunja


class RecordingWriter:
    def __init__(self):
        self.calls = []

    def execute(self, action):
        self.calls.append(action)

FIELDS = [
    "Title", "Description", "Priority", "Labels", "Project", "Done",
    "Plan ID", "Kind", "Depends On", "Source Tasks", "Order",
]


def write_plan(path, rows):
    with Path(path).open("w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=FIELDS)
        writer.writeheader()
        writer.writerows(rows)


def row(plan_id="M01-01", depends="", project="Root / Child", title="Task"):
    return {
        "Title": title,
        "Description": "Meaningful description",
        "Priority": "4",
        "Labels": "migration,architecture",
        "Project": project,
        "Done": "false",
        "Plan ID": plan_id,
        "Kind": "decision",
        "Depends On": depends,
        "Source Tasks": "Old #1",
        "Order": "1",
    }




class _APIHandler(BaseHTTPRequestHandler):
    requests = []

    def log_message(self, *_args):
        pass

    def do_GET(self):
        type(self).requests.append((self.command, self.path, self.headers.get("Authorization")))
        if self.path.startswith("/api/v2/authfail"):
            self.send_response(401)
            self.send_header("Content-Type", "application/problem+json")
            self.end_headers()
            self.wfile.write(b'{"title":"Unauthorized","detail":"bad token"}')
            return
        if self.path.startswith("/api/v2/fail"):
            self.send_response(422)
            self.send_header("Content-Type", "application/problem+json")
            self.end_headers()
            self.wfile.write(b'{"title":"Invalid","detail":"bad value","code":123}')
            return
        if self.path.startswith("/api/v2/items"):
            page = 2 if "page=2" in self.path else 1
            body = {"items": [{"id": page}], "page": page, "per_page": 1,
                    "total": 2, "total_pages": 2}
            encoded = json.dumps(body).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(encoded)))
            self.end_headers()
            self.wfile.write(encoded)
            return
        if self.path.startswith("/api/v2/virtual"):
            body = {"items": [{"id": -2}, {"id": 1}], "page": 1, "per_page": 50,
                    "total": 1, "total_pages": 1}
            encoded = json.dumps(body).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(encoded)))
            self.end_headers()
            self.wfile.write(encoded)
            return
        if self.path.startswith("/api/v2/tasks/7?"):
            body = {"id": 7, "title": "Complete", "description": "body",
                    "related_tasks": {"blocking": [{"id": 8}]}}
            encoded = json.dumps(body).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(encoded)))
            self.end_headers()
            self.wfile.write(encoded)
            return
        if self.path.startswith("/api/v2/tasks/7/comments"):
            body = {"items": [{"id": 1, "comment": "one"}], "page": 1,
                    "per_page": 1, "total": 1, "total_pages": 1}
            encoded = json.dumps(body).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(encoded)))
            self.end_headers()
            self.wfile.write(encoded)
            return
        self.send_response(404)
        self.end_headers()

    def do_POST(self):
        type(self).requests.append((self.command, self.path, self.headers.get("Authorization")))
        if self.path == "/api/v2/tasks/7/labels":
            length = int(self.headers.get("Content-Length", "0"))
            body = json.loads(self.rfile.read(length))
            encoded = json.dumps({"label_id": body["label_id"]}).encode()
            self.send_response(201)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(encoded)))
            self.end_headers()
            self.wfile.write(encoded)
            return
        self.send_response(404)
        self.end_headers()


class ClientTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), _APIHandler)
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()
        cls.url = f"http://127.0.0.1:{cls.server.server_port}"

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()

    def setUp(self):
        _APIHandler.requests = []
        self.client = vikunja.VikunjaClient(self.url, "tk_test_secret", per_page=1)

    def test_pagination_reads_every_page_without_silent_truncation(self):
        self.assertEqual(self.client.paginate("/items"), [{"id": 1}, {"id": 2}])
        self.assertEqual(len(_APIHandler.requests), 2)

    def test_pagination_accepts_documented_synthetic_items_beyond_total(self):
        self.assertEqual(self.client.paginate("/virtual"), [{"id": -2}, {"id": 1}])

    def test_authentication_failure_is_classified_without_token_leak(self):
        with self.assertRaises(vikunja.AuthenticationError) as caught:
            self.client.get("/authfail")
        self.assertNotIn("tk_test_secret", str(caught.exception))

    def test_api_problem_is_actionable_and_preserves_status_and_code(self):
        with self.assertRaises(vikunja.APIError) as caught:
            self.client.get("/fail")
        self.assertEqual(caught.exception.status, 422)
        self.assertEqual(caught.exception.code, 123)
        self.assertIn("bad value", str(caught.exception))

    def test_api_error_response_is_closed_after_reading_the_problem(self):
        stream = io.BytesIO(b'{"title":"Invalid","detail":"bad value"}')
        error = vikunja.urllib.error.HTTPError(
            self.url + "/api/v2/fail", 422, "invalid", {}, stream
        )

        def raise_error(*_args, **_kwargs):
            raise error

        client = vikunja.VikunjaClient(self.url, "tk_test_secret", opener=raise_error)

        with self.assertRaises(vikunja.APIError):
            client.get("/fail")

        self.assertTrue(stream.closed)

    def test_label_attachment_uses_v2_post_contract(self):
        self.assertEqual(vikunja.attach_label(self.client, 7, 9), {"label_id": 9})
        self.assertEqual(_APIHandler.requests[-1][0:2], ("POST", "/api/v2/tasks/7/labels"))

    def test_complete_task_inspection_reads_task_and_all_comments(self):
        result = vikunja.get_task_complete(self.client, 7)
        self.assertEqual(result["id"], 7)
        self.assertEqual(result["comments"], [{"id": 1, "comment": "one"}])
        paths = [request[1] for request in _APIHandler.requests]
        self.assertTrue(any(path.startswith("/api/v2/tasks/7?") for path in paths))
        self.assertTrue(any(path.startswith("/api/v2/tasks/7/comments?") for path in paths))


class ResolutionTests(unittest.TestCase):
    def setUp(self):
        self.projects = [
            {"id": 10, "title": "Root", "parent_project_id": 0},
            {"id": 11, "title": "Child", "parent_project_id": 10},
            {"id": 12, "title": "Child", "parent_project_id": 0},
            {"id": 13, "title": "Leaf", "parent_project_id": 11},
        ]

    def test_project_resolves_by_stable_id_or_exact_path(self):
        index = vikunja.ProjectIndex(self.projects)
        self.assertEqual(index.resolve("13")["id"], 13)
        self.assertEqual(index.resolve("Root / Child / Leaf")["id"], 13)

    def test_ambiguous_project_title_fails(self):
        with self.assertRaisesRegex(vikunja.AmbiguousMatch, "Child"):
            vikunja.ProjectIndex(self.projects).resolve("Child")

    def test_ambiguous_task_title_fails_but_numeric_id_wins(self):
        tasks = [{"id": 1, "title": "Same"}, {"id": 2, "title": "Same"}]
        index = vikunja.TaskIndex(tasks)
        self.assertEqual(index.resolve("2")["id"], 2)
        with self.assertRaises(vikunja.AmbiguousMatch):
            index.resolve("Same")

    def test_project_children_excludes_the_parent_and_grandchildren_by_default(self):
        self.assertEqual(vikunja.project_children(self.projects, "Root"), [
            {"id": 11, "parent_project_id": 10, "path": "Root / Child", "title": "Child"},
        ])

    def test_recursive_project_children_returns_the_whole_subtree_without_parent(self):
        self.assertEqual(
            [project["id"] for project in
             vikunja.project_children(self.projects, "Root", recursive=True)],
            [11, 13],
        )


class PlanTests(unittest.TestCase):
    def test_multiline_csv_description_preserves_physical_line_breaks(self):
        planned = row()
        planned["Description"] = (
            "Goal\nKeep this paragraph separate.\n\n"
            "Work\n- First item\n- Second item"
        )
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "plan.csv"
            write_plan(path, [planned])

            parsed = vikunja.parse_plan(path).tasks[0]

        self.assertEqual(parsed.description, planned["Description"])
        self.assertIn("Goal  \nKeep this paragraph separate.", parsed.rendered_description())
        self.assertIn("Work  \n- First item  \n- Second item", parsed.rendered_description())

    def test_csv_parsing_preserves_semantics_and_dependency_direction(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "plan.csv"
            first = row("M01-01", "")
            second = row("M01-02", "M01-01", title="Second")
            second["Order"] = "2"
            write_plan(path, [first, second])
            plan = vikunja.parse_plan(path)
            self.assertEqual(plan.tasks[1].plan_id, "M01-02")
            self.assertEqual(plan.tasks[1].depends_on, ("M01-01",))
            self.assertEqual(plan.relation_edges(), (("M01-01", "blocking", "M01-02"),))

    def test_invalid_plan_id_is_rejected(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "plan.csv"
            write_plan(path, [row("has spaces")])
            with self.assertRaisesRegex(vikunja.PlanValidationError, "plan ID"):
                vikunja.parse_plan(path)

    def test_all_digit_plan_id_is_rejected_because_digits_name_tracker_tasks(self):
        """A reference "12" must mean one thing: an existing task, never a plan row."""
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "plan.csv"
            write_plan(path, [row("12")])
            with self.assertRaisesRegex(vikunja.PlanValidationError, "plan ID"):
                vikunja.parse_plan(path)

    def test_duplicate_plan_ids_are_rejected(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "plan.csv"
            a, b = row("M01-01"), row("M01-01", title="Another")
            b["Order"] = "2"
            write_plan(path, [a, b])
            with self.assertRaisesRegex(vikunja.PlanValidationError, "duplicate"):
                vikunja.parse_plan(path)

    def test_self_dependency_is_rejected(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "plan.csv"
            write_plan(path, [row("M01-01", "M01-01")])
            with self.assertRaisesRegex(vikunja.PlanValidationError, "itself"):
                vikunja.parse_plan(path)

    def test_dependency_outside_the_plan_is_a_tracker_reference(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "plan.csv"
            write_plan(path, [row("M01-01", "77")])
            plan = vikunja.parse_plan(path)
            self.assertEqual(plan.tracker_references(), ("77",))

    def test_a_plan_id_from_another_file_is_rejected_at_validation(self):
        """Plan IDs mean nothing outside their file; an existing task is named by its tracker ID."""
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "plan.csv"
            write_plan(path, [row("M01-01", "M99-99")])
            with self.assertRaisesRegex(vikunja.PlanValidationError, "M99-99"):
                vikunja.parse_plan(path)

    def test_unresolvable_tracker_reference_fails_at_import_not_validation(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "plan.csv"
            write_plan(path, [row("M01-01", "99", project="Root")])
            plan = vikunja.parse_plan(path)
            inventory = vikunja.Inventory([{"id": 1, "title": "Root", "parent_project_id": 0}], [], [])
            with self.assertRaisesRegex(vikunja.ImportConflict, "99"):
                vikunja.build_import_actions(plan, inventory, require_root=True)

    def test_tracker_reference_resolves_against_an_existing_task(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "plan.csv"
            write_plan(path, [row("M01-01", "7", project="Root")])
            plan = vikunja.parse_plan(path)
            existing = {"id": 7, "title": "Older", "project_id": 1, "description": "Body"}
            inventory = vikunja.Inventory(
                [{"id": 1, "title": "Root", "parent_project_id": 0}], [existing], []
            )
            actions = vikunja.build_import_actions(plan, inventory, require_root=True)
            relations = [a for a in actions if a.entity == "relation"]
            self.assertEqual(
                [(a.kind, a.key) for a in relations], [("create", "7:blocking:M01-01")]
            )

    def test_dependency_cycle_is_rejected_with_cycle_members(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "plan.csv"
            a, b = row("A", "B"), row("B", "A", title="B")
            b["Order"] = "2"
            write_plan(path, [a, b])
            with self.assertRaisesRegex(vikunja.PlanValidationError, "cycle.*A.*B"):
                vikunja.parse_plan(path)


class StateAndPlanningTests(unittest.TestCase):
    def test_mapping_persists_across_reload(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "state.json"
            state = vikunja.ImportState(path, source_digest="abc")
            state.record_task("M01-01", 42, "created")
            loaded = vikunja.ImportState(path, source_digest="abc")
            self.assertEqual(loaded.task_id("M01-01"), 42)

    def test_source_change_refuses_to_reuse_mapping(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "state.json"
            vikunja.ImportState(path, source_digest="abc").record_task("A", 1, "created")
            with self.assertRaisesRegex(vikunja.ImportConflict, "digest"):
                vikunja.ImportState(path, source_digest="different")

    def test_interrupted_import_resumes_from_its_checkpoint_without_duplicates(self):
        """The checkpoint alone links a row to its task, whatever the task body now says."""
        inventory = vikunja.Inventory(
            projects=[{"id": 1, "title": "Root", "parent_project_id": 0},
                      {"id": 2, "title": "Child", "parent_project_id": 1}],
            tasks=[{"id": 42, "title": "Task", "project_id": 2,
                    "description": "Rewritten by a person", "priority": 1,
                    "done": False, "labels": []}],
            labels=[],
        )
        plan = vikunja.Plan(tasks=(vikunja.PlanTask.from_row(row()),), source=Path("x"), digest="d")
        actions = vikunja.build_import_actions(
            plan, inventory, require_root=True, state_task_ids={"M01-01": 42}
        )
        task_actions = [a for a in actions if a.entity == "task"]
        self.assertEqual([(a.kind, a.details["id"]) for a in task_actions], [("reuse", 42)])

    def test_title_match_outside_the_checkpoint_is_a_conflict_not_reuse(self):
        inventory = vikunja.Inventory(
            projects=[{"id": 1, "title": "Root", "parent_project_id": 0},
                      {"id": 2, "title": "Child", "parent_project_id": 1}],
            tasks=[{"id": 42, "title": "Task", "project_id": 2, "description": "unrelated"}],
            labels=[],
        )
        plan = vikunja.Plan(tasks=(vikunja.PlanTask.from_row(row()),), source=Path("x"), digest="d")
        with self.assertRaisesRegex(vikunja.ImportConflict, "title"):
            vikunja.build_import_actions(plan, inventory, require_root=True)

    def test_missing_required_root_is_a_conflict_not_a_create(self):
        plan = vikunja.Plan(tasks=(vikunja.PlanTask.from_row(row()),), source=Path("x"), digest="d")
        with self.assertRaisesRegex(vikunja.ImportConflict, "root.*Root"):
            vikunja.build_import_actions(plan, vikunja.Inventory([], [], []), require_root=True)

    def test_dry_run_executor_performs_no_writes(self):
        actions = [vikunja.Action("create", "task", "M01-01", {"project_id": 2})]
        transport = RecordingWriter()
        report = vikunja.execute_actions(actions, transport, apply=False)
        self.assertEqual(transport.calls, [])
        self.assertEqual(report["planned"], 1)

    def test_existing_blocking_relation_is_reused_in_correct_direction(self):
        projects = [{"id": 1, "title": "Root", "parent_project_id": 0},
                    {"id": 2, "title": "Child", "parent_project_id": 1}]
        a = row("A", "", title="A")
        b = row("B", "A", title="B"); b["Order"] = "2"
        tasks = [
            {"id": 10, "title": "A", "project_id": 2, "priority": 4, "done": False,
             "description": "Meaningful description",
             "labels": [], "related_tasks": {"blocking": [{"id": 11}]}},
            {"id": 11, "title": "B", "project_id": 2, "priority": 4, "done": False,
             "description": "Meaningful description",
             "labels": [], "related_tasks": {"blocked": [{"id": 10}]}},
        ]
        plan = vikunja.Plan(tasks=(vikunja.PlanTask.from_row(a), vikunja.PlanTask.from_row(b)), source=Path("x"), digest="d")
        actions = vikunja.build_import_actions(plan, vikunja.Inventory(projects, tasks, []), require_root=True,
                                               state_task_ids={"A": 10, "B": 11})
        relation = [action for action in actions if action.entity == "relation"]
        self.assertEqual([(action.kind, action.key) for action in relation], [("reuse", "A:blocking:B")])

    def test_stable_json_is_sorted_compact_and_newline_terminated(self):
        self.assertEqual(vikunja.stable_json({"z": 1, "a": [2]}), '{"a":[2],"z":1}\n')

    def test_bulk_update_rejects_duplicate_targets_and_read_only_fields(self):
        tasks = [{"id": 1, "title": "One", "description": ""}]
        with self.assertRaisesRegex(vikunja.ImportConflict, "duplicate"):
            vikunja.plan_bulk_updates([{"task": "1", "changes": {"done": True}},
                                       {"task": "1", "changes": {"priority": 5}}], tasks)
        with self.assertRaisesRegex(vikunja.ImportConflict, "not writable"):
            vikunja.plan_bulk_updates([{"task": "1", "changes": {"id": 8}}], tasks)


class _MemoryVikunja:
    url = "https://tracker.example"

    def __init__(self):
        self.projects = [{"id": 1, "title": "Root", "parent_project_id": 0}]
        self.tasks = []
        self.labels = []
        self.users = [{"id": 9, "username": "operator"}]
        self.views = {1: [{"id": 50, "title": "Kanban", "view_kind": "kanban",
                           "bucket_configuration_mode": "manual"}]}
        self.buckets = {50: [{"id": 60, "title": "In progress", "project_view_id": 50}]}
        self.writes = []

    def paginate(self, path, _params=None):
        if path == "/projects": return json.loads(json.dumps(self.projects))
        if path == "/tasks": return json.loads(json.dumps(self.tasks))
        if path == "/labels": return json.loads(json.dumps(self.labels))
        if path == "/users":
            query = (_params or {}).get("q", "")
            return [dict(u) for u in self.users if query in u["username"]]
        raise AssertionError(path)

    def get(self, path):
        if path.endswith("/views"):
            return json.loads(json.dumps(self.views[int(path.split("/")[2])]))
        if path.endswith("/buckets"):
            return json.loads(json.dumps(self.buckets[int(path.split("/")[4])]))
        raise AssertionError(path)

    def put(self, path, body):
        self.writes.append(("PUT", path, body))
        if path.endswith("/assignees/bulk"):
            task_id = int(path.split("/")[2])
            task = next(item for item in self.tasks if item["id"] == task_id)
            by_id = {u["id"]: u for u in self.users}
            task["assignees"] = [dict(by_id[a["id"]]) for a in body["assignees"]]
            return dict(task)
        if "/buckets/" in path and path.endswith("/tasks"):
            task_id = int(body["task_id"])
            task = next(item for item in self.tasks if item["id"] == task_id)
            view_id = int(path.split("/")[4])
            bucket = next(b for b in self.buckets[view_id] if b["id"] == int(path.split("/")[6]))
            task["bucket_id"] = 0
            task["buckets"] = [dict(bucket)]
            return dict(task)
        raise AssertionError(path)

    def post(self, path, body):
        self.writes.append(("POST", path, body))
        if path.startswith("/projects?"):
            item = {"id": len(self.projects) + 1, "title": body["title"],
                    "parent_project_id": body.get("parent_project_id", 0)}
            self.projects.append(item); return dict(item)
        if path.startswith("/projects/") and "/tasks?" in path:
            project_id = int(path.split("/")[2])
            item = {"id": 100 + len(self.tasks), "project_id": project_id,
                    "labels": [], "related_tasks": {}, **body}
            self.tasks.append(item); return dict(item)
        if path.startswith("/labels?"):
            item = {"id": 200 + len(self.labels), "title": body["title"]}
            self.labels.append(item); return dict(item)
        if path.endswith("/labels"):
            task_id = int(path.split("/")[2]); label_id = body["label_id"]
            task = next(item for item in self.tasks if item["id"] == task_id)
            label = next(item for item in self.labels if item["id"] == label_id)
            task["labels"].append(dict(label)); return {"label_id": label_id}
        if path.endswith("/relations"):
            task_id = int(path.split("/")[2]); other_id = body["other_task_id"]
            source = next(item for item in self.tasks if item["id"] == task_id)
            target = next(item for item in self.tasks if item["id"] == other_id)
            source["related_tasks"].setdefault(body["relation_kind"], []).append({"id": other_id})
            inverse = {"blocking": "blocked", "blocked": "blocking",
                       "parenttask": "subtask", "subtask": "parenttask"}.get(
                           body["relation_kind"], "related")
            target["related_tasks"].setdefault(inverse, []).append({"id": task_id})
            return {"task_id": task_id, **body}
        raise AssertionError(path)

    def patch(self, path, body, markdown=False):
        self.writes.append(("PATCH", path, body, markdown))
        task_id = int(path.split("/")[2])
        task = next(item for item in self.tasks if item["id"] == task_id)
        task.update(body); return dict(task)


class ImportIntegrationTests(unittest.TestCase):
    def test_apply_tolerates_unrelated_tasks_with_null_labels(self):
        plan = vikunja.Plan((vikunja.PlanTask.from_row(row()),), Path("plan.csv"), "null-labels")
        service = _MemoryVikunja()
        service.tasks.append({
            "id": 9, "project_id": 1, "title": "Unrelated", "description": "",
            "priority": 0, "done": False, "labels": None, "related_tasks": {},
        })
        with tempfile.TemporaryDirectory() as directory:
            report = vikunja.Importer(service, plan, Path(directory)).apply()
        self.assertEqual(report["tasks_created"], 1)

    def test_explicit_root_creation_allows_import_into_an_empty_instance(self):
        plan = vikunja.Plan((vikunja.PlanTask.from_row(row()),), Path("plan.csv"), "new-root")
        service = _MemoryVikunja()
        service.projects.clear()
        with tempfile.TemporaryDirectory() as directory:
            report = vikunja.Importer(
                service, plan, Path(directory), allow_create_root=True
            ).apply()
        self.assertEqual(report["projects_created"], 2)
        self.assertEqual(report["tasks_created"], 1)

    def test_apply_then_resume_creates_no_duplicates_and_verifies_relations(self):
        first = row("A", "", title="First")
        second = row("B", "A", title="Second"); second["Order"] = "2"
        plan = vikunja.Plan((vikunja.PlanTask.from_row(first), vikunja.PlanTask.from_row(second)), Path("plan.csv"), "digest")
        service = _MemoryVikunja()
        with tempfile.TemporaryDirectory() as directory:
            report = vikunja.Importer(service, plan, Path(directory)).apply()
            self.assertEqual(report["projects_created"], 1)
            self.assertEqual(report["tasks_created"], 2)
            self.assertEqual(report["relations_created"], 1)
            self.assertEqual([t["description"] for t in service.tasks],
                             ["Meaningful description"] * 2)
            task_count, project_count = len(service.tasks), len(service.projects)
            resumed = vikunja.Importer(service, plan, Path(directory)).apply()
            self.assertEqual((len(service.tasks), len(service.projects)), (task_count, project_count))
            self.assertEqual(resumed["tasks_reused"], 2)
            self.assertEqual(resumed["relations_reused"], 1)

    def test_importer_dry_run_performs_no_writes(self):
        plan = vikunja.Plan((vikunja.PlanTask.from_row(row()),), Path("plan.csv"), "digest")
        service = _MemoryVikunja()
        with tempfile.TemporaryDirectory() as directory:
            report = vikunja.Importer(service, plan, Path(directory)).dry_run()
        self.assertTrue(report["dry_run"])
        self.assertEqual(service.writes, [])


class KanbanTests(unittest.TestCase):
    class _Board:
        def __init__(self, views, buckets):
            self.views = views
            self.buckets = buckets
            self.writes = []

        def get(self, path):
            if path.endswith("/views"):
                return {"items": json.loads(json.dumps(self.views))}
            return {"items": json.loads(json.dumps(self.buckets))}

        def put(self, path, body):
            self.writes.append((path, body))
            return {}

    def _service(self, views=None, buckets=None):
        return self._Board(
            views if views is not None else [
                {"id": 7, "title": "List", "view_kind": "list"},
                {"id": 8, "title": "Kanban", "view_kind": "kanban",
                 "bucket_configuration_mode": "manual"},
            ],
            buckets if buckets is not None else [
                {"id": 60, "title": "Backlog"}, {"id": 61, "title": "In progress"},
            ],
        )

    def test_kanban_view_is_selected_among_other_view_kinds(self):
        self.assertEqual(vikunja.resolve_kanban_view(self._service(), 1)["id"], 8)

    def test_project_without_a_kanban_view_is_named_not_guessed(self):
        service = self._service(views=[{"id": 7, "title": "List", "view_kind": "list"}])
        with self.assertRaisesRegex(vikunja.NotFound, "no kanban view"):
            vikunja.resolve_kanban_view(service, 1)

    def test_several_kanban_views_are_ambiguous_until_one_is_named(self):
        service = self._service(views=[
            {"id": 8, "title": "Board", "view_kind": "kanban"},
            {"id": 9, "title": "Triage", "view_kind": "kanban"},
        ])
        with self.assertRaisesRegex(vikunja.AmbiguousMatch, "several kanban views"):
            vikunja.resolve_kanban_view(service, 1)
        self.assertEqual(vikunja.resolve_kanban_view(service, 1, "Triage")["id"], 9)
        self.assertEqual(vikunja.resolve_kanban_view(service, 1, "8")["id"], 8)

    def test_bucket_resolves_by_title_or_id_and_missing_names_the_alternatives(self):
        buckets = self._service().buckets
        self.assertEqual(vikunja.resolve_bucket(buckets, "In progress")["id"], 61)
        self.assertEqual(vikunja.resolve_bucket(buckets, "60")["title"], "Backlog")
        with self.assertRaisesRegex(vikunja.NotFound, "Backlog, In progress"):
            vikunja.resolve_bucket(buckets, "Nowhere")

    def test_filter_configured_board_refuses_a_hand_move_with_a_reason(self):
        view = {"id": 8, "view_kind": "kanban", "bucket_configuration_mode": "filter"}
        with self.assertRaisesRegex(vikunja.VikunjaError, "filters"):
            vikunja.place_in_bucket(self._service(), 1, view, {"id": 60}, 42)

    def test_placing_a_task_uses_the_documented_url_shape(self):
        service = self._service()
        view = vikunja.resolve_kanban_view(service, 1)
        vikunja.place_in_bucket(service, 1, view, {"id": 61}, 42)
        self.assertEqual(service.writes,
                         [("/projects/1/views/8/buckets/61/tasks", {"task_id": 42})])

    def test_column_comes_from_the_expanded_buckets_not_the_always_zero_bucket_id(self):
        task = {"bucket_id": 0, "buckets": [{"id": 61, "title": "In progress"}]}
        self.assertEqual(vikunja.task_bucket_titles(task), ["In progress"])
        self.assertEqual(vikunja.task_bucket_titles({"bucket_id": 61}), [])






if __name__ == "__main__":
    unittest.main()


def json_plan(path, entries):
    Path(path).write_text(json.dumps({"tasks": entries}, ensure_ascii=False), encoding="utf-8")


class PlanFormatTests(unittest.TestCase):
    def test_json_plan_carries_multiline_prose_without_csv_quoting(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "plan.json"
            json_plan(path, [{
                "id": "M01-01", "title": "Task", "project": "Root / Child",
                "description": "Line one\n\n- bullet, with a comma\n- \"quoted\"",
                "priority": 4, "labels": ["migration", "decision"],
            }])
            task = vikunja.parse_plan(path).tasks[0]
            self.assertEqual(task.description, 'Line one\n\n- bullet, with a comma\n- "quoted"')
            self.assertEqual(task.labels, ("migration", "decision"))
            self.assertEqual(task.priority, 4)

    def test_json_and_csv_plans_produce_the_same_task(self):
        with tempfile.TemporaryDirectory() as directory:
            csv_path, json_path = Path(directory) / "p.csv", Path(directory) / "p.json"
            write_plan(csv_path, [row("M01-01", "", title="Same")])
            json_plan(json_path, [{
                "id": "M01-01", "title": "Same", "project": "Root / Child",
                "description": "Meaningful description", "priority": 4,
                "labels": ["migration", "architecture"], "done": False,
                "kind": "decision", "source_tasks": "Old #1", "order": 1,
            }])
            self.assertEqual(
                vikunja.parse_plan(csv_path).tasks[0].as_dict(),
                vikunja.parse_plan(json_path).tasks[0].as_dict(),
            )

    def test_unknown_json_keys_are_rejected_with_the_known_set(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "plan.json"
            json_plan(path, [{"id": "A", "title": "T", "project": "Root",
                              "description": "D", "priorty": 3}])
            with self.assertRaisesRegex(vikunja.PlanValidationError, "priorty"):
                vikunja.parse_plan(path)

    def test_minimal_csv_needs_only_the_four_required_columns(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "plan.csv"
            path.write_text(
                "Title,Description,Project,Plan ID\nOne,Body,Root,A\nTwo,Body,Root,B\n",
                encoding="utf-8",
            )
            plan = vikunja.parse_plan(path)
            self.assertEqual([t.plan_id for t in plan.tasks], ["A", "B"])
            self.assertEqual([t.order for t in plan.tasks], [1, 2])
            self.assertEqual(plan.tasks[0].priority, 0)
            self.assertFalse(plan.tasks[0].done)

    def test_repeated_order_values_are_allowed_and_ordering_stays_deterministic(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "plan.csv"
            path.write_text(
                "Title,Description,Project,Plan ID,Order\nOne,B,Root,B,7\nTwo,B,Root,A,7\n",
                encoding="utf-8",
            )
            self.assertEqual([t.plan_id for t in vikunja.parse_plan(path).tasks], ["A", "B"])

    def test_unknown_csv_column_is_rejected(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "plan.csv"
            path.write_text("Title,Description,Project,Plan ID,Nope\nA,B,Root,X,1\n", encoding="utf-8")
            with self.assertRaisesRegex(vikunja.PlanValidationError, "Nope"):
                vikunja.parse_plan(path)

    def test_optional_scalars_are_validated_and_blank_stays_unmanaged(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "plan.json"
            json_plan(path, [{"id": "A", "title": "T", "project": "Root", "description": "D",
                              "due_date": "2026-09-02", "percent_done": 0.5, "hex_color": "#AABBCC"}])
            task = vikunja.parse_plan(path).tasks[0]
            self.assertEqual(task.fields["due_date"], "2026-09-02T00:00:00Z")
            self.assertEqual(task.fields["hex_color"], "aabbcc")
            self.assertNotIn("start_date", task.fields)
            self.assertFalse(task.manages_assignees())
            json_plan(path, [{"id": "A", "title": "T", "project": "Root", "description": "D",
                              "percent_done": 50}])
            with self.assertRaisesRegex(vikunja.PlanValidationError, "between 0 and 1"):
                vikunja.parse_plan(path)

    def test_empty_assignee_list_clears_while_absence_leaves_it_alone(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "plan.json"
            json_plan(path, [{"id": "A", "title": "T", "project": "Root",
                              "description": "D", "assignees": []}])
            task = vikunja.parse_plan(path).tasks[0]
            self.assertTrue(task.manages_assignees())
            self.assertEqual(task.assignees, ())

    def test_parent_edge_is_posted_on_the_child_and_cycles_are_rejected(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "plan.json"
            json_plan(path, [
                {"id": "P", "title": "Parent", "project": "Root", "description": "D"},
                {"id": "C", "title": "Child", "project": "Root", "description": "D", "parent": "P"},
            ])
            self.assertIn(("C", "parenttask", "P"), vikunja.parse_plan(path).relation_edges())
            json_plan(path, [
                {"id": "P", "title": "Parent", "project": "Root", "description": "D", "parent": "C"},
                {"id": "C", "title": "Child", "project": "Root", "description": "D", "parent": "P"},
            ])
            with self.assertRaisesRegex(vikunja.PlanValidationError, "cycle"):
                vikunja.parse_plan(path)


class RichFieldImportTests(unittest.TestCase):
    def _plan(self, directory, entries):
        path = Path(directory) / "plan.json"
        json_plan(path, entries)
        return vikunja.parse_plan(path)

    def test_assignees_buckets_dates_and_parent_apply_once_and_then_reuse(self):
        with tempfile.TemporaryDirectory() as directory:
            plan = self._plan(directory, [
                {"id": "P", "title": "Parent", "project": "Root", "description": "D"},
                {"id": "C", "title": "Child", "project": "Root", "description": "D",
                 "parent": "P", "assignees": ["operator"], "bucket": "In progress",
                 "due_date": "2026-09-10", "percent_done": 0.25, "hex_color": "aabbcc"},
            ])
            service = _MemoryVikunja()
            report = vikunja.Importer(service, plan, Path(directory)).apply()
            self.assertEqual(report["tasks_created"], 2)
            self.assertEqual(report["assignees_set"], 1)
            self.assertEqual(report["buckets_set"], 1)
            self.assertEqual(report["relations_created"], 1)
            child = next(t for t in service.tasks if t["title"] == "Child")
            self.assertEqual(child["due_date"], "2026-09-10T00:00:00Z")
            self.assertEqual(child["percent_done"], 0.25)
            self.assertEqual(child["hex_color"], "aabbcc")
            self.assertEqual([b["title"] for b in child["buckets"]], ["In progress"])
            self.assertEqual([u["username"] for u in child["assignees"]], ["operator"])
            self.assertIn("parenttask", child["related_tasks"])
            resumed = vikunja.Importer(service, plan, Path(directory)).apply()
            self.assertEqual(resumed["tasks_reused"], 2)
            self.assertEqual(resumed["assignees_reused"], 1)
            self.assertEqual(resumed["relations_reused"], 1)
            self.assertEqual(resumed["buckets_reused"], 1)
            self.assertEqual(resumed["buckets_set"], 0)
            self.assertFalse([w for w in service.writes
                              if w[0] == "PUT" and "/buckets/" in w[1]][1:])

    def test_unresolvable_bucket_on_new_or_filtered_board_leaves_no_checkpoint(self):
        """A bucket move cannot be promised before the project has a writable board."""
        for project in ("Root", "Root / New"):
            with self.subTest(project=project), tempfile.TemporaryDirectory() as directory:
                service = _MemoryVikunja()
                service.views[1][0]["bucket_configuration_mode"] = "filter"
                plan = self._plan(directory, [
                    {"id": "A", "title": "First", "project": "Root", "description": "D"},
                    {"id": "B", "title": "Later", "project": project, "description": "D", "bucket": "In progress"},
                ])
                importer = vikunja.Importer(service, plan, directory)
                with self.assertRaises(vikunja.TrackerError):
                    importer.apply()
                self.assertFalse(service.writes)
                self.assertFalse(importer.state.path.exists())

    def test_unknown_assignee_prevents_all_import_writes(self):
        """Unknown users must be found before the first task or checkpoint is created."""
        with tempfile.TemporaryDirectory() as directory:
            plan = self._plan(directory, [{"id": "A", "title": "T", "project": "Root",
                                           "description": "D", "assignees": ["ghost"]}])
            service = _MemoryVikunja()
            with self.assertRaisesRegex(vikunja.ImportConflict, "ghost"):
                vikunja.Importer(service, plan, Path(directory)).apply()
            self.assertEqual(service.writes, [])

    def test_missing_bucket_names_the_available_buckets_before_any_write(self):
        """An invalid placement must not leave a task behind in the default column."""
        with tempfile.TemporaryDirectory() as directory:
            plan = self._plan(directory, [{"id": "A", "title": "T", "project": "Root",
                                           "description": "D", "bucket": "Nowhere"}])
            service = _MemoryVikunja()
            with self.assertRaisesRegex(vikunja.ImportConflict, "In progress"):
                vikunja.Importer(service, plan, Path(directory)).apply()
            self.assertEqual(service.writes, [])




class BucketInViewTests(unittest.TestCase):
    TASK = {"buckets": [{"id": 60, "title": "In progress", "project_view_id": 8},
                        {"id": 90, "title": "In progress", "project_view_id": 9}]}

    def test_the_column_is_read_from_the_view_being_moved_on(self):
        self.assertEqual(vikunja.task_bucket_in_view(self.TASK, 9)["id"], 90)
        self.assertIsNone(vikunja.task_bucket_in_view(self.TASK, 11))
        self.assertIsNone(vikunja.task_bucket_in_view({}, 8))


class ScopedImportTests(unittest.TestCase):
    def test_checkpoint_for_implicit_root_isolated_by_server(self):
        """The same plan and numeric task IDs on different instances have no shared history."""
        plan = vikunja.Plan((vikunja.PlanTask.from_row(row(project="Root")),), Path("plan.csv"), "same")
        with tempfile.TemporaryDirectory() as tmp:
            first, second = _MemoryVikunja(), _MemoryVikunja()
            second.url = "https://elsewhere.example"
            vikunja.Importer(first, plan, tmp).apply()
            other = vikunja.Importer(second, plan, tmp)
            self.assertEqual(other.state.data["tasks"], {})
            self.assertEqual(other.apply()["tasks_created"], 1)

    def test_container_import_resumes_after_binding_the_new_root(self):
        """A loopback transport alias must not split one server's checkpoint in two."""
        import os
        from unittest.mock import patch

        from agent_box import runtime
        from agent_box.config import Config, TrackerConnection
        from agent_box.repo_binding import Binding
        from agent_box.tracker import extensions, registry

        config = Config()
        config.tracker.enabled = True
        server = "http://localhost:3456"
        config.tracker.connections["vikunja"] = TrackerConnection(server, "token")
        service = _MemoryVikunja()
        service.projects.clear()
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "plan.csv"
            write_plan(path, [row(project="Root")])
            args = ["import", "plan", str(path), "--state-dir", tmp, "--apply"]
            runtime.sync_tracker_runtime(config, Path(tmp))
            with patch.dict(os.environ, AGENT_BOX_RUNTIME_CONFIG=str(Path(tmp) / "config.json")):
                unbound = registry.make_adapter(provider="vikunja", config=config)
                self.assertEqual(unbound.client.url, "http://host.containers.internal:3456")
                service.url = unbound.client.url
                unbound.client = service
                self.assertEqual(extensions.run(unbound, [*args, "--create-root"])["tasks_created"], 1)
            bound = registry.make_adapter(Binding("vikunja", server, "1"), config=config)
            service.url = bound.client.url
            bound.client = service
            service.writes.clear()
            self.assertEqual(extensions.run(bound, args)["tasks_reused"], 1)
            self.assertFalse(service.writes)

    def test_unbound_import_can_create_a_new_tree_but_cannot_reuse_an_existing_one(self):
        """The bootstrap flag cannot grant write access to an existing project."""
        from agent_box.tracker import extensions
        from agent_box.tracker.vikunja import VikunjaAdapter

        service = _MemoryVikunja()
        adapter = VikunjaAdapter(service.url, "token", client=service)
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "plan.csv"
            write_plan(path, [row()])
            args = ["import", "plan", str(path), "--state-dir", tmp, "--apply", "--create-root"]
            with self.assertRaisesRegex(vikunja.TrackerError, "binding"):
                extensions.run(adapter, args)
            self.assertFalse(service.writes)
            service.projects.clear()
            self.assertEqual(extensions.run(adapter, args)["projects_created"], 2)

    def test_provider_import_checks_existing_and_new_projects_and_relation_endpoints(self):
        """A root-only binding cannot authorize a child or write a blocking link on an outside task."""
        from agent_box.repo_binding import Binding
        from agent_box.tracker import extensions
        from agent_box.tracker.vikunja import VikunjaAdapter

        for project, dependency, options in (("Root / Child", "", []), ("Outside", "", []),
                                             ("Root", "", ["--project", "2"]), ("Root", "99", [])):
            with self.subTest(project=project, dependency=dependency, options=options), tempfile.TemporaryDirectory() as tmp:
                service = _MemoryVikunja()
                service.projects.append({"id": 2, "title": "Outside", "parent_project_id": 0})
                service.tasks.append({"id": 99, "title": "External", "project_id": 2})
                binding = Binding("vikunja", service.url, "1")
                adapter = VikunjaAdapter(service.url, "token", binding, service)
                path = Path(tmp) / "plan.csv"
                write_plan(path, [row(project=project, depends=dependency)])
                with self.assertRaises(vikunja.TrackerError):
                    extensions.run(adapter, ["import", "plan", str(path), "--state-dir", tmp, "--apply", *options])
                self.assertFalse(service.writes)
                self.assertFalse(list(Path(tmp).rglob("*.json")))

    def test_a_targeted_import_writes_and_checkpoints_only_inside_its_tree(self):
        """A backup with the same tasks cannot receive the import or share its checkpoint."""
        import re
        class ScopedService(_MemoryVikunja):
            url = 'https://tracker.example'
            project_reads = 0
            def paginate(self, path, _params=None):
                if path == '/projects':
                    self.project_reads += 1
                rows = super().paginate(path, _params)
                if path == '/tasks' and (_params or {}).get('filter'):
                    ids = {int(n) for n in re.findall(r'\d+', _params['filter'])}
                    rows = [t for t in rows if t['project_id'] in ids]
                return rows
        service = ScopedService()
        service.projects += [{'id': 2, 'title': 'Root — staging', 'parent_project_id': 0}]
        service.tasks.append({'id': 10, 'project_id': 1, 'title': 'Task', 'description': 'Backup',
                              'priority': 4, 'done': False, 'labels': [], 'related_tasks': {}})
        first = vikunja.PlanTask.from_row(row(project='Root'))
        second = vikunja.PlanTask.from_row(row("B", "M01-01", title="Second"))
        plan = vikunja.Plan((first, second), Path('plan.csv'), 'scoped')
        with tempfile.TemporaryDirectory() as tmp:
            original = json.loads(json.dumps(service.tasks[0]))
            importer = vikunja.Importer(service, plan, Path(tmp), project='2')
            result = importer.apply()
            # Creating the child changes the scope before the relation check. A resume can reuse it.
            self.assertEqual(service.project_reads, 2)
            self.assertEqual(result['tasks_created'], 2)
            self.assertEqual(result['relations_created'], 1)
            self.assertEqual(service.tasks[0], original)
            self.assertEqual(service.tasks[1]['project_id'], 2)
            self.assertEqual(service.projects[1]['title'], 'Root — staging')
            service.project_reads = 0
            resumed = vikunja.Importer(service, plan, Path(tmp), project='2').apply()
            self.assertEqual(resumed['relations_reused'], 1)
            self.assertEqual(service.project_reads, 1)
            other = vikunja.Importer(service, plan, Path(tmp), project='1')
            self.assertNotEqual(other.state.path, importer.state.path)
            self.assertEqual(other.state.data['tasks'], {})
            importer.state.data['tasks']['M01-01']['id'] = 10
            importer.state._save()
            with self.assertRaisesRegex(vikunja.ImportConflict, 'missing Vikunja task'):
                vikunja.Importer(service, plan, Path(tmp), project='2').apply()
